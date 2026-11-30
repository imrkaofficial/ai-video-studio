FROM python:3.12-slim AS wheels

RUN python -m pip install --no-cache-dir --upgrade pip packaging "wheel>=0.46.2"

COPY prepare_wheels.py /tmp/prepare_wheels.py

RUN mkdir /wheels && python /tmp/prepare_wheels.py


FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/models

RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends libsndfile1 ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    python -m pip install --upgrade pip "setuptools>=78.1.1,<81" && \
    python -m pip install torch==2.10.0 torchaudio==2.10.0 --index-url https://download.pytorch.org/whl/cpu && \
    python -m pip install -r requirements.txt /wheels/*.whl && \
    python -m pip check && \
    python -c "import pkg_resources; import perth; assert callable(perth.PerthImplicitWatermarker); from chatterbox.tts import ChatterboxTTS; from chatterbox.mtl_tts import ChatterboxMultilingualTTS; print('All imports OK')" && \
    python -m pip uninstall -y pip

COPY server.py .

CMD ["uvicorn","server:app","--host","0.0.0.0","--port","8000"]