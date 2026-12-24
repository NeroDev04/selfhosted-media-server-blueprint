# Minimal stdlib-only container image for the optional media-sync daemon.
# No third-party Python packages are required.
# Uncomment the `apk add` line below only if you want ffprobe available inside
# the container for media integrity checks.

FROM python:3.12-alpine

# RUN apk add --no-cache ffmpeg

WORKDIR /app
COPY scripts/media_sync.py /app/media_sync.py
COPY scripts/toolkit /app/toolkit

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

CMD ["python", "-u", "/app/media_sync.py"]
