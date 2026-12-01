#!/bin/bash
# ==========================================================================
#  Worker entrypoint: virtual display, audio sink, then the HTTP shim.
#
#  Order matters. FFmpeg grabs :99 with x11grab and the "virtual_speaker"
#  pulse sink; both must exist before the first /start or the first frame
#  and the audio track come out empty.
# ==========================================================================
set -Eeuo pipefail

DISPLAY_NUM="${DISPLAY:-:99}"
SCREEN="${SCREEN_GEOMETRY:-1920x1080x24}"

log() { printf '%s [entrypoint] %s\n' "$(date -u +%H:%M:%S)" "$*"; }

# --- virtual X ------------------------------------------------------------
if xdpyinfo -display "$DISPLAY_NUM" >/dev/null 2>&1; then log "display already occupied"; exit 1; fi
if ! xdpyinfo -display "$DISPLAY_NUM" >/dev/null 2>&1; then
    log "starting Xvfb on $DISPLAY_NUM at $SCREEN"
    rm -f "/tmp/.X${DISPLAY_NUM#:}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM#:}" 2>/dev/null || true
    export XAUTHORITY=/tmp/recorder.xauth
    umask 077
    # Encode one MIT-MAGIC-COOKIE-1 record. The X server still requires
    # authentication; no xauth binary or shared /tmp mount is necessary.
    node - "$XAUTHORITY" "${DISPLAY_NUM#:}" <<'NODE'
const fs = require('node:fs');
const field = b => { const n = Buffer.alloc(2); n.writeUInt16BE(b.length); return Buffer.concat([n,b]); };
const fields = [Buffer.alloc(0),Buffer.from(process.argv[3]),Buffer.from('MIT-MAGIC-COOKIE-1'),require('node:crypto').randomBytes(16)];
fs.writeFileSync(process.argv[2], Buffer.concat([Buffer.from([255,255]),...fields.map(field)]), {mode:0o600});
NODE
    Xvfb "$DISPLAY_NUM" -screen 0 "$SCREEN" -nolisten tcp -auth /tmp/recorder.xauth +extension RANDR +render -noreset &
    for _ in $(seq 1 30); do
        xdpyinfo -display "$DISPLAY_NUM" >/dev/null 2>&1 && break
        sleep 0.5
    done
    xdpyinfo -display "$DISPLAY_NUM" >/dev/null 2>&1 || {
        log "Xvfb did not come up"; exit 1;
    }
fi
log "display $DISPLAY_NUM ready"

# One explicit per-container Unix socket; the observer uses the same socket.
export PULSE_SERVER=unix:/tmp/pulse/native
mkdir -p /tmp/pulse
pulseaudio --exit-idle-time=-1 --disallow-exit -n \
  --load="module-native-protocol-unix socket=/tmp/pulse/native" \
  --load="module-null-sink sink_name=virtual_speaker" \
  --load=module-always-sink --daemonize=yes --log-target=stderr
pactl info >/dev/null
pactl set-default-sink virtual_speaker
pactl list short sources | grep -F virtual_speaker.monitor >/dev/null
# --- chromium path --------------------------------------------------------
# vendor/p63-observer.js launches CHROME_PATH (playwright image layout). Older
# builds hardcoded /usr/bin/chromium, and the upstream copy still does when the
# env var is absent, so provide the symlink as a fallback (#12a).
if [ -n "${CHROME_PATH:-}" ] && [ -x "${CHROME_PATH}" ]; then
    if [ ! -e /usr/bin/chromium ]; then
        ln -s "$CHROME_PATH" /usr/bin/chromium 2>/dev/null && log "chromium symlink -> $CHROME_PATH" || true
    fi
fi

# --- audio preflight ------------------------------------------------------
# The single most expensive class of failure was finding out only after the
# recording finished that the pulse source did not exist (#20/#21). Check it
# here, once, and say so loudly instead of producing a silent file later.
if pactl list short sources 2>/dev/null | grep -q "^.*${PULSE_SRC:-virtual_speaker.monitor}"; then
    log "audio source ${PULSE_SRC:-virtual_speaker.monitor} present"
else
    log "WARNING: audio source ${PULSE_SRC:-virtual_speaker.monitor} MISSING - recordings will be video-only"
fi

# --- profile state --------------------------------------------------------
mkdir -p "$PROFILE_DIR" "$OUTPUT_DIR"
if [ -d "$PROFILE_DIR/Default" ]; then
    log "persistent Chromium profile present"
else
    log "no profile yet — first recording will perform Matrix login as $RECORDER_USER"
fi

# --- keep the entrypoint small: exec the shim ----------------------------
log "starting worker on port ${PORT:-8788}"
cd "${RECORDER_CODE_DIR:-/app}"
exec node server.js
