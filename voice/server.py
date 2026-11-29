import io, threading, asyncio, subprocess
import edge_tts
import numpy as np
import soundfile as sf
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field
from kokoro import KPipeline
app = FastAPI()
lock = threading.Lock()
pipelines = {}
VOICES = {'af_heart':'a','af_bella':'a','af_nicole':'a','am_adam':'a','am_michael':'a','hf_alpha':'h','hm_omega':'h'}
class Request(BaseModel):
    text: str = Field(min_length=1,max_length=5000)
    voice: str
    speed: float = Field(ge=.75,le=1.25)
@app.get('/health')
def health(): return {'online':True}
@app.post('/synthesize')
def synthesize(req:Request):
    if req.voice.startswith('edge:'):
        allowed={'en-IN-NeerjaNeural','en-IN-PrabhatNeural','en-US-JennyNeural','en-US-GuyNeural','en-GB-SoniaNeural','en-GB-RyanNeural','hi-IN-SwaraNeural','hi-IN-MadhurNeural'}
        name=req.voice[5:]
        if name not in allowed: raise HTTPException(422,'Unsupported voice')
        async def render():
            chunks=[]
            async for chunk in edge_tts.Communicate(req.text,name,rate=f'{round((req.speed-1)*100):+d}%').stream():
                if chunk['type']=='audio': chunks.append(chunk['data'])
            return b''.join(chunks)
        try:
            data=asyncio.run(asyncio.wait_for(render(),timeout=120))
            wav=subprocess.run(['ffmpeg','-v','error','-i','pipe:0','-ac','1','-ar','24000','-c:a','pcm_s16le','-f','wav','pipe:1'],input=data,capture_output=True,check=True,timeout=60).stdout
            samples,rate=sf.read(io.BytesIO(wav)); buf=io.BytesIO(); sf.write(buf,samples,rate,format='WAV',subtype='PCM_16')
            return Response(buf.getvalue(),media_type='audio/wav')
        except Exception as e: raise HTTPException(502,'Online voice unavailable: '+str(e))
    if req.voice not in VOICES: raise HTTPException(422,'Unsupported voice')
    with lock:
        lang=VOICES[req.voice]
        if lang not in pipelines: pipelines[lang]=KPipeline(lang_code=lang,repo_id='hexgrad/Kokoro-82M',device='cpu')
        chunks=[np.asarray(audio) for _,_,audio in pipelines[lang](req.text,voice=req.voice,speed=req.speed) if audio is not None]
        if not chunks: raise HTTPException(422,'No audio generated')
        buf=io.BytesIO(); sf.write(buf,np.concatenate(chunks),24000,format='WAV',subtype='PCM_16')
        return Response(buf.getvalue(),media_type='audio/wav')
