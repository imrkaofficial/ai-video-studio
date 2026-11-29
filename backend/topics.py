import json
import time
from topic_similarity import vectors, match, MODEL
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
        similarity: float = Field(default=.92,ge=.85,le=.99)
        retries: int = Field(default=1,ge=0,le=2)
    class Edit(BaseModel):
        title: str = Field(min_length=1,max_length=200)
        description: str = Field(min_length=1,max_length=2000)
        status: Literal['pending','approved','rejected']
    @router.get('/categories')
    def categories(): return rows('SELECT * FROM topic_categories ORDER BY name')
    @router.post('/categories')
    def add_category(p:Category):
        name=p.name.strip()
        if not name or ' / ' in name: raise HTTPException(422,'Valid name required (no path separator)')
        with engine.begin() as c:
            if p.parent_id and not c.execute(text('SELECT id FROM topic_categories WHERE id=:id'),{'id':p.parent_id}).scalar(): raise HTTPException(422,'Invalid parent')
            if not c.execute(text('INSERT IGNORE INTO topic_categories(name,parent_id) VALUES (:name,:parent)'),{'name':name,'parent':p.parent_id}).rowcount: raise HTTPException(409,'Category already exists')
        return categories()
    @router.put('/categories/{id}')
    def rename_category(id:int,p:Category):
        name=p.name.strip()
        if not name or ' / ' in name: raise HTTPException(422,'Valid name required (no path separator)')
        with engine.begin() as c:
            old=c.execute(text('SELECT * FROM topic_categories WHERE id=:id FOR UPDATE'),{'id':id}).mappings().first()
            if not old: raise HTTPException(404,'Category not found')
            if old['parent_id']!=p.parent_id: raise HTTPException(422,'Moving categories is not supported')
            if c.execute(text('SELECT id FROM topic_categories WHERE name=:name AND parent_id=:parent AND id<>:id'),{'name':name,'parent':p.parent_id,'id':id}).scalar(): raise HTTPException(409,'Category already exists')
            if p.parent_id:
                if c.execute(text('SELECT id FROM topics WHERE subcategory LIKE :suffix'),{'suffix':'% / '+old['name']}).first(): raise HTTPException(409,'Nested category is in use')
                if c.execute(text('SELECT id FROM topic_categories WHERE parent_id=:id'),{'id':id}).first(): raise HTTPException(409,'Rename of nested parent is not supported')
                parent=c.execute(text('SELECT name FROM topic_categories WHERE id=:id'),{'id':p.parent_id}).scalar()
                c.execute(text('UPDATE topics SET subcategory=:name WHERE category=:parent AND subcategory=:old'),{'name':name,'parent':parent,'old':old['name']})
            else:
                for table in ('topics','projects'):
                    c.execute(text(f'UPDATE {table} SET category=:name WHERE category=:old'),{'name':name,'old':old['name']})
            c.execute(text('UPDATE topic_categories SET name=:name WHERE id=:id'),{'name':name,'id':id})
        return {'ok':True}
    @router.delete('/categories/{id}')
    def delete_category(id:int):
        with engine.begin() as c:
            old=c.execute(text('SELECT * FROM topic_categories WHERE id=:id FOR UPDATE'),{'id':id}).mappings().first()
            if not old: raise HTTPException(404,'Category not found')
            if c.execute(text('SELECT id FROM topic_categories WHERE parent_id=:id'),{'id':id}).first(): raise HTTPException(409,'Category has subcategories')
            if old['parent_id']:
                if c.execute(text('SELECT id FROM topics WHERE subcategory=:name OR subcategory LIKE :suffix'),{'name':old['name'],'suffix':'% / '+old['name']}).first(): raise HTTPException(409,'Category is in use')
                parent=c.execute(text('SELECT name FROM topic_categories WHERE id=:id'),{'id':old['parent_id']}).scalar()
                used=c.execute(text('SELECT id FROM topics WHERE category=:parent AND subcategory=:name'),{'parent':parent,'name':old['name']}).first()
            else:
                used=c.execute(text('SELECT id FROM topics WHERE category=:name UNION ALL SELECT id FROM projects WHERE category=:name'),{'name':old['name']}).first()
            if used: raise HTTPException(409,'Category is in use')
            c.execute(text('DELETE FROM topic_categories WHERE id=:id'),{'id':id})
        return {'ok':True}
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
    @router.get('/topics/generations')
    def generations():
        return [{**r,"result":json.loads(r["result"])} for r in rows("SELECT * FROM topic_generation_runs ORDER BY id DESC LIMIT 30")]
    @router.post('/topics/generations/{run_id}/override/{index}')
    async def override(run_id:int,index:int):
        if lock.locked(): raise HTTPException(409,'AI busy')
        async with lock:
            with engine.begin() as c:
                raw=c.execute(text('SELECT result FROM topic_generation_runs WHERE id=:id FOR UPDATE'),{'id':run_id}).scalar()
                if not raw: raise HTTPException(404,'Run not found')
                r=json.loads(raw)
                if not 0<=index<len(r['details']): raise HTTPException(404,'Result not found')
                d=r['details'][index]
                if d.get('reason')!='semantic' or not d.get('description') or d.get('topic_id'): raise HTTPException(409,'Not eligible for override')
                key=norm(d['title'])
                if any(norm(x[0])==key for x in c.execute(text('SELECT title FROM topics UNION ALL SELECT title FROM projects'))): raise HTTPException(409,'Exact duplicate')
                ins=c.execute(text('INSERT INTO topics(title,title_key,description,category,subcategory,language,difficulty,duration) VALUES (:title,:key,:description,:category,:subcategory,:language,:difficulty,:duration)'),{**r,**d,'key':key})
                d['topic_id']=ins.lastrowid; d['status']='manually saved'
                c.execute(text('UPDATE topic_generation_runs SET result=:r WHERE id=:id'),{'r':json.dumps(r,ensure_ascii=False),'id':run_id})
        return {'ok':True}
    @router.post('/topics/generate')
    async def generate(p:Request):
        cats=rows('SELECT * FROM topic_categories WHERE id=:id AND parent_id=0',{'id':p.category_id})
        if not cats: raise HTTPException(422,'Select category')
        category=cats[0]['name']; sub=''
        if p.subcategory_id:
            tree={r['id']:r for r in rows('SELECT * FROM topic_categories')}
            node=p.subcategory_id; path=[]; seen=set()
            while node!=p.category_id:
                if node in seen or node not in tree or not node: raise HTTPException(422,'Invalid subcategory')
                seen.add(node); path.insert(0,tree[node]['name']); node=tree[node]['parent_id']
            sub=' / '.join(path)
            if len(sub)>100: raise HTTPException(422,'Category path exceeds 100 characters')
        if lock.locked(): raise HTTPException(409,'AI busy')
        s=settings(); options={'temperature':s.temperature,'num_ctx':s.context}
        if s.mode=='cpu': options['num_gpu']=0
        existing=rows('SELECT title FROM topics UNION ALL SELECT title FROM projects')
        language_rule={'English':'Write both title and description in English.', 'Hindi':'Write both title and description in Hindi using Devanagari.', 'Hinglish':'Write both title and description in natural Roman Hindi mixed with English technical terms. Use conversational Roman Hindi, correct grammar and varied titles.'}[p.language]
        prompt=language_rule+f' Generate {p.count} distinct short educational video topics for {category} / {sub}, {p.difficulty}, {p.language}, {p.duration} seconds. Return only JSON object with topics array of objects containing title and description. Avoid these titles: '+json.dumps([r['title'] for r in existing][:50],ensure_ascii=False)
        def event(**kw): return json.dumps(kw,ensure_ascii=False)+'\n'
        async def stream():
            if lock.locked(): yield event(error='AI busy'); return
            async with lock:
                try:
                    buf=''; done=False; started=time.monotonic(); tokens=0
                    yield event(status='Checking models',characters=0,elapsed=0)
                    async with httpx.AsyncClient(timeout=30) as client:
                        tags=await client.get(ollama+'/api/tags'); tags.raise_for_status()
                        models={m['name']:m for m in tags.json()['models']}
                        embed=models.get(MODEL) or models.get(MODEL+':latest')
                        if not embed: raise ValueError('Missing embedding model. Run ollama pull nomic-embed-text')
                        if s.model not in models and s.model+':latest' not in models: raise ValueError('Missing generation model: '+s.model)
                        revision=embed.get('digest') or embed['name']
                    saved=duplicates=0; details=[]; gen_time=check_time=0; attempted=[]
                    for attempt in range(p.retries+1):
                        remaining=p.count-saved
                        if remaining<=0: break
                        titles=list(dict.fromkeys(r['title'] for r in rows('SELECT title FROM topics UNION ALL SELECT title FROM projects')))
                        current_prompt=language_rule+f' Generate {remaining} educational short video topics for {category} / {sub}, {p.difficulty}, {p.duration} seconds. Each must teach a different concrete concept, not a paraphrase. Vary title structure. Description maximum 25 words. Return JSON object with topics array of title and description. Avoid these concepts: '+json.dumps((titles+attempted)[-60:],ensure_ascii=False)
                        buf=''; done=False; phase=time.monotonic()
                        async with asyncio.timeout(s.timeout):
                            async with httpx.AsyncClient(timeout=s.timeout) as client:
                                async with client.stream('POST',ollama+'/api/generate',json={'model':s.model,'prompt':current_prompt,'format':'json','stream':True,'options':{**options,'num_predict':min(1600,remaining*140+80)}}) as r:
                                    r.raise_for_status()
                                    async for line in r.aiter_lines():
                                        if not line: continue
                                        obj=json.loads(line)
                                        if obj.get('error'): raise ValueError(obj['error'])
                                        buf+=obj.get('response',''); done=obj.get('done',False)
                                        if done: tokens+=obj.get('eval_count',0)
                                        yield event(status=f'Generating (attempt {attempt+1})',characters=len(buf),elapsed=round(time.monotonic()-started,1))
                        gen_time+=time.monotonic()-phase
                        if not done: raise ValueError('Incomplete AI response')
                        data=json.loads(buf)['topics']
                        if not isinstance(data,list): raise ValueError('Invalid topics array')
                        candidates=[]
                        for item in data[:remaining]:
                            title=item['title'].strip(); desc=item['description'].strip(); attempted.append(title)
                            if not norm(title) or not desc or len(title)>200 or len(desc)>2000:
                                details.append(dict(title=title,status='invalid')); continue
                            candidates.append((title,desc))
                        phase=time.monotonic()
                        yield event(status='Checking similar topics',characters=len(buf),elapsed=round(time.monotonic()-started,1))
                        async with httpx.AsyncClient(timeout=s.timeout) as client:
                            vs=await vectors(engine,client,ollama,titles+[t for t,d in candidates],revision)
                        with engine.begin() as c:
                            for title,desc in candidates:
                                found=match(title,titles,vs,p.similarity)
                                if found:
                                    old,score,reason=found; duplicates+=1
                                    details.append(dict(title=title,description=desc,status='duplicate',matched=old,score=round(score*100,2),reason=reason)); continue
                                result=c.execute(text('INSERT IGNORE INTO topics(title,title_key,description,category,subcategory,language,difficulty,duration) VALUES (:title,:key,:desc,:category,:sub,:language,:difficulty,:duration)'),{**p.model_dump(),'title':title,'key':norm(title),'desc':desc,'category':category,'sub':sub})
                                if result.rowcount:
                                    saved+=1; titles.append(title); details.append(dict(title=title,status='saved',topic_id=result.lastrowid))
                                else:
                                    duplicates+=1; details.append(dict(title=title,status='duplicate',reason='database conflict'))
                        check_time+=time.monotonic()-phase
                    result=dict(saved=saved,duplicates=duplicates,elapsed=round(time.monotonic()-started,1),tokens=tokens,details=details,requested=p.count,category=category,subcategory=sub,language=p.language,difficulty=p.difficulty,duration=p.duration,generation_seconds=round(gen_time,1),checking_seconds=round(check_time,1))
                    with engine.begin() as c:
                        c.execute(text('INSERT INTO topic_generation_runs(result) VALUES (:result)'),{'result':json.dumps(result,ensure_ascii=False)})
                    yield event(done=True,**result)
                except HTTPException as e: yield event(error=e.detail)
                except Exception as e: yield event(error=str(e))
        return StreamingResponse(stream(),media_type='application/x-ndjson',headers={'X-Accel-Buffering':'no'})
    app.include_router(router)


