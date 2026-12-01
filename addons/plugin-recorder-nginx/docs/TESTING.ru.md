# Повторение проверки RC7 в отдельной среде разработки

Нужны pytest, requests, Flask, PyYAML; nginx, curl, openssl, Node; Compose CLI.
Для живой проверки аккаунтов установите matrix-synapse в отдельный venv
(при выпуске проверена версия 1.165.0). Эти зависимости не устанавливаются
на production автоматически.

```bash
export COMPOSE_TEST_BIN=/absolute/path/to/docker-compose
export SYNAPSE_TEST_PYTHON=/absolute/path/to/synapse-venv/bin/python
python3 -m pytest -q -ra --color=no
node --test tests/ui.test.mjs
```

nginx должен быть доступен в PATH. Отсутствующие зависимости дают пропуски;
публикуемый отчёт RC7 получен без пропусков. Тесты создают временные SQLite,
конфиги и сертификаты; они не обращаются к реальному серверу Matrix.
Для production-приёмки нужны отдельные действия оператора: звонок двух
участников, старт/стоп, проверка обеих аудиодорожек/видео, повторная запись,
доступ по ролям и запуск после перезагрузки. Это не выполнено в данном отчёте.
