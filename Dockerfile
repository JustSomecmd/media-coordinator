FROM python:3.13-slim

LABEL org.opencontainers.image.source="https://github.com/JustSomecmd/ta-feedwatch" \
      org.opencontainers.image.description="Queues new YouTube uploads in TubeArchivist within minutes, from YouTube's channel feeds"

# Debian's security fixes, and time zones for TZ. Nothing else: the service is Python's standard library only.
RUN apt-get update \
    && apt-get -y upgrade \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    WEB_PORT=8095

WORKDIR /app
COPY ta_feedwatch ./ta_feedwatch

VOLUME /data
EXPOSE 8095

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('WEB_PORT', '8095') + '/healthz', timeout=4)"]

CMD ["python", "-m", "ta_feedwatch"]
