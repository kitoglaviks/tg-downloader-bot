FROM node:24-bookworm-slim AS javascript
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY --from=javascript /usr/local/bin/node /usr/local/bin/node
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates libstdc++6 libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && node --version && ffprobe -version >/dev/null \
    && useradd --create-home --uid 10001 bot
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt && python -m pip check
COPY videobot/ ./videobot/
RUN install -d -o bot -g bot -m 750 /data
ENV DB_PATH=/data/bot.sqlite3
USER bot
CMD ["python", "-m", "videobot"]
