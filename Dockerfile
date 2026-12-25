FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tesseract-ocr tesseract-ocr-fra ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir -U yt-dlp
COPY app.py page.html memoire.py sources.py base.py cuisine.py cuisine_noms.json cuisine_ing.json faits_verifies.py ./
CMD uvicorn app:app --host 0.0.0.0 --port ${PORT:-10000}
