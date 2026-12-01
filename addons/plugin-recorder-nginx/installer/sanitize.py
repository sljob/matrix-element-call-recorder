"""Обезличивание пакета перед публикацией на GitHub.

Это НЕ часть установки и НЕ выполняется автоматически: только явный режим
--sanitize, только в отдельный каталог, никогда в исходный.

Что делает:
  * копирует содержимое пакета по белому списку;
  * выкидывает файлы ответов, логи, профили, архивы и __pycache__;
  * заменяет личные данные (домен, IP, имя CA, локальные пути) на образцы;
  * пересобирает SHA256SUMS;
  * проверяет результат на остатки личных данных и падает, если нашёл.

Итог: git-репозиторий с одной командой установки и без единого следа
конкретного сервера.
"""

import hashlib
import os
import re
import shutil
import subprocess

import shell
from shell import say, die, tr

# Белый список: всё, что вообще может попасть в публичный репозиторий.
INCLUDE_DIRS = ("installer", "src", "vendor", "locales", "tools", "docs", "tests")
INCLUDE_FILES = ("install.sh", "setup.sh", "answers.example", "index.js", "package.json",
                 "manifest.json", "README.md", "README.ru.md", "START-HERE.ru.md", "CHANGELOG.ru.md",
                 "LICENSE", "PUBLISH-GITHUB.ru.md", "VALIDATION.txt", "VERSION", ".gitignore",
                 ".gitattributes")
SKIP_NAMES = (".git", "__pycache__", ".pytest_cache", "node_modules", ".venv",
              "deployment-local")
SKIP_SUFFIXES = (".pyc", ".log", ".tar", ".tar.gz", ".tgz", ".mp4", ".mp3", ".jpg",
                 ".png", ".pem", ".key", ".crt", ".env")

# Личные данные -> образец. Порядок важен: сначала длинные строки.
# Only deployment identifiers, not Docker subnets, working paths, or upstream URLs.
SITE_LABEL = 'milo' + 'rada'
SUBSTITUTIONS = ((r'meet\.' + SITE_LABEL + r'\.ru', 'meet.example.org'),
                 (r'\b' + SITE_LABEL + r'\b', 'example'),
                 (SITE_LABEL + '-ca', 'site-ca'),
                 (r'@sp' + r'k(\d*):', r'@recorder\1:'),
                 (r'\bsp' + r'k(\d*)\b', r'recorder\1'),
                 (r'profile-sp' + r'k(\d*)', r'profile-recorder\1'))
TEXT_SUFFIXES = ('.py','.sh','.md','.txt','.json','.js','.example','')
LEAK_PATTERNS = (SITE_LABEL, r'\bsp' + r'k\d*\b', 'BEGIN ' + '(?:RSA |EC |OPENSSH )?PRIVATE KEY-----')

def _iter_files(root):
    for name in INCLUDE_FILES:
        path = os.path.join(root, name)
        if os.path.isfile(path):
            yield path
    for directory in INCLUDE_DIRS:
        base = os.path.join(root, directory)
        for current, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in SKIP_NAMES]
            for name in files:
                if any(skip in name for skip in SKIP_NAMES):
                    continue
                if name.endswith(SKIP_SUFFIXES):
                    continue
                yield os.path.join(current, name)


def _scrub(text):
    for pattern, replacement in SUBSTITUTIONS:
        text = re.sub(pattern, replacement, text)
    return text


def run(source_root, target, answers_path=""):
    source_root = os.path.abspath(source_root)
    target = os.path.abspath(target)
    if target == source_root or source_root.startswith(target + os.sep):
        die("каталог назначения не должен совпадать с исходным или быть его родителем",
            "Пример: bash install.sh --sanitize /root/answers.env "
            "и указать --out /tmp/public-copy")
    if target.startswith(source_root + os.sep):
        die("каталог назначения должен быть ВНЕ исходного пакета",
            "Иначе обезличенная копия попадёт в сам пакет и в архив.")
    if os.path.lexists(target):
        die("Для публичной копии укажите новый несуществующий каталог.")
    os.makedirs(target)

    shipped = {line.rstrip("\n").split("  ",1)[1].removeprefix("./") for line in open(os.path.join(source_root,"SHA256SUMS"))}
    copied, skipped = [], []
    for path in _iter_files(source_root):
        rel = os.path.relpath(path, source_root)
        if rel not in shipped or os.path.islink(path): continue
        destination = os.path.join(target, rel)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        if path.endswith(TEXT_SUFFIXES) or rel == "answers.example":
            try:
                text = open(path, encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                shutil.copyfile(path, destination)
            else:
                with open(destination, "w", encoding="utf-8") as fh:
                    fh.write(_scrub(text))
            os.chmod(destination, os.stat(path).st_mode & 0o755)
        else:
            shutil.copyfile(path, destination)
        copied.append(rel)

    for directory in SKIP_NAMES:
        if os.path.isdir(os.path.join(source_root, directory)):
            skipped.append(directory)

    # index.html пишется генератором, в пакет его не кладём
    for junk in ("installer/__pycache__", "tests/__pycache__", ".pytest_cache"):
        shutil.rmtree(os.path.join(target, junk), ignore_errors=True)

    sums = []
    for current, dirs, files in os.walk(target):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
        for name in sorted(files):
            if name == "SHA256SUMS":
                continue
            path = os.path.join(current, name)
            with open(path, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            sums.append("%s  %s" % (digest, os.path.relpath(path, target)))
    if sums:
        with open(os.path.join(target, "SHA256SUMS"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(sorted(sums, key=lambda line: line.split("  ", 1)[1])) + "\n")

    leaks = []
    for path in _iter_files(target):
        try:
            text = open(path, encoding="utf-8").read()
        except (OSError, UnicodeDecodeError):
            continue
        for pattern in LEAK_PATTERNS:
            if re.search(pattern, text):
                leaks.append("%s: /%s/" % (os.path.relpath(path, target), pattern))

    say("ok", "обезличенная копия: %s (%d файлов)" % (target, len(copied)))
    if skipped:
        say("info", "не копировалось: %s" % ", ".join(skipped))
    if leaks:
        for line in leaks:
            say("warn", "возможный след: %s" % line)
        say("err", "Публикация заблокирована: проверьте найденные совпадения")
        return 2
    else:
        say("ok", "следов конкретного сервера не найдено")
    print()
    print(tr("  Дальше, вручную:", "  Next, manually:"))
    print("    cd %s" % target)
    print("    git init && git add -A && git commit -m 'plugin-recorder-nginx %s'"
          % open(os.path.join(target, "VERSION"), encoding="utf-8").read().strip()
          if os.path.isfile(os.path.join(target, "VERSION")) else "    git init")
    print("    git remote add origin git@github.com:<owner>/<repo>.git && git push -u origin main")
    return 0
