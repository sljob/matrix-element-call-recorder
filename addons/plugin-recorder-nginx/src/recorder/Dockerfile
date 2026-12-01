# Explicit --build-local only. Existing recorder-p44 is never rebuilt.
FROM node:22-bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive NODE_ENV=production DISPLAY=:99     CHROME_PATH=/usr/bin/chromium PUPPETEER_SKIP_DOWNLOAD=1
RUN apt-get update && apt-get install -y --no-install-recommends     chromium ffmpeg pulseaudio pulseaudio-utils xvfb x11-utils curl     ca-certificates fonts-dejavu-core fonts-liberation bash     && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY package.json ./
RUN npm install --omit=dev --no-audit --no-fund && npm cache clean --force
COPY server.js entrypoint.sh ./
COPY p63-observer.js /app/p63-observer.mjs
RUN chmod +x /app/entrypoint.sh && mkdir -p /profile /output && chmod 700 /profile
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3     CMD curl -fsS "http://127.0.0.1:${PORT:-8788}/health" || exit 1
ENTRYPOINT ["/app/entrypoint.sh"]
