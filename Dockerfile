# Single-stage Python image — small, fast to build, plenty for this app.
# Pillow needs libjpeg + zlib at runtime; everything else is pure Python.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080 \
    BUILDER_DIR=/data/builder \
    FLASK_SECURE_COOKIES=1

# Pillow runtime libs — JPEG/PNG/WEBP support
RUN apt-get update && apt-get install -y --no-install-recommends \
        libjpeg62-turbo zlib1g libwebp7 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install deps first so layer caching kicks in on code-only changes
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# App code
COPY app.py scraper.py tryon_api.py ./
COPY templates ./templates
COPY static    ./static

# Persistent volume mount-point.  Fly will attach a volume here on first
# deploy via fly.toml; the directory is created so local Docker runs
# without a volume still work.
RUN mkdir -p /data/builder

EXPOSE 8080

# Single gunicorn worker (image-edit calls are network-bound, so threads
# beat workers for memory).  Bump --threads if you see request queueing.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "4", \
     "--timeout", "120", "app:app"]
