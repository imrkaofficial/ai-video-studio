FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends espeak-ng libsndfile1 ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu && pip install --no-cache-dir 'kokoro==0.9.4' soundfile edge-tts fastapi uvicorn 'misaki[en]'
COPY server.py .
ENV HF_HOME=/models
CMD ["uvicorn","server:app","--host","0.0.0.0","--port","8000"]
