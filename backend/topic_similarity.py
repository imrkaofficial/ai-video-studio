import re
import math
import httpx
from fastapi import HTTPException

MODEL = 'nomic-embed-text'
def norm(s):
    return re.sub(r'[^\w]+', '', s.casefold())

def embedding(client, base, titles):
    try:
        r=client.post(base+'/api/embed',json={'model':MODEL,'input':titles}); r.raise_for_status()
        vectors=r.json()['embeddings']
        if len(vectors)!=len(titles): raise ValueError('Invalid embedding count')
        return vectors
    except (httpx.HTTPError, ValueError, KeyError) as e:
        raise HTTPException(503, 'Local embedding unavailable. Run ollama pull nomic-embed-text and retry.') from e

def cosine(a,b):
    if len(a)!=len(b): raise ValueError('Embedding dimension mismatch')
    return sum(x*y for x,y in zip(a,b))/(math.sqrt(sum(x*x for x in a)*sum(y*y for y in b)) or 1)

def similar(title, existing, base):
    for old in existing:
        if norm(title)==norm(old): return old
    if not existing: return None
    with httpx.Client(timeout=90) as client:
        v=embedding(client,base,['search_document: '+title])[0]
        for i in range(0,len(existing),32):
            batch=existing[i:i+32]
            vectors=embedding(client,base,['search_document: '+x for x in batch])
            for old,w in zip(batch,vectors):
                if cosine(v,w)>=0.85: return old
    return None
