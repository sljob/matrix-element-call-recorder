#!/bin/bash
set -euo pipefail
# RECORDER_STARTUP_FIX_V05
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 /tmp/pulse/native

mkdir -p /tmp/pulse /out /public /work/profile-spk
# Clear only this worker's stale marker after its previous process has exited.
find /out -maxdepth 1 -type f -name "rec-*${WORKER_INDEX}.mp4.active" -delete
# Chromium recreates process locks; the persistent crypto database is retained.
rm -f /work/profile-spk/SingletonLock /work/profile-spk/SingletonSocket /work/profile-spk/SingletonCookie
export DISPLAY=:99
export PULSE_SERVER=unix:/tmp/pulse/native
# AUDIO_ROUTE_V1: pin Chromium to recsink so the remote participants' audio
# always lands in recsink.monitor, which the ffmpeg pulse input records.
export PULSE_SINK=recsink
export PULSE_SOURCE=recsink.monitor
Xvfb :99 -screen 0 1280x720x24 -nolisten tcp &
for i in $(seq 1 30); do
  xdpyinfo -display :99 >/dev/null 2>&1 && break
  sleep 1
done
xdpyinfo -display :99 >/dev/null
pulseaudio --exit-idle-time=-1 --disallow-exit -n   --load="module-native-protocol-unix socket=/tmp/pulse/native"   --load="module-null-sink sink_name=recsink"   --load=module-always-sink --daemonize=yes --log-target=stderr
pactl info >/dev/null
pactl list sinks short | grep -w recsink
# Make recsink the default sink: Chromium routes call audio into it even
# before the first WebRTC frame plays, and after any PulseAudio restart.
pactl set-default-sink recsink
exec node /app/server.js
