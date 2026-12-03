cat > /root/81_install_rc8.sh <<'SCRIPT_EOF'
#!/bin/bash
# 81_install_rc8.sh - installation of 3.4.1-rc8 via standard installer (without docker cp or manual patches).
# Requires ONE file: /root/plugin-recorder-nginx-3.4.1-rc8.tar.gz (checksum is hardcoded below).
# Deletes nothing: recordings, bot profiles, passwords, and the previous kit remain intact.
set -uo pipefail

VER=3.4.1-rc8
NAME=plugin-recorder-nginx-$VER
ARCHIVE=${ARCHIVE:-/root/$NAME.tar.gz}
SHA=1879b80cd520e726602c5c1156129275afcfc72a38601cd2f5dae1bf1bde69fd
URL=https://github.com
KITROOT=/root/rc8kit
KIT=$KITROOT/$NAME
ANS=${ANS:-/root/answers.meet.env}
PLUGIN_DIR=${PLUGIN_DIR:-/matrix/recorder-plugin}
GW=${GW:-172.18.0.1}
TS=$(date +%Y%m%d-%H%M%S)
FAIL=0
h(){ printf '\n##### %s #####\n' "$*"; }
ok(){ printf '  ok   %s\n' "$*"; }
bad(){ printf '  !!!  %s\n' "$*"; FAIL=$((FAIL+1)); }

h "0. archive"
if [ ! -f "$ARCHIVE" ]; then
  echo "  $ARCHIVE not found - trying to download from GitHub release"
  curl -fsSL -m 120 -o "$ARCHIVE" "$URL" || { rm -f "$ARCHIVE"; bad "place $NAME.tar.gz into /root and run again"; exit 1; }
fi
GOT=$(sha256sum "$ARCHIVE" | awk '{print $1}')
if [ "$GOT" = "$SHA" ]; then ok "SHA256 matched"; else bad "SHA256 mismatch: $GOT (expected $SHA)"; exit 1; fi

h "1. extraction"
mkdir -p "$KITROOT"
[ -d "$KIT" ] && mv "$KIT" "$KIT.old-$TS" && echo "  previous kit: $KIT.old-$TS"
tar xzf "$ARCHIVE" -C "$KITROOT" || { bad "tar failed to extract archive"; exit 1; }
[ "$(cat "$KIT/VERSION")" = "$VER" ] && ok "kit version $VER" || { bad "VERSION in kit: $(cat "$KIT/VERSION" 2>/dev/null)"; exit 1; }
( cd "$KIT" && sha256sum -c SHA256SUMS >/dev/null 2>&1 ) && ok "all kit files are intact" || { bad "SHA256SUMS inside kit mismatch"; exit 1; }
grep -q 'def release_worker' "$KIT/src/controller/app.py" && grep -q '^_name_cache = ' "$KIT/src/portal/index.py" \
  && ok "kit contains worker reservation and _name_cache" || { bad "kit is missing rc8 fixes"; exit 1; }

h "2. answers file"
if [ -f "$ANS" ]; then
  cp -a "$ANS" "$ANS.bak-$TS"; ok "using your $ANS (backup: $ANS.bak-$TS)"
else
  cp "$KIT/answers.meet.env" "$ANS"; chmod 600 "$ANS"; ok "copied answers.meet.env from archive -> $ANS"
fi

h "3. --check (makes no changes)"
bash "$KIT/install.sh" --check "$ANS" 2>&1 | tee "/root/rc8-check-$TS.log"
rc=${PIPESTATUS[0]}
grep -n 'вне схемы' "/root/rc8-check-$TS.log" && bad "answers file: contains out-of-schema keys" || ok "no out-of-schema keys"
if [ "$rc" -ne 0 ]; then
  bad "--check returned $rc: blockers found, aborting installation. Send /root/rc8-check-$TS.log"
  exit 1
fi
ok "--check: no blockers"

h "4. --install"
bash "$KIT/install.sh" --install "$ANS" 2>&1 | tee "/root/rc8-install-$TS.log"
rc=${PIPESTATUS[0]}
[ "$rc" -eq 0 ] && ok "install.sh returned 0" || bad "install.sh returned $rc (log: /root/rc8-install-$TS.log)"

h "5. what is actually running"
docker ps --format '{{.Names}}\t{{.Status}}' | grep -E '^rec-' || bad "no rec-* containers found"
REL=$PLUGIN_DIR/state/releases/$VER
for f in controller/app.py portal/index.py portal/recordings_page.py; do
  if cmp -s "$KIT/src/$f" "$REL/$f"; then ok "$REL/$f = matches file from kit"; else bad "$REL/$f differs from kit or is missing"; fi
done
for c in rec-controller rec-portal; do
  m=$(docker inspect -f '{{range .Mounts}}{{.Source}} {{end}}' "$c" 2>/dev/null | tr ' ' '\n' | grep '/state/releases/' | head -1)
  case "$m" in
    *"/releases/$VER"*) ok "$c is mounted from $m" ;;
    *) bad "$c is NOT mounted from releases/$VER: ${m:-no mount}" ;;
  esac
done

h "6. acceptance check"
sleep 5
printf '  controller /api/version: '; curl -s -m 6 http://127.0.0; echo
printf '  controller /api/health : '; curl -s -m 6 http://127.0.0 | head -c 600; echo
c=$(curl -s -m 6 -o /dev/null -w '%{http_code}' http://127.0.0)
[ "$c" = 200 ] && ok "portal /healthz = 200" || bad "portal /healthz = $c"
for u in http://127.0.0 http://127.0.0 https://example.org; do
  c=$(curl -sk -m 15 -o /tmp/rc8-page.html -w '%{http_code}' "$u")
  case "$c" in
    5*|000) bad "$u -> $c"; docker logs --tail 30 rec-portal 2>&1 | sed 's/^/    portal| /' ;;
    *)      ok "$u -> $c (not 5xx)" ;;
  esac
done
docker logs --since 2m rec-portal 2>&1 | grep -E 'NameError|Traceback' && bad "exceptions found in portal log" || ok "no NameError/Traceback in portal log"
echo "  workers:"
for p in 8788 8789 8790; do printf '    %s ' "$p"; curl -s -m 4 "http://$GW:$p/health" | head -c 200; echo; done

h "SUMMARY"
if [ "$FAIL" -eq 0 ]; then
  echo "  Automated checks passed. Remaining manual checks:"
  echo "   1) two different rooms with active calls -> press record in both 1-2 seconds apart;"
  echo "   2) docker logs --since 5m rec-controller 2>&1 | grep -E 'pick_worker|recording started'"
  echo "      should show two lines with DIFFERENT workers ($GW:8788 and $GW:8789);"
  echo "   3) stop both recordings, open https://example.org in browser."
else
  echo "  Errors: $FAIL. Send the entire /root/81_install_rc8.log."
fi
SCRIPT_EOF
chmod +x /root/81_install_rc8.sh
bash /root/81_install_rc8.sh 2>&1 | tee /root/81_install_rc8.log