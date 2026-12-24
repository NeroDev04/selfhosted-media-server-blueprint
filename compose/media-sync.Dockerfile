# Minimal stdlib-only container image for the optional media-sync daemon.
# No third-party Python packages are required.
# Pass build-arg INSTALL_FFMPEG=true (or set MEDIA_SYNC_INSTALL_FFMPEG=true in
# .env) if you want ffprobe available inside the container.

FROM python:3.12-alpine

ARG INSTALL_FFMPEG=false
RUN if [ "$INSTALL_FFMPEG" = "true" ]; then apk add --no-cache ffmpeg; fi

WORKDIR /app
COPY scripts/media_sync.py /app/media_sync.py
COPY scripts/toolkit /app/toolkit

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

CMD ["python", "-u", "/app/media_sync.py"]
