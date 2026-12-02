FROM python:3.13-slim

LABEL org.opencontainers.image.source="https://github.com/JustSomecmd/media-coordinator" \
      org.opencontainers.image.description="Coordinates TubeArchivist, Jellyfin and the JRWI archiver for the apps; its feed reader (ROLE=feeds) queues new YouTube uploads within minutes"

# Debian's security fixes, and time zones for TZ.
RUN apt-get update \
    && apt-get -y upgrade \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ROLE=coordinator \
    DATA_DIR=/data \
    WEB_PORT=8095

WORKDIR /app
# Two packages beyond Python's standard library: websockets (Jellyfin's live connection) and
# cryptography (encrypting UnifiedPush messages).
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY media_coordinator ./media_coordinator

VOLUME /data
EXPOSE 8095

# The coordinator answers /healthz; the feed reader touches a file every turn of its loop.
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-m", "media_coordinator", "health"]

CMD ["python", "-m", "media_coordinator"]
