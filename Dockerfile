FROM python:3.11-slim

ARG WHISPER_MODEL_SIZE=tiny
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    WHISPER_MODEL_SIZE=${WHISPER_MODEL_SIZE} \
    WHISPER_CACHE_DIR=/opt/whisper

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# הורדת מודל Whisper בזמן הבנייה - כדי שהשיחה הראשונה לא תחכה להורדה
RUN python -c "from faster_whisper import download_model; download_model('${WHISPER_MODEL_SIZE}', cache_dir='/opt/whisper')" \
    || echo "model pre-download skipped"

COPY israel_meteo_ivr.py server.py ./

EXPOSE 8000
CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
