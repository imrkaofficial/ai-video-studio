import io, threading
import numpy as np
import soundfile as sf
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field
from kokoro import KPipeline
app = FastAPI()
lock = threading.Lock()
pipelines = {}
VOICES = {'af_heart':'a','am_michael':'a','hf_alpha':'h','hm_omega':'h'}
class Request(BaseModel):
    text: str = Field(min_length=1,max_length=5000)
    voice: str
    speed: float = Field(ge=.75,le=1.25)
@app.get('/health')
def health(): return {'online':True}
@app.post('/synthesize')
def synthesize(req:Request):
    if req.voice not in VOICES: raise HTTPException(422,'Unsupported voice')
    with lock:
        lang=VOICES[req.voice]
        if lang not in pipelines: pipelines[lang]=KPipeline(lang_code=lang,repo_id='hexgrad/Kokoro-82M',device='cpu')
        chunks=[np.asarray(audio) for _,_,audio in pipelines[lang](req.text,voice=req.voice,speed=req.speed) if audio is not None]
        if not chunks: raise HTTPException(422,'No audio generated')
        buf=io.BytesIO(); sf.write(buf,np.concatenate(chunks),24000,format='WAV',subtype='PCM_16')
        return Response(buf.getvalue(),media_type='audio/wav')
