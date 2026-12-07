# Matrix Element Call Recorder — nginx edition 3.4.1-rc8

Интеграция выполнена через стандартный API модулей **Element Web** без форка и пересборки клиента, а файл `homeserver.yaml` остаётся нетронутым.

Кнопка записи E2EE-звонков Matrix Element Call для установок, где перед Element Web
стоит **свой nginx** (host или контейнер), а не Traefik.

Рекордер входит в звонок обычным Matrix-клиентом со своими E2EE-ключами внутри
headless Chromium. Puppeteer и FFmpeg снимают результат. Шифрование не обходится:
бот — полноправный участник комнаты, поэтому его ключи и профиль браузера
(`profile-recorder1`, `profile-recorder2`, …) нельзя терять при обновлении.

> **3.4.1-rc8**: починены регрессы rc7 и возвращена рабочая кнопка записи.
> `/recordings/` больше не отдаёт 500: `_name_cache` объявлен, страница рендерится в
> `src/portal/recordings_page.py`, а `index()` при любом сбое отдаёт готовый `index.html`
> вместо 500; сама страница — шаблон монолита (группировка по комнатам, одна запись =
> один блок `mp4+mp3+jpg`, встроенный плеер с постером, подпись `дата · длительность ·
> разрешение · размер · звук`). Параллельные записи в разных комнатах резервируют воркеры
> атомарно (`_reserved`, `ACTIVE_STATES`, `RESERVE_TTL`) — патч лежит в самом
> `src/controller/app.py`, а не в `state/build/`, поэтому он реально попадает в рантайм.
> Проверка `/recordings/` в `--check` больше не требует слова `session` на странице.

<img width="1888" height="766" alt="Screenshot 2026-12-01 162415" src="https://github.com/user-attachments/assets/b9dd5f4a-03da-4358-a7e5-1e9f746d26fc" />

<img width="1833" height="888" alt="Screenshot 2026-12-01 163048" src="https://github.com/user-attachments/assets/cacffc38-bd8a-49c1-bb73-4299360cddae" />



## Что ставится

| Профиль | Что появляется на сервере | Что нужно заранее |
|---|---|---|
| `gateway` | контейнер `record-plugin-static` (nginx) + статика кнопки + модуль Element Web | docker, Element Web |
| `full` | всё выше + `rec-controller`, `rec-portal`, `rec-publisher`, `rec-worker-N` | то же + образы плагина и пароль бота |

`auto` выбирает `full`, только если образы контроллера и портала **реально есть**
локально. Иначе ставится `gateway` — это не ошибка, а честный результат: шлюз
работает, запись включается позже профилем `full`.

## Маршруты

```
https://<DOMAIN>/recording/            страница и скрипт кнопки
https://<DOMAIN>/recording/api/*       → rec-controller:8765
https://<DOMAIN>/recordings/           архив записей → rec-portal:8899
http://127.0.0.1:18085/healthz         здоровье шлюза (локально)
```

`/recording/api/health` отвечает **сам шлюз**, поэтому приёмка не зависит от
контроллера. В профиле `gateway` остальные `/recording/api/*` отдают 502 с
`{"error":"controller-not-installed"}` — машинно-читаемая причина вместо пустого 502.

### Доступные режимы и опции "install.sh"

| Flag | Description |
| :--- | :--- |
| `--check` | только проверка: план, блокеры. Ничего не меняет. |
| `--install` | только проверка: план, блокеры. Ничего не меняет. |
| `--verify` | приёмка: все точки цепочки кнопки записи. |
| `--doctor` | диагностика без изменений. |
| `--save-images` | собрать/найти образы и сохранить их в .tar для другого сервера. |
| `--import-secrets` | Находит существующие пароли ботов из устаревших настроек monolith или Traefik и сохраняет их как файлы `0600` в `RECORDER_BOT_PASSWORD_DIR`. |
| `--sanitize` | сделать обезличенную копию пакета для публикации на GitHub. |
| `--uninstall` | удалить контейнеры и модуль; записи и профиль бота остаются. |

Additional options: `--build-images`, `--image-source <auto|local|build|pull>`, `--install-profile <gateway|full|auto>`.


## Быстрый старт

```bash
tar -xzf plugin-recorder-nginx-3.4.0.tar.gz
cd plugin-recorder-nginx-3.4.0

cp answers.example /root/answers.env
chmod 600 /root/answers.env
$EDITOR /root/answers.env

bash install.sh --check   /root/answers.env
bash install.sh --install /root/answers.env
bash install.sh --verify  /root/answers.env
```

Минимум в файле ответов:

```ini
DOMAIN="meet.example.org"
DOCKER_ADDONS_NETWORK="auto"
INSTALL_PROFILE="auto"
RECORDER_BOT_PASSWORDS="пароль бота"     # только для full
```

## Политика секретов

* Пароль бота — единственный способ авторизации. **Ключи и токены не
  поддерживаются**: `RECORDER_BOT_ACCESS_TOKENS`, `SYNAPSE_ADMIN_TOKEN_FILE`,
  `RECORDER_TOKEN` при наличии в файле ответов дают явную ошибку с объяснением.
