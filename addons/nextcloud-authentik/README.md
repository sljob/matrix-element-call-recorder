# Проект Matrix + Nextcloud + Authentik

## Идея проекта

Сервер `example.com` должен предоставлять корпоративный Matrix-мессенджер для сотрудников и клиентов, включая мобильный доступ, голосовые и видеозвонки, а также вебинары с возможностью участия анонимных гостей.

Запись вебинаров выполняет Matrix recorder из проекта `matrix-element-call-recorder`. Nextcloud используется отдельно как защищённое хранилище для файлов клиентов и опубликованных записей. Authentik является единым провайдером учётных записей и входа для Matrix и Nextcloud.

## Целевая архитектура

```text
                         Интернет
                             |
                         Traefik
          +------------------+------------------+
          |                  |                  |
   matrix.example.com  cloud.example.com  auth.example.com
          |                  |                  |
       Matrix             Nextcloud          Authentik
   Synapse/Element       файлы/записи       единый вход
          |
       LiveKit
          |
   Matrix recorder
   Chromium/FFmpeg
          |
   element-publisher
          |
   Nextcloud WebDAV/API
```

### Matrix

Matrix используется для:

- корпоративного чата;
- общения сотрудников с клиентами;
- голосовых и видеозвонков;
- проведения вебинаров;
- приглашения анонимных участников в вебинар без создания аккаунта.

Matrix, Synapse, Element, LiveKit и recorder уже работают в Docker-стеке с сетью `element_default`.

### Запись вебинаров

Запись выполняет recorder из `addons/plugin-recorder`:

1. Менеджер запускает запись в Matrix/Element Call.
2. Recorder-бот присоединяется к конференции как обычный участник.
3. Chromium и FFmpeg захватывают аудио и видео.
4. `element-publisher` получает готовый файл.
5. Publisher передаёт запись в Nextcloud через WebDAV или API.
6. Запись помещается в отдельную папку `Webinars`.
7. Пользователю выдаётся ссылка после авторизации.
8. Задание очистки удаляет записи старше трёх месяцев.

Анонимные участники не получают доступа к Nextcloud и не получают ссылки на записи.

### Nextcloud

Nextcloud используется для:

- персональных папок клиентов;
- обмена файлами между сотрудником и клиентом;
- хранения записей вебинаров;
- выдачи ссылок авторизованным пользователям;
- настройки квот клиентских файлов;
- антивирусной проверки загружаемых файлов.
- онлайн-редактирования документов через ONLYOFFICE.

Записи вебинаров не должны учитываться в квоте клиентских файлов. Для загрузки записей планируется отдельная учётная запись `recordings-publisher` и папка `Webinars`.

### Authentik

Authentik используется как единый провайдер авторизации:

```text
Authentik
   +-- Matrix/Synapse
   +-- Nextcloud
```

Пользователи Matrix и Nextcloud должны быть общими. Смена пароля, политика сложности пароля, 2FA, блокировка и восстановление доступа выполняются в Authentik.

Клиентам не требуется самостоятельное управление паролем, однако для сотрудников такая возможность должна быть включена.

Authentik и Nextcloud используют уже установленный PostgreSQL Matrix, но отдельные базы и пользователи:

```text
PostgreSQL container: element-postgres-1
Docker network:      element_default
Matrix database:     synapse
Authentik database:  authentik
Authentik DB user:   authentik
Nextcloud database:  nextcloud
Nextcloud DB user:    nextcloud
```

### Первый администратор Matrix

У первого администратора существуют две связанные записи:

- Authentik хранит логин, пароль, 2FA и политики входа;
- Synapse хранит Matrix ID, профиль, комнаты и права администратора Matrix.

Для bootstrap используется `bootstrap-matrix-admin.sh`. Он создаёт администратора Synapse до включения OIDC. После установки Authentik пользователь с тем же localpart связывается через OIDC:

```text
Authentik username: admin
Matrix ID:          @admin:matrix.example.com
```

Сначала необходимо проверить вход через Authentik, и только после этого отключать локальную парольную аутентификацию Matrix. Пароль bootstrap-пользователя передаётся через `MATRIX_ADMIN_PASSWORD` и не записывается в README.

## Домены и TLS

Актуальный список имён для SAN-сертификата:

```text
matrix.example.com
cloud.example.com
auth.example.com
office.example.com
```

