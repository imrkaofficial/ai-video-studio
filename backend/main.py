from app_version import VERSION
from voice_api import install_voice
from storyboard import init_story, install_story
from topics import install, init_tables
from topic_similarity import norm
import os
import asyncio
import logging
from sqlalchemy.exc import OperationalError
from contextlib import asynccontextmanager
from typing import Literal
import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

engine = create_engine(URL.create('mysql+pymysql', username=os.getenv('MYSQL_USER','studio'), password=os.environ['MYSQL_PASSWORD'], host=os.getenv('MYSQL_HOST','mysql'), database=os.getenv('MYSQL_DATABASE','ai_video_studio')), pool_pre_ping=True)
ollama = os.getenv('OLLAMA_BASE_URL','http://host.docker.internal:11434')
@asynccontextmanager
async def lifespan(app):
    for attempt in range(1, 31):
        try:
            with engine.begin() as c:
                c.execute(text('CREATE TABLE IF NOT EXISTS projects (id BIGINT AUTO_INCREMENT PRIMARY KEY, title VARCHAR(200) NOT NULL, category VARCHAR(100) NOT NULL, language VARCHAR(20) NOT NULL, duration INT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)'))
                c.execute(text("CREATE TABLE IF NOT EXISTS ai_settings (id INT PRIMARY KEY, config JSON NOT NULL)"))
                init_tables(c)
                init_story(c)
            break
        except OperationalError as exc:
            if attempt == 30:
                raise
            logging.warning("Database not ready (attempt %s/30): %s", attempt, exc.orig)
            await asyncio.sleep(3)
    yield
    engine.dispose()
app = FastAPI(title='AI Video Studio', version=VERSION, lifespan=lifespan, docs_url='/api/docs', openapi_url='/api/openapi.json')
class Project(BaseModel):
    title: str = Field(min_length=1,max_length=200)
    category: str = Field(min_length=1,max_length=100)
    language: Literal['English','Hindi','Hinglish']
    duration: int = Field(ge=15,le=180)
@app.get('/api/version')
def app_version():
    return {'version': VERSION}

@app.get('/api/health')
async def health():
    try:
        with engine.connect() as c: c.execute(text('SELECT 1'))
        db=True
    except Exception: db=False
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r=await client.get(ollama+'/api/tags'); r.raise_for_status(); models=[m['name'] for m in r.json()['models']]
        ai=True
    except Exception: ai=False; models=[]
    return {'database':db,'ollama':ai,'models':models,'version':VERSION}
@app.get('/api/projects')
def projects():
    with engine.connect() as c: return [dict(r) for r in c.execute(text('SELECT p.*, EXISTS(SELECT 1 FROM project_storyboards b WHERE b.project_id=p.id) AS storyboard_saved FROM projects p ORDER BY p.id DESC')).mappings()]
@app.post('/api/projects',status_code=201)
def create(p:Project):
    with engine.begin() as c:
        if not norm(p.title): raise HTTPException(422,'Invalid title')
        if any(norm(r[0])==norm(p.title) for r in c.execute(text('SELECT title FROM projects'))): raise HTTPException(409,'Project title already exists')
        r=c.execute(text('INSERT INTO projects(title,category,language,duration) VALUES (:title,:category,:language,:duration)'),p.model_dump())
        return {'id':r.lastrowid,**p.model_dump()}
@app.delete('/api/projects/{id}')
def delete(id:int):
    with engine.begin() as c:
        if not c.execute(text('DELETE FROM projects WHERE id=:id'),{'id':id}).rowcount: raise HTTPException(404,'Project not found')
    return {'deleted':True}

import json
from fastapi.responses import StreamingResponse

class AISettings(BaseModel):
    model: str = Field(default='qwen2.5:7b', min_length=1,max_length=200)
    temperature: float = Field(default=0.7,ge=0,le=2)
    context: int = Field(default=4096,ge=512,le=32768)
    timeout: int = Field(default=300,ge=30,le=900)
    mode: Literal['auto','cpu'] = 'auto'

def settings():
    with engine.connect() as c:
        raw=c.execute(text('SELECT config FROM ai_settings WHERE id=1')).scalar()
    return AISettings.model_validate(json.loads(raw)) if raw else AISettings()

@app.get('/api/ai/settings')
def get_settings(): return settings()

