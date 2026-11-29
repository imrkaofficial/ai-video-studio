import json
import re
import asyncio
import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from typing import Literal
from sqlalchemy import text


def install(app, engine, settings, ollama, lock):
    router = APIRouter(prefix='/api')
    def rows(sql, args=None):
        with engine.connect() as c:
            return [dict(r) for r in c.execute(text(sql), args or {}).mappings()]
    def norm(s):
        return re.sub(r'[^\w]+', '', s.casefold())
    class Category(BaseModel):
        name: str = Field(min_length=1,max_length=100)
        parent_id: int = 0
    class Request(BaseModel):
        category_id: int
        subcategory_id: int = 0
        language: Literal['English','Hindi','Hinglish']
        difficulty: Literal['Beginner','Intermediate','Advanced']
        count: int = Field(ge=1,le=10)
        duration: int = Field(ge=15,le=180)
    class Edit(BaseModel):
        title: str = Field(min_length=1,max_length=200)
        description: str = Field(min_length=1,max_length=2000)
        status: Literal['pending','approved','rejected']
    @router.get('/categories')
    def categories(): return rows('SELECT * FROM topic_categories ORDER BY name')
    @router.post('/categories')
    def add_category(p:Category):
        name=p.name.strip()
        if not name: raise HTTPException(422,'Name required')
        with engine.begin() as c:
            if p.parent_id and not c.execute(text('SELECT id FROM topic_categories WHERE id=:id AND parent_id=0'),{'id':p.parent_id}).scalar(): raise HTTPException(422,'Invalid parent')
            c.execute(text('INSERT IGNORE INTO topic_categories(name,parent_id) VALUES (:name,:parent)'),{'name':name,'parent':p.parent_id})
        return categories()
    @router.get('/topics')
    def topics(): return rows('SELECT * FROM topics ORDER BY id DESC')
    @router.put('/topics/{id}')
    def edit(id:int,p:Edit):
        if not p.title.strip() or not p.description.strip(): raise HTTPException(422,'Title and description required')
        with engine.begin() as c:
            old=c.execute(text('SELECT * FROM topics WHERE id=:id FOR UPDATE'),{'id':id}).mappings().first()
            if not old: raise HTTPException(404,'Topic not found')
            if old['project_id']: raise HTTPException(409,'Topic already converted')
            key=norm(p.title)
            if not key: raise HTTPException(422,'Invalid title')
            if any(norm(r[0])==key for r in c.execute(text('SELECT title FROM projects UNION ALL SELECT title FROM topics WHERE id<>:id'),{'id':id})): raise HTTPException(409,'Duplicate title')
            c.execute(text('UPDATE topics SET title=:title,description=:description,status=:status,title_key=:key WHERE id=:id'),{**p.model_dump(),'key':key,'id':id})
        return {'ok':True}
    @router.delete('/topics/{id}')
    def remove(id:int):
        with engine.begin() as c:
            if not c.execute(text('DELETE FROM topics WHERE id=:id AND project_id IS NULL'),{'id':id}).rowcount: raise HTTPException(409,'Topic missing or converted')
        return {'ok':True}
    @router.post('/topics/{id}/project')
    def convert(id:int):
        with engine.begin() as c:
            t=c.execute(text('SELECT * FROM topics WHERE id=:id FOR UPDATE'),{'id':id}).mappings().first()
            if not t or t['status']!='approved' or t['project_id']: raise HTTPException(409,'Approve an unconverted topic first')
            if any(norm(r[0])==t['title_key'] for r in c.execute(text('SELECT title FROM projects'))): raise HTTPException(409,'Project title already exists')
            r=c.execute(text('INSERT INTO projects(title,category,language,duration) VALUES (:title,:category,:language,:duration)'),dict(t))
            c.execute(text('UPDATE topics SET project_id=:pid WHERE id=:id'),{'pid':r.lastrowid,'id':id})
        return {'ok':True}
    @router.post('/topics/generate')
    async def generate(p:Request):
        cats=rows('SELECT * FROM topic_categories WHERE id=:id AND parent_id=0',{'id':p.category_id})
        if not cats: raise HTTPException(422,'Select category')
        category=cats[0]['name']; sub=''
        if p.subcategory_id:
            subs=rows('SELECT * FROM topic_categories WHERE id=:id AND parent_id=:parent',{'id':p.subcategory_id,'parent':p.category_id})
            if not subs: raise HTTPException(422,'Invalid subcategory')
            sub=subs[0]['name']
        if lock.locked(): raise HTTPException(409,'AI busy')
        s=settings(); options={'temperature':s.temperature,'num_ctx':s.context}
        if s.mode=='cpu': options['num_gpu']=0
        existing=rows('SELECT title FROM topics UNION ALL SELECT title FROM projects')
        prompt=f'Generate {p.count} distinct short educational video topics for {category} / {sub}, {p.difficulty}, {p.language}, {p.duration} seconds. Return only JSON object with topics array of objects containing title and description. Avoid these titles: '+json.dumps([r['title'] for r in existing][-50:],ensure_ascii=False)
        def event(**kw): return json.dumps(kw,ensure_ascii=False)+'\n'
        async def stream():
            if lock.locked(): yield event(error='AI busy'); return
            async with lock:
                try:
                    buf=''; done=False
                    async with asyncio.timeout(s.timeout):
                        async with httpx.AsyncClient(timeout=s.timeout) as client:
                            async with client.stream('POST',ollama+'/api/generate',json={'model':s.model,'prompt':prompt,'format':'json','stream':True,'options':options}) as r:
                                r.raise_for_status()
                                async for line in r.aiter_lines():
                                    if not line: continue
                                    obj=json.loads(line)
                                    if obj.get('error'): raise ValueError(obj['error'])
                                    buf+=obj.get('response',''); done=obj.get('done',False)
                                    yield event(status='Generating',characters=len(buf))
                    if not done: raise ValueError('Incomplete AI response')
                    data=json.loads(buf)['topics']; saved=0; duplicates=0
                    if not isinstance(data,list): raise ValueError('Invalid topics array')
                    with engine.begin() as c:
                        keys={norm(r[0]) for r in c.execute(text('SELECT title FROM topics UNION ALL SELECT title FROM projects'))}
                        for item in data[:p.count]:
                            title=item['title'].strip(); desc=item['description'].strip(); key=norm(title)
                            if not key or not desc or len(title)>200 or len(desc)>2000: continue
                            if key in keys: duplicates+=1; continue
                            result=c.execute(text('INSERT IGNORE INTO topics(title,title_key,description,category,subcategory,language,difficulty,duration) VALUES (:title,:key,:desc,:category,:sub,:language,:difficulty,:duration)'),{**p.model_dump(),'title':title,'key':key,'desc':desc,'category':category,'sub':sub})
                            saved+=result.rowcount; duplicates+=1-result.rowcount; keys.add(key)
                    yield event(done=True,saved=saved,duplicates=duplicates)
                except Exception as e: yield event(error=str(e))
        return StreamingResponse(stream(),media_type='application/x-ndjson',headers={'X-Accel-Buffering':'no'})
    app.include_router(router)


def init_tables(c):
    c.execute(text('CREATE TABLE IF NOT EXISTS topic_categories (id BIGINT AUTO_INCREMENT PRIMARY KEY,name VARCHAR(100) NOT NULL,parent_id BIGINT NOT NULL DEFAULT 0,UNIQUE(name,parent_id))'))
    c.execute(text("CREATE TABLE IF NOT EXISTS topics (id BIGINT AUTO_INCREMENT PRIMARY KEY,title VARCHAR(200) NOT NULL,title_key VARCHAR(200) NOT NULL UNIQUE,description TEXT NOT NULL,category VARCHAR(100) NOT NULL,subcategory VARCHAR(100) NOT NULL,language VARCHAR(20) NOT NULL,difficulty VARCHAR(20) NOT NULL,duration INT NOT NULL,status VARCHAR(20) NOT NULL DEFAULT 'pending',project_id BIGINT NULL,created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"))
    c.execute(text("INSERT IGNORE INTO topic_categories(name,parent_id) VALUES ('Programming',0),('AI',0),('Finance',0),('Education',0)"))
