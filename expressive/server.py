import traceback
import io, threading, subprocess
import soundfile as sf
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field
app=FastAPI()
lock=threading.Lock()
models={}
class Request(BaseModel):
    text:str=Field(min_length=1,max_length=5000)
    voice:str
    speed:float=Field(ge=.75,le=1.25)
@app.get('/health')
def health(): return {'online':True,'loaded':list(models)}
@app.post('/synthesize')
def synthesize(req:Request):
    parts=req.voice.split(':')
    levels={'calm':.3,'natural':.5,'expressive':.8,'dramatic':1.0}
    if len(parts)!=3 or parts[0]!='chatterbox' or parts[1] not in ('en','hi') or parts[2] not in levels: raise HTTPException(422,'Unsupported expressive voice')
    _,lang,style=parts
    with lock:
        try:
            if lang not in models:
                models.clear()
                if lang=='en':
                    from chatterbox.tts import ChatterboxTTS
                    models[lang]=ChatterboxTTS.from_pretrained(device='cpu')
                else:
                    from chatterbox.mtl_tts import ChatterboxMultilingualTTS
                    models[lang]=ChatterboxMultilingualTTS.from_pretrained(device='cpu')
            model=models[lang]
            kwargs={'exaggeration':levels[style],'cfg_weight':.5}
            if lang!='en': kwargs['language_id']=lang
            audio=model.generate(req.text,**kwargs)
            buf=io.BytesIO(); sf.write(buf,audio.detach().cpu().numpy().reshape(-1),model.sr,format='WAV',subtype='PCM_16')
            wav=subprocess.run(['ffmpeg','-v','error','-i','pipe:0','-af',f'atempo={req.speed}','-ac','1','-ar','24000','-f','wav','pipe:1'],input=buf.getvalue(),capture_output=True,check=True,timeout=60).stdout
            samples,rate=sf.read(io.BytesIO(wav)); out=io.BytesIO(); sf.write(out,samples,rate,format='WAV',subtype='PCM_16')
            return Response(out.getvalue(),media_type='audio/wav')
        except Exception as e: 
            traceback.print_exc()
            raise HTTPException(
                status_code=502,
                detail=f"Expressive synthesis failed: {type(e).__name__}: {e}"
                ) from e