Сертификат для `office.example.com` необходим, поскольку ONLYOFFICE будет работать через HTTPS.

Рекомендуемые адреса:

```text
matrix.example.com — Matrix и Element
cloud.example.com  — Nextcloud
auth.example.com   — Authentik
```

Все имена могут указывать на один сервер `203.0.113.10` или на его будущий внешний IP.

Для боевой установки можно использовать один SAN-сертификат Let’s Encrypt или wildcard-сертификат `*.example.com`. Wildcard выпускается через DNS-01 challenge.

## Сетевой доступ

Публичными должны оставаться:

- HTTPS Matrix и Nextcloud;
- Matrix federation, если она будет включена;
- LiveKit и TURN/WebRTC-порты;
- вебинарный доступ для анонимных участников.

Ограничивать по списку административных IP нужно:

- SSH;
- административные панели;
- служебные endpoints;
- интерфейс Authentik.

IP `203.0.113.0/24` предназначен для административного доступа, а не для ограничения клиентского трафика.

## Файлы этой папки

### `install-nextcloud.sh`

Установочный скрипт Nextcloud.

Создаёт отдельный Docker Compose-проект Nextcloud, использующий существующий PostgreSQL Matrix. Скрипт создаёт отдельные базу `nextcloud` и пользователя `nextcloud`, подключает приложение к сети `element_default`, хранит данные в `/srv/nextcloud/data` и публикует приложение локально на `127.0.0.1:8081`.

Маршруты `cloud.example.com` (и `office.example.com`, если ONLYOFFICE включён) скрипт регистрирует автоматически в `/opt/element-stack/config/dynamic.yml` основного Traefik: entryPoint `secure`, TLS, loadBalancer на соответствующий контейнер. Отдельный фрагмент конфигурации Traefik не требуется.

Для запуска требуются `NC_PG_PASSWORD` — пароль роли `nextcloud` — и `NC_ADMIN_PASSWORD` — пароль администратора Nextcloud. Пароль суперпользователя `synapse` для административных SQL-команд скрипт берёт из `/opt/element-stack/config/secrets/postgres.password` (fallback — `POSTGRES_PASSWORD` в env контейнера `element-postgres-1`); в argv пароль не попадает.

ONLYOFFICE запускается опционально отдельным контейнером. Для включения:

```bash
export ONLYOFFICE_ENABLED=true
export ONLYOFFICE_DOMAIN=office.example.com
```

Document Server будет доступен локально на `127.0.0.1:18081`. Публичный HTTPS-маршрут `office.example.com` скрипт регистрирует в Traefik автоматически. Между Nextcloud и Document Server должен использоваться одинаковый JWT secret; он генерируется установщиком и хранится в `/opt/nextcloud/.env`.

ONLYOFFICE не должен публиковаться напрямую без HTTPS и JWT.

### `install-authentik.sh`

Установочный скрипт Authentik.

Скрипт:

- подключает Authentik к сети `element_default`;
- использует существующий `element-postgres-1`;
- создаёт отдельную базу `authentik`;
- создаёт отдельного пользователя PostgreSQL `authentik`;
- запускает Authentik и Redis;
- генерирует секретный ключ Authentik;
- публикует Authentik только на localhost;
- создаёт каталоги `media`, `custom-templates` и `certs` с владельцем `1000:1000` (иначе контейнер падает при миграции с `PermissionError: '/media/public'`);
- регистрирует маршрут `auth.example.com` в `/opt/element-stack/config/dynamic.yml` основного Traefik (entryPoint `secure`, TLS).

Для запуска требуется передать пароль роли `authentik` через `AUTHENTIK_PG_PASSWORD`. Пароль суперпользователя `synapse` для административных SQL-команд скрипт берёт из `/opt/element-stack/config/secrets/postgres.password` (fallback — `POSTGRES_PASSWORD` в env контейнера); в argv пароль не попадает.

После запуска необходимо настроить в Authentik OIDC-провайдеры для Matrix и Nextcloud.

### `configure-iptables.sh`

Скрипт базовой настройки iptables.

Он ограничивает SSH и выделенные административные порты списком `ALLOW_IPS`, по умолчанию:

```text
203.0.113.0/24
```

