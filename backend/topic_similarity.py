import re, math, json, hashlib
import httpx
from fastapi import HTTPException
from sqlalchemy import text
MODEL='nomic-embed-text'
def norm(s): return re.sub(r'[^\w]+','',s.casefold())
def cosine(a,b):
    if len(a)!=len(b): raise ValueError('Embedding dimension mismatch')
    return max(-1,min(1,sum(x*y for x,y in zip(a,b))/(math.sqrt(sum(x*x for x in a)*sum(y*y for y in b)) or 1)))
async def vectors(engine,client,base,titles,revision):
    keys={t:hashlib.sha256((revision+'\0'+t).encode()).hexdigest() for t in titles}
    found={}
    with engine.connect() as c:
        for t,k in keys.items():
            v=c.execute(text('SELECT vector FROM topic_embedding_cache WHERE cache_key=:k'),{'k':k}).scalar()
            if v: found[t]=json.loads(v)
    missing=[t for t in keys if t not in found]
    for i in range(0,len(missing),32):
        batch=missing[i:i+32]
        r=await client.post(base+'/api/embed',json={'model':MODEL,'input':['search_document: '+t for t in batch]});r.raise_for_status()
        vs=r.json()['embeddings']
        if len(vs)!=len(batch): raise ValueError('Invalid embedding count')
        with engine.begin() as c:
            for t,v in zip(batch,vs):
                found[t]=v
                c.execute(text('INSERT IGNORE INTO topic_embedding_cache(cache_key,vector) VALUES (:k,:v)'),{'k':keys[t],'v':json.dumps(v)})
    return found

def match(title,existing,vs,threshold=.92):
    for old in existing:
        if norm(title)==norm(old): return old,1.0,'exact'
    best=max(((cosine(vs[title],vs[old]),old) for old in existing),default=(0,None))
    return (best[1],best[0],'semantic') if best[0]>=threshold else None
