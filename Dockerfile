FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/wl03355609/tidal-guard" \
      org.opencontainers.image.description="Bring back TIDAL tracks lost when a release is taken down and re-published"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TIDAL_GUARD_CONFIG=/config/config.toml \
    TIDAL_GUARD_STATE_DIR=/data \
    TIDAL_GUARD_INTERVAL=600 \
    TIDAL_GUARD_LOGIN_HINT="docker compose run --rm tidal-guard login"

RUN pip install --no-cache-dir tidalapi==0.8.11 \
 && useradd --system --uid 10001 --home-dir /data --shell /usr/sbin/nologin tidalguard \
 && mkdir -p /data /config \
 && chown tidalguard:tidalguard /data \
 && chmod 700 /data

WORKDIR /app
COPY tidal_guard.py official_api.py ./

USER tidalguard
VOLUME ["/data"]

ENTRYPOINT ["python", "/app/tidal_guard.py"]
CMD ["loop"]
