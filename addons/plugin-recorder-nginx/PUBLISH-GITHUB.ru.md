Публикация на GitHub

Обезличивание — отдельный явный шаг, и он НЕ выполняется при установке.

1. Сделать обезличенную копию (каталог обязан быть вне пакета):

     bash install.sh --sanitize /root/answers.env --out /tmp/public-copy

   Скрипт:
     * копирует по белому списку (installer, src, vendor, locales, tools, docs,
       tests, install.sh, answers.example, index.js, README и т.д.);
     * не копирует файлы ответов, логи, профили, архивы, __pycache__,
       deployment-local;
     * заменяет идентификаторы стенда; не переписывает адреса Docker-сетей, upstream проекта и рабочие пути в коде;
     * пересобирает SHA256SUMS;
     * печатает список найденных «следов» конкретного сервера, если они остались.

2. Проверить, что в копии нет секретов:

     cd /tmp/public-copy
     grep -rniE 'passw|token|secret' --include='*.env' . || true
     grep -rn 'BEGIN .*PRIVATE KEY' . || true
     grep -rnE '([0-9]{1,3}\.){3}[0-9]{1,3}' . | grep -v 192.0.2 | grep -v 127.0.0.1 || true

3. Проверить, что копия работоспособна:

     python3 -m pytest -q tests/
     bash -n install.sh
     cp answers.example /tmp/a.env && bash install.sh --check /tmp/a.env   # ожидаемо
                                                                          # блокеры без docker

4. Опубликовать:

     git init
     git add -A
     git commit -m 'plugin-recorder-nginx 3.4.0'
     git branch -M main
     git remote add origin git@github.com:<owner>/<repo>.git
     git push -u origin main

5. Release:

     git tag -a v3.4.0 -m 'plugin-recorder-nginx 3.4.0'
     git push origin v3.4.0

   К тегу приложить исходный архив пакета (не обезличенную копию) и файл
   SHA256SUMS от архива. Архив ставится как есть, без git.

Что НЕ попадает в репозиторий никогда:

  * answers.env любого вида (.env, answers.full.*.env, answers.merged.*.env);
  * *.log, в том числе installer-YYYYMMDD-HHMMSS.log;
  * profile-spk/ — E2EE-ключи бота;
  * secrets/, *.password;
  * *.tar, *.tar.gz с образами и записями;
  * *.pem, *.key, *.crt;
  * deployment-local/ (локальные значения стенда).

Запускайте экспорт из проверенной распаковки (sha256sum -c SHA256SUMS). Не добавляйте свои файлы в SHA256SUMS. Публикуйте только проверенную копию, не стендовый архив.