@app.put('/api/ai/settings')
def save_settings(s: AISettings):
    with engine.begin() as c:
        c.execute(text('INSERT INTO ai_settings(id,config) VALUES (1,:config) ON DUPLICATE KEY UPDATE config=:config'),{'config':s.model_dump_json()})
    return s

async def ai_call(method,path,body=None,timeout=15):
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r=await client.request(method,ollama+path,json=body); r.raise_for_status(); return r.json() if r.content else {}
    except httpx.HTTPError as e:
        raise HTTPException(502,'Ollama request failed: '+str(e))

@app.get('/api/ai/models')
async def models(): return await ai_call('GET','/api/tags')
@app.get('/api/ai/running')
async def running(): return await ai_call('GET','/api/ps')
class ModelName(BaseModel):
    model: str = Field(min_length=1,max_length=200,pattern=r'^[a-zA-Z0-9_./:-]+$')

@app.post('/api/ai/pull')
def pull(p:ModelName):
    def stream():
        try:
            with httpx.Client(timeout=httpx.Timeout(120,connect=10)) as client:
                with client.stream('POST',ollama+'/api/pull',json={'model':p.model,'stream':True}) as r:
                    r.raise_for_status()
                    for line in r.iter_lines():
                        if line: yield line+'\n'
        except httpx.HTTPError as e:
            yield json.dumps({'error':str(e)})+'\n'
    return StreamingResponse(stream(),media_type='application/x-ndjson',headers={'X-Accel-Buffering':'no'})

@app.delete('/api/ai/models')
async def delete_model(p:ModelName):
    if p.model==settings().model: raise HTTPException(409,'Select another default model first')
    await ai_call('DELETE','/api/delete',{'model':p.model}); return {'deleted':True}

class Prompt(BaseModel):
    prompt: str = Field(min_length=1,max_length=20000)

lock=asyncio.Lock()
@app.post('/api/ai/generate')
async def generate(p:Prompt):
    if lock.locked(): raise HTTPException(409,'Generation already running')
    async with lock:
        s=settings(); options={'temperature':s.temperature,'num_ctx':s.context}
        if s.mode=='cpu': options['num_gpu']=0
        return await ai_call('POST','/api/generate',{'model':s.model,'prompt':p.prompt,'stream':False,'options':options},s.timeout)

class StreamPrompt(Prompt):
    model: str = Field(min_length=1,max_length=200)
    language: Literal['Auto','English','Hindi','Hinglish'] = 'Auto'

@app.post('/api/ai/stream')
async def generate_stream(p: StreamPrompt):
    if not p.prompt.strip(): raise HTTPException(422,'Prompt cannot be blank')
    if lock.locked(): raise HTTPException(409,'Generation already running')
    s=settings()
    available=await ai_call('GET','/api/tags')
    if p.model not in [m['name'] for m in available.get('models',[])]:
        raise HTTPException(422,'Model is not installed')
    options={'temperature':s.temperature,'num_ctx':s.context}
    if s.mode=='cpu': options['num_gpu']=0
    instructions={'Auto':'Follow the requested language.', 'English':'Respond in English.', 'Hindi':'Respond in Hindi using Devanagari.', 'Hinglish':'Respond in natural Hindi mixed with English, written in Roman script. Do not write an English-only response.'}
    async def stream():
        if lock.locked():
            yield json.dumps({'error':'Generation already running'})+'\n'
            return
        async with lock:
            try:
                async with asyncio.timeout(s.timeout):
                    async with httpx.AsyncClient(timeout=httpx.Timeout(s.timeout,connect=10)) as client:
                        async with client.stream('POST',ollama+'/api/generate',json={'model':p.model,'prompt':p.prompt,'system':instructions[p.language],'stream':True,'options':options}) as r:
                            r.raise_for_status()
                            async for line in r.aiter_lines():
                                if line: yield line+'\n'
            except (httpx.HTTPError,TimeoutError) as e:
                yield json.dumps({'error': 'Generation failed or timed out: '+str(e)})+'\n'
    return StreamingResponse(stream(),media_type='application/x-ndjson',headers={'X-Accel-Buffering':'no','Cache-Control':'no-cache'})

install(app, engine, settings, ollama, lock)

install_story(app, engine, settings, ollama, lock)
install_voice(app, engine)
