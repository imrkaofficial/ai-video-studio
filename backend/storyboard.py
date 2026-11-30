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
    visual_status: str = 'ai'
    visual_error: str = ''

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


LANGUAGE_RULES = {
    'English': 'Write only natural spoken English.',
    'Hindi': 'केवल हिंदी में देवनागरी लिपि में बोलने योग्य वाक्य लिखें। तकनीकी शब्द अंग्रेज़ी में हो सकते हैं। पूरा अंग्रेज़ी वाक्य नहीं लिखें।',
    'Hinglish': 'Hindi is the base language. Write Hindi grammar using Latin letters, with English technical nouns only where natural. Har sentence Hindi mein bolo, Roman letters mein. Example: Aaj hum samjhenge ki database kaise kaam karta hai. Jab app data maangti hai, server us request ka jawab deta hai. Sirf English mein jawab bilkul mat dena.'
}
HINDI_MARKERS = set('hai hain ho tha thi the ka ki ke ko se mein main hum aap tum yeh ye woh kya kaise kyun aur lekin agar toh to nahi nahin hota hoti karte karta karna samjho samjhenge chaliye aaj apne liye isko usko jata jaata sakte sakta isliye jaise jab tab bhi par'.split())

def check_language(script, language):
    tokens = re.findall(r"[A-Za-z]+", script.lower())
    devanagari = len(re.findall(r'[\u0900-\u097f]', script))
    letters = sum(c.isalpha() for c in script)
    latin = sum(len(t) for t in tokens)
    markers = sum(t in HINDI_MARKERS for t in tokens)
    if language == 'Hindi' and devanagari < max(5, (devanagari + latin) * .55):
        raise ValueError('Hindi narration must predominantly use Devanagari, not English')
    if language == 'Hinglish' and (devanagari > 0 or markers < max(3, len(tokens)*.16)):
        raise ValueError('Hinglish requires Roman Hindi grammar mixed with English, not English-only')
    if language == 'English' and (devanagari > 0 or markers > max(4,len(tokens)*.15)):
        raise ValueError('English narration must be in English')
    if re.search(r'(?im)^\s*(visual|animation|screen text|scene \d+|narration)\s*:', script):
        raise ValueError('Return spoken narration only, without production directions')

def split_script(script, target):
    # Never split a sentence just to meet a scene count.
    sentences = re.split(r'(?<=[.!?।])\s+', script.strip())
    sentences = [x.strip() for x in sentences if x.strip()]
    count = min(30, max(1, round(target / 10)), len(sentences), target)
    chunks = []
    remaining = sentences[:]
    for i in range(count):
        group = [remaining.pop(0)]
        ideal = (sum(len(x.split()) for x in group+remaining))/(count-i)
        while len(remaining)>count-i-1 and abs(sum(len(x.split()) for x in group)+len(remaining[0].split())-ideal) <= abs(sum(len(x.split()) for x in group)-ideal):
            group.append(remaining.pop(0))
        chunks.append(' '.join(group))
    if remaining: chunks[-1] += ' ' + ' '.join(remaining)
    story = Story(scenes=[Scene(duration=min(180,max(1,len(chunk.split()))), narration=chunk, visual='Pending visual plan', animation='Pending motion plan') for chunk in chunks])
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


def apply_fallback(scene, error):
    # Generic editable kinetic-text plan; never pretend it is AI-designed.
    caption = scene.narration.split()[0:10]
    scene.screen_text = ' '.join(caption)
    scene.visual = 'Vertical dark gradient canvas with a centered glass panel and the narration caption in large readable type.'
    scene.animation = 'Fade in panel, reveal caption, hold, then fade out.'
    scene.code = ''
    scene.visual_status = 'fallback'
    scene.visual_error = error[:500]


def init_story(c):
    c.execute(text('CREATE TABLE IF NOT EXISTS project_storyboards (project_id BIGINT PRIMARY KEY, content JSON NOT NULL, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE)'))


