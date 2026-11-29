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

class VisualPlan(BaseModel):
    visual: str = Field(min_length=1,max_length=5000)
    animation: str = Field(min_length=1,max_length=2000)
    screen_text: str = Field(min_length=1,max_length=2000)
    code: str = Field(default='',max_length=5000)


def split_script(script, target):
    words = script.split()
    count = min(30, max(1, round(target / 10)), len(words), target)
    boundaries = [0]
    for i in range(1, count):
        ideal = round(len(words)*i/count)
        low = max(boundaries[-1]+1, ideal-3)
        high = min(len(words)-(count-i), ideal+3)
        candidates = [j for j in range(low,high+1) if words[j-1].endswith(('.', '!', '?', '।'))]
        boundaries.append(min(candidates,key=lambda j:abs(j-ideal)) if candidates else max(low,min(high,ideal)))
    boundaries.append(len(words))
    chunks = [' '.join(words[a:b]) for a,b in zip(boundaries,boundaries[1:])]
    story = Story(scenes=[Scene(duration=max(1,len(chunk.split())), narration=chunk, visual='Pending visual plan', animation='Pending motion plan') for chunk in chunks])
    return normalize_durations(story,target)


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
        if any(x.visual=='Pending visual plan' or x.animation=='Pending motion plan' for x in story.scenes):
            raise HTTPException(422,'Complete pending visual plans before saving')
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
                        async def ask(stage, instruction, schema=None, scene=None, total=None):
                            feedback=''
                            for attempt in range(1,4):
                                raw=''; done=False
                                try:
                                    async with asyncio.timeout(s.timeout):
                                        async with client.stream('POST',ollama+'/api/generate',json={'model':s.model,'prompt':prompt+' '+instruction+' '+feedback,**({'format':schema.model_json_schema()} if schema else {}),'stream':True,'options':{**options,'num_predict':min(2500,max(256,p['duration']*12)) if schema is None else 650}}) as r:
                                            r.raise_for_status()
                                            async for line in r.aiter_lines():
                                                if not line: continue
                                                data=json.loads(line)
                                                if data.get('error'): raise ValueError(data['error'])
                                                raw+=data.get('response',''); done=data.get('done',False)
                                                yield event(stage=stage,attempt=attempt,scene=scene,total=total,characters=len(raw),preview=raw if schema is None else None,words=len(raw.split()) if schema is None else None,elapsed=round(time.monotonic()-started,1))
                                    if not done: raise ValueError('Incomplete model response')
                                    if schema is None:
                                        result=Script(narration=raw.strip())
                                        if not p['duration']*1.2 <= len(raw.split()) <= p['duration']*3: raise ValueError('Voice-over word count outside target range')
                                    else:
                                        result=schema.model_validate_json(raw)
                                        if len(result.visual.split())<5 or len(result.animation.split())<3: raise ValueError('Visual needs at least 5 words and animation at least 3 words')
                                    yield result
                                    return
                                except (ValueError, httpx.HTTPError, TimeoutError) as e:
                                    if attempt==3: raise ValueError(f'{stage} failed: {e}') from e
                                    feedback='Correct this issue: '+str(e)[:400]
                        if req.index is None:
                            async for item in ask('Script',f'Write only spoken narration, approximately {p["duration"]*2} words. No headings. Use accurate complete sentences.'):
                                if isinstance(item,str): yield item
                                else: script=item.narration
                            story=split_script(script,p['duration'])
                            indices=range(len(story.scenes))
                        else:
                            story=req.draft.model_copy(deep=True)
                            indices=[req.index]
                        failed=[]
                        for i in indices:
                            scene=story.scenes[i]
                            try:
                                async for item in ask('Visual planner',f'Plan scene {i+1} of {len(story.scenes)} for {scene.duration} seconds. Fixed narration: {scene.narration!r}. Return visual (specific objects and layout, at least 5 words), animation (specific ordered motion, at least 3 words), screen_text (short meaningful caption), code (optional). Do not rewrite narration.',VisualPlan,i+1,len(story.scenes)):
                                    if isinstance(item,str): yield item
                                    else:
                                        for key,value in item.model_dump().items(): setattr(scene,key,value)
                            except ValueError as e:
                                failed.append(i+1)
                                yield event(stage='Scene needs review',scene=i+1,total=len(story.scenes),characters=0,elapsed=round(time.monotonic()-started,1))
                        if failed:
                            yield event(story=story.model_dump(),warning='Visual planning failed for scenes '+', '.join(map(str,failed))+'. Regenerate those scenes before saving.')
                            return
                        validate(p,story)
                        yield event(story=story.model_dump())
                except Exception as e: yield event(error=str(e) or 'Generation timed out')
        return StreamingResponse(stream(),media_type='application/x-ndjson',headers={'X-Accel-Buffering':'no','Cache-Control':'no-cache'})
