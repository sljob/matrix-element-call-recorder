cat > /root/81_install_rc8.sh <<'SCRIPT_EOF'
#!/bin/bash
# 81_install_rc8.sh - установка 3.4.1-rc8 штатным установщиком (без docker cp и ручных патчей).
# Нужен ОДИН файл: /root/plugin-recorder-nginx-3.4.1-rc8.tar.gz (контрольная сумма зашита ниже).
# Ничего не удаляет: записи, профили ботов, пароли, прежний кит остаются на месте.
set -uo pipefail

VER=3.4.1-rc8
NAME=plugin-recorder-nginx-$VER
ARCHIVE=${ARCHIVE:-/root/$NAME.tar.gz}
SHA=249d0089b5217dd20631bd319789cbc5e1a35d420b9c83553b9fd6822290ad5e
URL=https://github.com/sljob/matrix-element-call-recorder/releases/download/v$VER/$NAME.tar.gz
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

h "0. архив"
if [ ! -f "$ARCHIVE" ]; then
  echo "  нет $ARCHIVE - пробую скачать из релиза GitHub"
  curl -fsSL -m 120 -o "$ARCHIVE" "$URL" || { rm -f "$ARCHIVE"; bad "положите $NAME.tar.gz в /root и запустите снова"; exit 1; }
fi
GOT=$(sha256sum "$ARCHIVE" | awk '{print $1}')
if [ "$GOT" = "$SHA" ]; then ok "SHA256 совпал"; else bad "SHA256 не совпал: $GOT (ожидался $SHA)"; exit 1; fi

h "1. распаковка"
mkdir -p "$KITROOT"
[ -d "$KIT" ] && mv "$KIT" "$KIT.old-$TS" && echo "  прежний кит: $KIT.old-$TS"
tar xzf "$ARCHIVE" -C "$KITROOT" || { bad "tar не распаковал архив"; exit 1; }
[ "$(cat "$KIT/VERSION")" = "$VER" ] && ok "версия кита $VER" || { bad "VERSION в ките: $(cat "$KIT/VERSION" 2>/dev/null)"; exit 1; }
( cd "$KIT" && sha256sum -c SHA256SUMS >/dev/null 2>&1 ) && ok "все файлы кита целы" || { bad "SHA256SUMS внутри кита не сошёлся"; exit 1; }
grep -q 'def release_worker' "$KIT/src/controller/app.py" && grep -q '^_name_cache = ' "$KIT/src/portal/index.py" \
  && ok "в ките есть резервация воркеров и _name_cache" || { bad "в ките нет исправлений rc8"; exit 1; }

h "2. файл ответов"
if [ -f "$ANS" ]; then
  cp -a "$ANS" "$ANS.bak-$TS"; ok "использую ваш $ANS (копия: $ANS.bak-$TS)"
else
  cp "$KIT/answers.meet.env" "$ANS"; chmod 600 "$ANS"; ok "взят answers.meet.env из архива -> $ANS"
fi

h "3. --check (ничего не меняет)"
bash "$KIT/install.sh" --check "$ANS" 2>&1 | tee "/root/rc8-check-$TS.log"
rc=${PIPESTATUS[0]}
grep -n 'вне схемы' "/root/rc8-check-$TS.log" && bad "файл ответов: есть ключи вне схемы" || ok "ключей вне схемы нет"
if [ "$rc" -ne 0 ]; then
  bad "--check вернул $rc: есть блокеры, установку НЕ запускаю. Пришлите /root/rc8-check-$TS.log"
  exit 1
fi
ok "--check: блокеров нет"

h "4. --install"
bash "$KIT/install.sh" --install "$ANS" 2>&1 | tee "/root/rc8-install-$TS.log"
rc=${PIPESTATUS[0]}
[ "$rc" -eq 0 ] && ok "install.sh вернул 0" || bad "install.sh вернул $rc (лог: /root/rc8-install-$TS.log)"

h "5. что реально запущено"
docker ps --format '{{.Names}}\t{{.Status}}' | grep -E '^rec-' || bad "контейнеров rec-* нет"
REL=$PLUGIN_DIR/state/releases/$VER
for f in controller/app.py portal/index.py portal/recordings_page.py; do
  if cmp -s "$KIT/src/$f" "$REL/$f"; then ok "$REL/$f = файл из кита"; else bad "$REL/$f отличается от кита или отсутствует"; fi
done
for c in rec-controller rec-portal; do
  m=$(docker inspect -f '{{range .Mounts}}{{.Source}} {{end}}' "$c" 2>/dev/null | tr ' ' '\n' | grep '/state/releases/' | head -1)
  case "$m" in
    *"/releases/$VER"*) ok "$c смонтирован из $m" ;;
    *) bad "$c смонтирован НЕ из releases/$VER: ${m:-нет монтирования}" ;;
  esac
done

h "6. приёмка"
sleep 5
printf '  controller /api/version: '; curl -s -m 6 http://127.0.0.1:8765/api/version; echo
printf '  controller /api/health : '; curl -s -m 6 http://127.0.0.1:8765/api/health | head -c 600; echo
c=$(curl -s -m 6 -o /dev/null -w '%{http_code}' http://127.0.0.1:8899/healthz)
[ "$c" = 200 ] && ok "portal /healthz = 200" || bad "portal /healthz = $c"
for u in http://127.0.0.1:8899/ http://127.0.0.1:18085/recordings/ https://meet.example.org/recordings/; do
  c=$(curl -sk -m 15 -o /tmp/rc8-page.html -w '%{http_code}' "$u")
  case "$c" in
    5*|000) bad "$u -> $c"; docker logs --tail 30 rec-portal 2>&1 | sed 's/^/    portal| /' ;;
    *)      ok "$u -> $c (не 5xx)" ;;
  esac
done
docker logs --since 2m rec-portal 2>&1 | grep -E 'NameError|Traceback' && bad "в логе портала есть исключения" || ok "в логе портала нет NameError/Traceback"
echo "  воркеры:"
for p in 8788 8789 8790; do printf '    %s ' "$p"; curl -s -m 4 "http://$GW:$p/health" | head -c 200; echo; done

h "ИТОГ"
if [ "$FAIL" -eq 0 ]; then
  echo "  Автоматическая часть пройдена. Осталось проверить руками:"
  echo "   1) две разные комнаты, в обеих идёт звонок -> нажать запись в обеих с разницей 1-2 секунды;"
  echo "   2) docker logs --since 5m rec-controller 2>&1 | grep -E 'pick_worker|recording started'"
  echo "      должно быть две строки с РАЗНЫМИ воркерами ($GW:8788 и $GW:8789);"
  echo "   3) остановить обе, открыть https://meet.example.org/recordings/ в браузере."
else
  echo "  Ошибок: $FAIL. Пришлите /root/81_install_rc8.log целиком."
fi
SCRIPT_EOF
chmod +x /root/81_install_rc8.sh
bash /root/81_install_rc8.sh 2>&1 | tee /root/81_install_rc8.log