Публичные HTTPS, MatrixRTC, LiveKit и TURN-порты скрипт не закрывает, поскольку ими должны пользоваться клиенты и анонимные участники вебинаров.

Административные URL на общем HTTPS-порту должны дополнительно ограничиваться через Traefik/nginx middleware.

### `bootstrap-matrix-admin.sh`

Создаёт первого администратора Synapse до настройки OIDC. Скрипт не выводит пароль, не создаёт пользователей Nextcloud и Authentik и не отключает локальную аутентификацию автоматически.

## Хранение и удаление записей

Записи хранятся отдельно от клиентских файлов в Nextcloud, в каталоге `Webinars` владельца `recordings-publisher`.

Планируемая политика:

- срок хранения: не более трёх месяцев;
- автоматическое удаление только записей вебинаров старше 90 дней;
- доступ только после авторизации клиента;
- временные ссылки с ограниченным сроком действия;
- записи не входят в квоту клиентских файлов.

## Резервное копирование

Сервер является виртуальной машиной и включается в существующее ежедневное резервное копирование.

В backup должны входить:

- база Matrix;
- база Authentik;
- база Nextcloud;
- данные Nextcloud;
- записи вебинаров;
- конфигурации Docker Compose;
- секреты и TLS-сертификаты.

Нужно проверить, что retention backup позволяет восстановиться не только за последний день.

## Открытые задачи

1. Настроить DNS для `matrix.example.com`, `cloud.example.com` и `auth.example.com`.
2. Настроить Traefik-маршруты и TLS.
3. Подключить Matrix к Authentik через OIDC.
4. Подключить Nextcloud к Authentik через OIDC.
5. Настроить пользователя `recordings-publisher`.
6. Реализовать загрузку готовых записей из `element-publisher` в Nextcloud.
7. Настроить временные ссылки и проверку авторизации.
8. Подключить антивирус и проверить интеграцию Dr.Web/ClamAV.
9. Установить `cleanup-webinar-recordings.sh` в ежедневный cron/systemd timer.
10. Провести тестирование звонков, вебинаров, мобильных клиентов, загрузок, квот и восстановления backup.

## Актуальное решение по доменам и сертификату

Используются только четыре домена:

```text
matrix.example.com
cloud.example.com
auth.example.com
office.example.com
```

Получается один точный SAN-сертификат Let’s Encrypt только для этих имён. `example.com` и wildcard `*.example.com` в сертификат не включаются. Traefik получает и автоматически продлевает сертификат через ACME HTTP-01; все четыре DNS-записи указывают на один постоянный внешний IP.

## Последовательность выполнения проекта

1. Подготовить чистую Ubuntu VM с постоянным внешним IP.
2. Создать DNS-записи `A` для четырёх поддоменов и проверить доступность TCP 80/443.
3. Установить Matrix на `matrix.example.com` из `/root/install.sh` и `/root/answers.conf`.
4. Настроить Traefik ACME HTTP-01 и проверить выпуск SAN-сертификата.
5. Проверить Matrix, Element, federation, LiveKit, мобильные звонки и recorder.
6. Установить Authentik, используя существующий PostgreSQL Matrix и отдельную базу `authentik`.
7. Опубликовать Authentik на `auth.example.com` и настроить OIDC для Matrix.
8. Установить Nextcloud на `cloud.example.com`, используя отдельную базу `nextcloud` в существующем PostgreSQL.
9. Подключить Nextcloud к Authentik, создать клиентские папки, квоты и пользователя `recordings-publisher`.
10. Запустить ONLYOFFICE, опубликовать его на `office.example.com` и подключить приложение Nextcloud с JWT.
11. Настроить передачу завершённых записей recorder в `recordings-publisher/Webinars` через WebDAV/API.
12. Настроить ссылки только для авторизованных клиентов и проверить отзыв доступа.
13. Подключить Dr.Web/ClamAV и проверить антивирусную проверку файлов.
14. Установить ежедневный запуск `cleanup-webinar-recordings.sh`; удалять только записи Webinars старше 90 дней.
15. Настроить backup баз, данных и конфигураций, затем проверить восстановление.
16. Настроить firewall: публичные сервисы оставить доступными, SSH и административные панели ограничить внешними IP.
17. Провести итоговые тесты с мобильной сетью, анонимным вебинаром, записью, скачиванием, квотами и ONLYOFFICE.
