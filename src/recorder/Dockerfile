# Recorder worker: Chromium + Xvfb + PulseAudio + FFmpeg behind a tiny node
# API. The image is built from this directory; node_modules are installed at
# build time with `npm ci`.
FROM node:22-bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium xvfb x11-utils pulseaudio pulseaudio-utils ffmpeg \
    tini procps curl ca-certificates libnss3-tools python3 \
    fonts-liberation dbus-x11 \
    && rm -rf /var/lib/apt/lists/*
COPY ca.crt /usr/local/share/ca-certificates/site-ca.crt
RUN update-ca-certificates && mkdir -p /root/.pki/nssdb \
    && certutil -N -d sql:/root/.pki/nssdb --empty-password \
    && certutil -A -d sql:/root/.pki/nssdb -n site-ca -t "C,," \
       -i /usr/local/share/ca-certificates/site-ca.crt
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev
COPY server.js p63-observer.js ./
COPY pool-loopback-supervisor.py /app/pool-loopback-supervisor.py
COPY entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh
ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
