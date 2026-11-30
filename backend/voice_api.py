import hashlib, io, json, os, wave, threading
from pathlib import Path
import httpx
from fastapi import HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
ROOT=Path(os.getenv('VOICE_STORAGE','/audio'))
SERVICE=os.getenv('VOICE_URL','http://voice:8000')
LOCK=threading.Lock()
VOICES={'English':['af_heart','am_michael','af_bella','af_nicole','am_adam','edge:en-IN-NeerjaNeural','edge:en-IN-PrabhatNeural','edge:en-US-JennyNeural','edge:en-US-GuyNeural','edge:en-GB-SoniaNeural','edge:en-GB-RyanNeural'],'Hindi':['hf_alpha','hm_omega','edge:hi-IN-SwaraNeural','edge:hi-IN-MadhurNeural'],'Hinglish':['hf_alpha','hm_omega','edge:hi-IN-SwaraNeural','edge:hi-IN-MadhurNeural','edge:en-IN-NeerjaNeural','edge:en-IN-PrabhatNeural']}
for language, code in [('English','en'),('Hindi','hi'),('Hinglish','hi')]:
    VOICES[language].extend(f'chatterbox:{code}:{style}' for style in ('calm','natural','expressive','dramatic'))
class Options(BaseModel):
    voice:str
    speed:float=Field(default=1,ge=.75,le=1.25)
class Generate(Options):
    index:int=Field(ge=0,le=29)
