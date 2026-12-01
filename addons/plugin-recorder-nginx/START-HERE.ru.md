# С чего начать: 3.4.1-rc8 (nginx-издание)

> Обновление с любой предыдущей версии (rc7 и старше): `--uninstall` → `--check` → `--install`.
> Данные (записи, профили ботов, пароли) при `--uninstall` сохраняются.
> Что исправлено в rc8 — в CHANGELOG.ru.md, первая таблица.

## 1. Распаковать

```bash
tar xzf plugin-recorder-nginx-3.4.1-rc8.tar.gz
cd plugin-recorder-nginx-3.4.1-rc8
```

## 2. Файл ответов

В архиве уже есть готовый файл ответов стенда — `answers.meet.env` (заполнен под meet, 3 бота,
`STRICT_ACCOUNTS=true`, пароли только файлами). Проверьте только `TLS_CA_FILE` (если на стенде
использовался свой CA — впишите путь к `.crt`), остальное менять не нужно:

```bash
nano answers.meet.env        # при необходимости
chmod 600 answers.meet.env
```

`answers.example` — нейтральный образец для других серверов. Ключи, которые были в старом
файле ответов rc3 и больше не нужны: `CA_CERT_FILE` (→ `TLS_CA_FILE`), `TLS_CERT_FILE`,
`TLS_KEY_FILE` (установщик берёт сертификат из вашего nginx и в плагин его не копирует).

Обязательное в `answers.meet.env`:

| Ключ | Значение |
|---|---|
| `DOMAIN` | `meet.example.org` |
| `PLUGIN_DIR` | `/matrix/recorder-plugin` |
| `ELEMENT_MODULES_HOST_DIR` | `/opt/внешний nginx-платформа (Element Web за фронтом, compose.json)/element-modules` (каталог на хосте, монтируется в контейнер Element Web как `/modules:ro`; установщик сам добавляет правило в compose.json Element) |
| `ELEMENT_MODULE_PERSIST` | `true` |
| `RECORDER_BOT_COUNT` | `3` |
| `RECORDER_BOT_USERS` | `spk,spk2,spk3` |
| `RECORDER_BOT_PASSWORD_DIR` | `/root/recorder-secrets` |
| `RECORDER_BOT_PASSWORD_FILES` | **оставить пустым** — каталог выше найдётся сам |
| `RECORDER_BOT_PASSWORDS` / `_JSON` | **оставить пустым** |
| `RECORDER_BOT_PROFILE_DIR` | `/matrix/recorder-plugin/profile-spk` (worker 1 — рабочий профиль с E2EE-ключами бота, воркеры 2–3 создадут `profile-spk-2`, `profile-spk-3`) |

Пароли **не пишем в файл ответов**. Они лежат в отдельных файлах 0600 (см. шаг 3).

## 3. Файлы паролей — куда положить

```bash
install -m 700 -d /root/recorder-secrets
for i in 1 2 3; do
  install -m 600 /dev/null /root/recorder-secrets/bot-$i.password
  nano /root/recorder-secrets/bot-$i.password      # одна строка UTF-8, без переносов
done
ls -l /root/recorder-secrets/     # bot-1.password  bot-2.password  bot-3.password  (root, 600)
```

Порядок файлов = порядок `RECORDER_BOT_USERS`: `bot-1` → `@spk`, `bot-2` → `@spk2`, `bot-3` → `@spk3`.

Если пароли существующих ботов были в монолитном установщике / Traefik-плагине — пусть установщик найдёт их сам:

```bash
bash install.sh --import-secrets answers.meet.env
```

Он проверит: старые `answers*.env` в `/root` и `/matrix`, `worker-accounts.json` в `/matrix`, `/opt`, `/root`, `/srv`,
env контейнера `recorder-p44` — и запишет найденное в `/root/recorder-secrets/bot-N.password` (0600).
Ничего не нашёл — выдаст команду для шага 3 и не тронет существующие файлы.

## 4. Проверка и установка

```bash
bash install.sh --uninstall answers.meet.env    # только если стояла предыдущая версия (данные сохраняются)
bash install.sh --check    answers.meet.env     # блокеров быть не должно
bash install.sh --install  answers.meet.env 2>&1 | tee /root/install-rc8.log
```

Что должно быть в `--check`:

```
  воркеры :            3 (порты 8788..8790)
  пароли  :            3 из 3 · files
  блокеров 0 · предупреждений 0
```

При `STRICT_ACCOUNTS=true` (по умолчанию в example стоит `false`, на стенде включите `true`) установщик
выполнит вход каждого бота с временным устройством `RECORDER_PROBE_n`, отзовёт токен и только потом продолжит.
Неверный пароль — установка останавливается с именем файла, в котором его исправить.

## 5. Проверить параллельную запись

1. Два пользователя открывают **две разные** комнаты Element Call.
2. В каждой жмут «Записать». Кнопка больше не приглашает всех ботов: контроллер выбирает свободный воркер,
   и при 403 отвечает `invite: <один mxid>` — кнопка приглашает ровно его и повторяет запрос.
3. Оба воркера пишут одновременно: свои контейнеры, порты, X-дисплеи, Pulse, каталоги `room-<sha256>/`.
4. `docker ps | grep rec-worker` — 3 контейнера; `docker logs rec-worker-2 -f` — вторая комната.

## 6. Если что-то не так

| Симптом | Причина | Действие |
|---|---|---|
| `Файл пароля #N отсутствует` | нет `/root/recorder-secrets/bot-N.password` | шаг 3 |
| `Задано несколько источников паролей: FILES, PASSWORDS` | заполнены несколько ключей | оставить один, остальные `""` |
| `@spk: Synapse отклонил вход` | пароль в `bot-1.password` не тот | `--import-secrets` или вручную |
| `HTTP 429` | Synapse rate-limit после серии неверных входов | подождать 1–2 мин, исправить пароль |
| `not a room member` | бота не пригласили | кнопка делает это сама; проверьте, что у вас есть право invite |
| `no idle recorder` | все воркеры заняты | дождитесь окончания записи или увеличьте `RECORDER_BOT_COUNT` |
