import asyncio, json
import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

class Scene(BaseModel):
    duration: int = Field(ge=1, le=180)
    narration: str = Field(min_length=1,max_length=5000)
    visual: str = Field(min_length=1,max_length=5000)
    animation: str = Field(min_length=1,max_length=100)
    screen_text: str = Field(default='',max_length=2000)
    code: str = Field(default='',max_length=5000)

class Story(BaseModel):
    scenes: list[Scene] = Field(min_length=1,max_length=30)

class Generate(BaseModel):
    index: int | None = Field(default=None,ge=0,le=29)
    draft: Story | None = None


def normalize_durations(story, target):
    # Allocate integer seconds proportionally, with at least one per scene.
    scenes = story.scenes
    if len(scenes) > target:
        raise ValueError('Too many scenes for project duration; regenerate with fewer scenes')
    if sum(s.duration for s in scenes) == target:
        return story
    remaining = target - len(scenes)
    weights = [s.duration for s in scenes]
    total = sum(weights)
    shares = [divmod(remaining * w, total) for w in weights]
    durations = [1 + q for q, r in shares]
    order = sorted(range(len(scenes)), key=lambda i: shares[i][1], reverse=True)
    for i in order[:target-sum(durations)]:
        durations[i] += 1
    for scene, duration in zip(scenes, durations):
        scene.duration = duration
    return story


def init_story(c):
    c.execute(text('CREATE TABLE IF NOT EXISTS project_storyboards (project_id BIGINT PRIMARY KEY, content JSON NOT NULL, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE)'))


def install_story(app, engine, settings, ollama, lock):
    def project(id):
        with engine.connect() as c:
            p=c.execute(text('SELECT * FROM projects WHERE id=:id'),{'id':id}).mappings().first()
            if not p: raise HTTPException(404,'Project not found')
            return dict(p)
    def read(id):
        p=project(id)
        with engine.connect() as c:
            raw=c.execute(text('SELECT content FROM project_storyboards WHERE project_id=:id'),{'id':id}).scalar()
        return {'project':p,'story':json.loads(raw) if raw else None}
    def validate(p, story):
        if sum(s.duration for s in story.scenes)!=p['duration']:
            raise HTTPException(422,'Scene durations must equal project duration')
    @app.get('/api/projects/{id}/storyboard')
    def get_story(id:int): return read(id)
    @app.put('/api/projects/{id}/storyboard')
    def save_story(id:int, story:Story):
        validate(project(id),story)
        with engine.begin() as c:
            c.execute(text('INSERT INTO project_storyboards(project_id,content) VALUES (:id,:content) ON DUPLICATE KEY UPDATE content=:content'),{'id':id,'content':story.model_dump_json()})
        return story
    @app.post('/api/projects/{id}/storyboard/generate')
    async def generate(id:int, req:Generate):
        p=project(id); s=settings()
        if req.index is not None:
            if not req.draft or req.index>=len(req.draft.scenes): raise HTTPException(422,'Invalid scene index')
            validate(p,req.draft)
        if lock.locked(): raise HTTPException(409,'AI busy')
        language={'English':'English','Hindi':'Hindi in Devanagari','Hinglish':'Natural Hindi mixed with English in Roman script, not English-only'}[p['language']]
        prompt=f"Create an accurate educational vertical short about {p['title']} ({p['category']}). Narration and screen text must use {language}. Visual instructions in English. Use concise narration at about 2 words per second, Choose a storytelling structure and visual approach appropriate to the topic. Animation labels are descriptive, not a fixed list. No markdown."
        if req.index is None:
            schema=Story.model_json_schema(); prompt+=f" Choose the number of scenes based on content and pacing, between 1 and min(30, project duration in seconds). Return integer durations totaling exactly {p['duration']} seconds. Each scene has duration, narration, visual, animation, screen_text, code."
        else:
            schema=Scene.model_json_schema(); old=req.draft.scenes[req.index]; prompt+=f" Replace only scene {req.index+1}, keep duration exactly {old.duration}. Context: {req.draft.model_dump_json()}"
        def event(**kw): return json.dumps(kw,ensure_ascii=False)+'\n'
        async def stream():
            if lock.locked(): yield event(error='AI busy'); return
            async with lock:
                try:
                    options={'temperature':s.temperature,'num_ctx':s.context,'num_predict':2500}
                    if s.mode=='cpu': options['num_gpu']=0
                    raw=''; done=False
                    async with asyncio.timeout(s.timeout):
                        async with httpx.AsyncClient(timeout=httpx.Timeout(s.timeout,connect=10)) as client:
                            async with client.stream('POST',ollama+'/api/generate',json={'model':s.model,'prompt':prompt,'format':schema,'stream':True,'options':options}) as r:
                                r.raise_for_status()
                                async for line in r.aiter_lines():
                                    if not line: continue
                                    data=json.loads(line)
                                    if data.get('error'): raise ValueError(data['error'])
                                    raw+=data.get('response',''); done=data.get('done',False)
                                    yield event(characters=len(raw))
                    if not done: raise ValueError('Incomplete model response')
                    if req.index is None: story=normalize_durations(Story.model_validate_json(raw), p['duration'])
                    else:
                        scene=Scene.model_validate_json(raw); scene.duration=old.duration
                        story=req.draft.model_copy(deep=True); story.scenes[req.index]=scene
                    validate(p,story)
                    yield event(story=story.model_dump())
                except Exception as e: yield event(error=str(e) or 'Generation timed out')
        return StreamingResponse(stream(),media_type='application/x-ndjson',headers={'X-Accel-Buffering':'no','Cache-Control':'no-cache'})