* Пароль живёт только в файле ответов (0600) и в `PLUGIN_DIR/secrets/bot-N.password`
  (0600), монтируется в воркер файлом. В `compose.yaml` и в `docker inspect` его нет.
* Установщик не печатает секреты и не передаёт их аргументами командной строки:
  только через файлы и переменные окружения процесса.
- **Личный `access_token` пользователя не передаётся и не хранится:** ни контроллер записи (`/recording/api/*`), ни портал архива (`/recordings/`) не запрашивают и не сохраняют токен клиента Matrix. Модуль Element Web обменивает одноразовый короткоживущий токен Matrix OpenID (`X-Recorder-Openid`), проверяемый через `/_matrix/federation/v1/openid/userinfo`, и выдаёт подписанную `HttpOnly` cookie сессии портала (`SameSite=Lax`). Это обеспечивает совместимость с ротацией токенов Matrix (MSC3861 / MAS).
- **Прозрачность для участников звонка:** шифрование E2EE на сервере не обходится. Бот входит в звонок как обычный видимый участник комнаты с понятным именем и аватаром; без присутствия бота в комнате запись физически невозможна, а права `PL 100` или `registration_shared_secret` не требуются.

## Образы

По умолчанию `IMAGE_SOURCE="auto"`: локальный образ → сборка из `src/` → остановка.
Ничего не скачивается молча.

| Значение | Поведение |
|---|---|
| `auto` | local, если образ есть; иначе сборка из `src/`; иначе понятная ошибка |
| `local` | только существующие образы, ничего не собирать и не тянуть |
| `build` | собрать из `src/` (Dockerfile входит в пакет) |
| `pull` | только явные ссылки вида `ref@sha256:…` |
| `archive` | `docker load` из каталога `IMAGE_ARCHIVE` |

Для сервера без доступа к реестру:

```bash
# на машине с образами
bash install.sh --save-images /root/answers.env     # .tar в PLUGIN_DIR/images
# на целевом сервере
IMAGE_ARCHIVE=/media/images  IMAGE_SOURCE=archive  bash install.sh --install /root/answers.env
```

## Файл ответов

Единственное место, где задаются параметры. Настройки конкретного сервера в
скриптах не зашиты.

Строгий, но терпимый разбор:

* `KEY=VALUE` и `#`-комментарии; кавычки необязательны;
* комментарий после значения — норма: `NGINX_MODE="standalone"   # пояснение`;
* `${ДРУГОЙ_КЛЮЧ}` подставляется, если ключ задан выше;
* старое имя ключа принимается с пометкой в логе (`CUSTOM_CA_PATH` → `TLS_CA_FILE`,
  `RECORDER_HOST_PORT` → `WORKER_PORT`, `ADDONS_NETWORK_NAME` → `DOCKER_ADDONS_NETWORK` и др.);
* строка не в формате `KEY=VALUE` (например, лог `docker pull`, попавший в файл
  через `>`) останавливает установку и называется вместе с номером строки.
  Угадывать содержимое файла ответов — это и есть способ получить неверную установку.

Все ключи описаны в `answers.example`.

## Внешний nginx

Шлюз слушает `127.0.0.1:STANDALONE_PORT`. В свой `server { }` домена добавьте:

```nginx
include /opt/recorder-plugin/nginx/conf.d/includes/recorder.front.inc;
```

Этот include **не снимает** префикс: путь укорачивает шлюз, и ровно один раз.
Двойной снос ломал публичный `/recordings/` (404 при живом портале).

## Обслуживание

```bash
bash install.sh --verify    <answers>   # где именно порвалась цепочка
bash install.sh --doctor    <answers>   # диагностика без изменений
bash install.sh --repair    <answers>   # перегенерировать конфиги и модуль
bash install.sh --uninstall <answers>   # убрать контейнеры; записи и профиль бота остаются
```

## Обезличивание перед публикацией

Не выполняется при установке. Только явный режим:

```bash
bash install.sh --sanitize /root/answers.env --out /tmp/public-copy
```

Каталог назначения обязан быть **вне** пакета. Скрипт копирует по белому списку,
вырезает файлы ответов, логи и профили, заменяет домен/IP/имя CA на образцы,
пересобирает `SHA256SUMS` и падает, если нашёл следы конкретного сервера.

## Авторство и использование ИИ

* **Автор и мейнтейнер:** [sljob](https://github.com/sljob) (системный администратор). Автор спроектировал архитектуру, требования безопасности, сценарий установки и приёмочные тесты, а также использует это дополнение в продакшене в своей организации.
* **Использование ИИ:** часть кода, тестов и документации написана с помощью LLM-моделей под руководством, проверкой и живым тестированием со стороны автора.
* **Отказ от ответственности:** это независимый проект сообщества; он не является официальным продуктом команд Element или Matrix.org Foundation.

## Лицензия

См. `LICENSE`.