def install_voice(app,engine):
    def load(id):
        with engine.connect() as c:
            p=c.execute(text('SELECT p.language,b.content FROM projects p LEFT JOIN project_storyboards b ON b.project_id=p.id WHERE p.id=:id'),{'id':id}).mappings().first()
        if not p: raise HTTPException(404,'Project not found')
        if not p['content']: raise HTTPException(409,'Save storyboard first')
        return p['language'],json.loads(p['content'])['scenes']
    def path(id,s,o):
        key=hashlib.sha256(json.dumps([s['narration'],o.voice,o.speed],ensure_ascii=False).encode()).hexdigest()
        return ROOT/str(id)/(key+'.wav')
    def check(lang,o):
        if o.voice not in VOICES.get(lang,[]): raise HTTPException(422,'Voice does not match project language')
    def info(id,s,o,i):
        f=path(id,s,o); duration=None
        if f.is_file():
            try:
                with wave.open(str(f),'rb') as w: duration=round(w.getnframes()/w.getframerate(),3)
            except (wave.Error,EOFError): pass
        return {'index':i,'planned':s['duration'],'actual':duration,'url':f'/api/projects/{id}/voice/audio/{i}?voice={o.voice}&speed={o.speed}' if duration is not None else None}
    @app.get('/api/projects/{id}/voice')
    def status(id:int,voice:str,speed:float=1):
        o=Options(voice=voice,speed=speed); lang,scenes=load(id); check(lang,o)
        return [info(id,s,o,i) for i,s in enumerate(scenes)]
    @app.post('/api/projects/{id}/voice/generate')
    def generate(id:int,o:Generate):
        lang,scenes=load(id); check(lang,o)
        if o.index>=len(scenes): raise HTTPException(404,'Scene not found')
        s=scenes[o.index]; f=path(id,s,o)
        if not LOCK.acquire(blocking=False): raise HTTPException(409,'Voice generation already running')
        try:
            try:
                service=os.getenv('EXPRESSIVE_URL','http://expressive:8000') if o.voice.startswith('chatterbox:') else SERVICE
                r=httpx.post(service+'/synthesize',json={'text':s['narration'],'voice':o.voice,'speed':o.speed},timeout=600)
                if not r.is_success: raise ValueError(r.text[:500])
                with wave.open(io.BytesIO(r.content),'rb') as w:
                    if not w.getnframes(): raise ValueError('Empty audio')
            except (httpx.HTTPError,ValueError,wave.Error,EOFError) as e: raise HTTPException(502,'Voice generation failed: '+str(e))
            f.parent.mkdir(parents=True,exist_ok=True); sync_file(id,o).unlink(missing_ok=True); tmp=f.with_suffix('.tmp'); tmp.write_bytes(r.content); tmp.replace(f)
            return info(id,s,o,o.index)
        finally: LOCK.release()
    @app.get('/api/projects/{id}/voice/audio/{index}')
    def audio(id:int,index:int,voice:str,speed:float=1,download:bool=False):
        o=Options(voice=voice,speed=speed); lang,scenes=load(id); check(lang,o)
        if not 0<=index<len(scenes): raise HTTPException(404,'Scene not found')
        f=path(id,scenes[index],o)
        if not f.is_file(): raise HTTPException(404,'Generate current narration audio first')
        return FileResponse(f,media_type='audio/wav',filename=f'scene-{index+1}.wav',content_disposition_type='attachment' if download else 'inline')
    def timeline(id,o):
        lang,scenes=load(id); check(lang,o)
        rows=[info(id,s,o,i) for i,s in enumerate(scenes)]
        if not rows or any(r['actual'] is None for r in rows): raise HTTPException(409,'Generate all current scene audio first')
        cursor=0; result=[]
        for r in rows:
            with wave.open(str(path(id,scenes[r['index']],o)),'rb') as w:
                frames=w.getnframes(); rate=w.getframerate()
            result.append({'index':r['index'],'start':cursor,'duration':frames/rate}); cursor+=frames/rate
        return scenes,result,cursor
    def sync_file(id,o):
        key=hashlib.sha256(json.dumps([o.voice,o.speed]).encode()).hexdigest()
        return ROOT/str(id)/('sync-'+key+'.json')
    def signature(id,scenes,o):
        return hashlib.sha256(json.dumps([[s['narration'],s['duration'],path(id,s,o).stat().st_mtime_ns,path(id,s,o).stat().st_size] for s in scenes],ensure_ascii=False).encode()).hexdigest()
    @app.get('/api/projects/{id}/voice/timeline')
    def get_timeline(id:int,voice:str,speed:float=1):
        o=Options(voice=voice,speed=speed)
        with LOCK:
            lang,scenes=load(id); check(lang,o)
            try:
                saved=json.loads(sync_file(id,o).read_text())
                if saved['signature']==signature(id,scenes,o): return saved['timeline']
            except (OSError,ValueError,KeyError): pass
            return None
    @app.post('/api/projects/{id}/voice/timeline')
    def save_timeline(id:int,o:Options):
        with LOCK:
            scenes,rows,total=timeline(id,o)
            result={'scenes':rows,'total':total}
            f=sync_file(id,o); tmp=f.with_suffix('.tmp')
            tmp.write_text(json.dumps({'signature':signature(id,scenes,o),'timeline':result})); tmp.replace(f)
            return result
    @app.get('/api/projects/{id}/voice/combined')
    def combined(id:int,voice:str,speed:float=1,download:bool=False):
        from fastapi.responses import Response
        o=Options(voice=voice,speed=speed); scenes,_,_=timeline(id,o)
        buf=io.BytesIO(); expected=None
        with wave.open(buf,'wb') as out:
            for s in scenes:
                with wave.open(str(path(id,s,o)),'rb') as w:
                    fmt=(w.getnchannels(),w.getsampwidth(),w.getframerate())
                    if expected is None:
                        expected=fmt; out.setnchannels(fmt[0]); out.setsampwidth(fmt[1]); out.setframerate(fmt[2])
                    if fmt!=expected: raise HTTPException(409,'Audio formats differ; regenerate scenes')
                    out.writeframes(w.readframes(w.getnframes()))
        return Response(buf.getvalue(),media_type='audio/wav',headers={'Content-Disposition':('attachment' if download else 'inline')+'; filename="narration.wav"','Cache-Control':'no-store'})
