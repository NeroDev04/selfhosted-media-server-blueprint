# Minimal stdlib-only container image for the optional media-sync daemon.
# No third-party Python packages are required by default.
# Pass build-arg INSTALL_FFMPEG=true (or set MEDIA_SYNC_INSTALL_FFMPEG=true in
# .env) if you want ffprobe available inside the container.
# Pass build-arg INSTALL_BANNERS=true (or set MEDIA_SYNC_INSTALL_BANNERS=true in
# .env) to install optional pinned Pillow + Noto fonts for modern composite
# cinema-hero PNG banners (classic/text-only mode stays pure stdlib).

FROM python:3.12.16-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc

ARG INSTALL_FFMPEG=false
ARG INSTALL_BANNERS=false
RUN if [ "$INSTALL_FFMPEG" = "true" ]; then apk add --no-cache ffmpeg; fi

COPY requirements-banners.txt /tmp/requirements-banners.txt
RUN if [ "$INSTALL_BANNERS" = "true" ]; then \
        apk add --no-cache font-noto && \
        pip install --no-cache-dir --disable-pip-version-check -r /tmp/requirements-banners.txt; \
    fi && rm -f /tmp/requirements-banners.txt

WORKDIR /app
COPY scripts/media_sync.py /app/media_sync.py
COPY scripts/toolkit /app/toolkit

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

CMD ["python", "-u", "/app/media_sync.py"]