def init_tables(c):
    c.execute(text('CREATE TABLE IF NOT EXISTS topic_embedding_cache (cache_key CHAR(64) PRIMARY KEY, vector LONGTEXT NOT NULL)'))
    c.execute(text('CREATE TABLE IF NOT EXISTS topic_generation_runs (id BIGINT AUTO_INCREMENT PRIMARY KEY,result LONGTEXT NOT NULL,created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)'))
    c.execute(text('CREATE TABLE IF NOT EXISTS topic_categories (id BIGINT AUTO_INCREMENT PRIMARY KEY,name VARCHAR(100) NOT NULL,parent_id BIGINT NOT NULL DEFAULT 0,UNIQUE(name,parent_id))'))
    c.execute(text("CREATE TABLE IF NOT EXISTS topics (id BIGINT AUTO_INCREMENT PRIMARY KEY,title VARCHAR(200) NOT NULL,title_key VARCHAR(200) NOT NULL UNIQUE,description TEXT NOT NULL,category VARCHAR(100) NOT NULL,subcategory VARCHAR(100) NOT NULL,language VARCHAR(20) NOT NULL,difficulty VARCHAR(20) NOT NULL,duration INT NOT NULL,status VARCHAR(20) NOT NULL DEFAULT 'pending',project_id BIGINT NULL,created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"))
    c.execute(text('CREATE TABLE IF NOT EXISTS studio_migrations (name VARCHAR(100) PRIMARY KEY)'))
    if not c.execute(text("SELECT name FROM studio_migrations WHERE name='v31_category_seed'")).scalar():
        if not c.execute(text('SELECT id FROM topic_categories LIMIT 1')).scalar():
            c.execute(text("INSERT IGNORE INTO topic_categories(name,parent_id) VALUES ('Programming',0),('AI',0),('Finance',0),('Education',0)"))
        c.execute(text("INSERT INTO studio_migrations(name) VALUES ('v31_category_seed')"))