def install_story(app, engine, settings, ollama, lock):
    def project(id):
        with engine.connect() as c:
            p=c.execute(text('SELECT p.*, EXISTS(SELECT 1 FROM project_storyboards b WHERE b.project_id=p.id) AS storyboard_saved FROM projects p WHERE p.id=:id'),{'id':id}).mappings().first()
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
        p=project(id)
        validate(p,story)
        try: check_language(" ".join(x.narration for x in story.scenes),p["language"])
        except ValueError as e: raise HTTPException(422,str(e))
        # Drafts may contain fallback plans; language and duration still validated.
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
        language=LANGUAGE_RULES[p['language']]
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
                            max_attempts=3 if schema is None else 1
                            for attempt in range(1,max_attempts+1):
                                raw=''; done=False
                                try:
                                    async with asyncio.timeout(s.timeout):
                                        async with client.stream('POST',ollama+'/api/generate',json={'model':s.model,'system': (language+' Return spoken narration only. Never include visual or production directions.' if schema is None else 'Return only valid JSON matching the schema. Visual and animation instructions in English. Use concise concrete descriptions.'),'prompt':(language+f'\nTopic: {p["title"]}. Category: {p["category"]}.\n' if schema is None else 'Create a vertical video scene. '+language+' applies to screen text only.')+' '+instruction+' '+feedback,**({'format':schema.model_json_schema()} if schema else {}),'stream':True,'options':{**options,'num_predict':min(3500,max(384,p['duration']*18)) if schema is None else 700, 'temperature': min(s.temperature,0.2) if schema else min(s.temperature,0.45)}}) as r:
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
                                        check_language(result.narration,p['language'])
                                        if not p['duration']*1.2 <= len(raw.split()) <= p['duration']*3: raise ValueError('Voice-over word count outside target range')
                                    else:
                                        result=schema.model_validate_json(raw)
                                        if len(result.visual.split())<5 or len(result.animation.split())<3: raise ValueError('Visual needs at least 5 words and animation at least 3 words')
                                    yield result
                                    return
                                except (ValueError, httpx.HTTPError, TimeoutError) as e:
                                    if attempt==max_attempts: raise ValueError(f'{stage} failed: {e}') from e
                                    feedback='Previous answer rejected: '+str(e)[:400]+'. Rewrite the entire narration. '+language
                                    if schema is None and 'Hinglish' in p['language'] and 'Hinglish' in str(e):
                                        feedback += ' Translate the ideas into Roman Hindi, not English. Example style: Aaj hum baat karenge. Iska matlab kya hai? Chaliye ek example se samajhte hain. '+raw[:2500]
                        if req.index is None:
                            async for item in ask('Script',f'Write only spoken narration in the required language, approximately {p["duration"]*2} words. No headings, visual directions, or references to the production process. Use a conversational creator voice: open with a compelling question or hook, vary sentence length, use natural punctuation and transitions, emphasize contrasts through wording, and finish with a memorable takeaway. Do not include emotion tags or stage directions. Use accurate complete sentences. Avoid blanket claims about technology.'):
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
                                        scene.visual_status='ai'; scene.visual_error=''
                            except ValueError as e:
                                failed.append(i+1)
                                apply_fallback(scene, str(e))
                                yield event(stage='Scene needs review',scene=i+1,total=len(story.scenes),characters=0,elapsed=round(time.monotonic()-started,1))
                        if failed:
                            yield event(story=story.model_dump(),warning='Visual planning failed for scenes '+', '.join(map(str,failed))+'. Fallback plans added; review or regenerate them. Draft can be saved.')
                            return
                        validate(p,story)
                        check_language(' '.join(x.narration for x in story.scenes),p['language'])
                        yield event(story=story.model_dump())
                except Exception as e: yield event(error=str(e) or 'Generation timed out')
        return StreamingResponse(stream(),media_type='application/x-ndjson',headers={'X-Accel-Buffering':'no','Cache-Control':'no-cache'})
