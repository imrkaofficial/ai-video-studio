import asyncio, json, time, re
import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

class Scene(BaseModel):
    duration: int = Field(ge=1, le=180)
    narration: str = Field(min_length=1,max_length=5000)
    visual: str = Field(min_length=1,max_length=5000)
    animation: str = Field(min_length=1,max_length=2000)
    screen_text: str = Field(default='',max_length=2000)
    code: str = Field(default='',max_length=5000)

class Story(BaseModel):
    scenes: list[Scene] = Field(min_length=1,max_length=30)

class Script(BaseModel):
    narration: str = Field(min_length=1,max_length=12000)

def quality(story, target):
    words = sum(len(x.narration.split()) for x in story.scenes)
    if words < target * 1.2 or words > target * 3:
        raise ValueError(f"Narration has {words} words; expected approximately {int(target*1.2)}–{target*3} words")
    for x in story.scenes:
        if len(x.narration.split()) < max(2, int(x.duration * 0.8)) or len(x.visual.split()) < 5 or len(x.animation.split()) < 3:
            raise ValueError("Scene needs complete narration and detailed visual and motion instructions")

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
        prompt=f"Create an accurate engaging vertical video about {p['title']} ({p['category']}). Narration and screen text: {language}. Visual and motion instructions in English. Write natural spoken sentences, never keywords. Aim for 2 words per second. Choose structure and scene count based on content. Describe specific objects, layout, movement and sequence. Code only when relevant. No markdown."
        if req.index is not None:
            old=req.draft.scenes[req.index]
        def event(**kw): return json.dumps(kw,ensure_ascii=False)+'\n'
        async def stream():
            if lock.locked(): yield event(error='AI busy'); return
            async with lock:
                started=time.monotonic()
                options={'temperature':s.temperature,'num_ctx':s.context,'num_predict':2500}
                if s.mode=='cpu': options['num_gpu']=0
                try:
                    async with httpx.AsyncClient(timeout=httpx.Timeout(s.timeout,connect=10)) as client:
                        script=''; feedback=''
                        stages=['Script','Storyboard'] if req.index is None else ['Scene']
                        for stage in stages:
                            for attempt in range(3):
                                if stage=='Script':
                                    schema=Script; instruction=f'Write ONLY the spoken voice-over as plain text, no JSON, headings or scene labels. Write approximately {p["duration"]*2} words for {p["duration"]} seconds. Use complete sentences.'
                                elif stage=='Storyboard':
                                    schema=Story; instruction=f'Split this voice-over into content-driven scenes, copying every word verbatim in order without adding or omitting text: {script}. Integer durations totaling {p["duration"]}. Each scene needs duration, narration, visual, animation, screen_text, code.'
                                else:
                                    schema=Scene; instruction=f'Replace scene {req.index+1}, duration {old.duration} seconds. Neighboring context: '+json.dumps([x.narration for x in req.draft.scenes[max(0,req.index-1):req.index+2]],ensure_ascii=False)
                                raw=''; done=False
                                async with asyncio.timeout(s.timeout):
                                    async with client.stream('POST',ollama+'/api/generate',json={'model':s.model,'prompt':prompt+' '+instruction+' '+feedback,**({} if stage=='Script' else {'format':schema.model_json_schema()}),'stream':True,'options':{**options,'num_predict':min(2500,max(256,p['duration']*12))} if stage=='Script' else options}) as r:
                                        r.raise_for_status()
                                        async for line in r.aiter_lines():
                                            if not line: continue
                                            data=json.loads(line)
                                            if data.get('error'): raise ValueError(data['error'])
                                            raw+=data.get('response',''); done=data.get('done',False)
                                            yield event(stage=stage,attempt=attempt+1,characters=len(raw),preview=raw if stage=='Script' else None,words=len(raw.split()) if stage=='Script' else None,elapsed=round(time.monotonic()-started,1),tokens=data.get('eval_count'),speed=round(data['eval_count']*1e9/data['eval_duration'],2) if data.get('eval_duration') and data.get('eval_count') else None)
                                try:
                                    if not done: raise ValueError('Incomplete model response')
                                    result=Script(narration=raw.strip()) if stage=='Script' else schema.model_validate_json(raw)
                                    if stage=='Script':
                                        script=result.narration
                                        if not p['duration']*1.2 <= len(script.split()) <= p['duration']*3: raise ValueError(f'Voice-over has {len(script.split())} words; expected {int(p["duration"]*1.2)} to {p["duration"]*3} words. Rewrite to approximately {p["duration"]*2} words.')
                                    elif stage=='Storyboard':
                                        story=normalize_durations(result,p['duration']); quality(story,p['duration'])
                                        if ' '.join(' '.join(x.narration for x in story.scenes).split()) != ' '.join(script.split()):
                                            raise ValueError('Scene narration must reproduce the complete approved script verbatim, in order.')
                                    else:
                                        result.duration=old.duration
                                        quality(Story(scenes=[result]),old.duration)
                                        story=req.draft.model_copy(deep=True); story.scenes[req.index]=result
                                    feedback=''; break
                                except ValueError as e:
                                    if attempt==2: raise
                                    feedback='Correct the previous output: '+str(e)[:500]+(' Previous narration: '+raw[:12000] if stage=='Script' else '')
                        validate(p,story)
                        yield event(story=story.model_dump())
                except Exception as e: yield event(error=str(e) or 'Generation timed out')
        return StreamingResponse(stream(),media_type='application/x-ndjson',headers={'X-Accel-Buffering':'no','Cache-Control':'no-cache'})
