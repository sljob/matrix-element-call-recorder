#!/usr/bin/env bash
# ==========================================================================
#  Matrix Element Call Recorder - nginx edition 3.4.1-rc8
#
#  Тонкий запускатор. Все решения - в installer/*.py; здесь только разбор
#  аргументов и превращение любого сбоя в понятный отчёт.
#
#  Режимы:
#    --check        только проверка: план, блокеры. Ничего не меняет.
#    --install      установка или обновление.
#    --verify       приёмка: все точки цепочки кнопки записи.
#    --doctor       диагностика без изменений.
#    --uninstall    удалить контейнеры и модуль; записи и профиль бота остаются.
#    --save-images  собрать/найти образы и сохранить их в .tar для другого сервера.
#    --sanitize     сделать обезличенную копию пакета для публикации на GitHub.
#
# Thin trigger. All solutions are in the installer/*.py; here is only the analysis
# arguments and turning any failure into a clear report.
#
# Modes:
#   --check only check: plan, blockers. It doesn't change anything.
#   --install the installation or update.
#   --verify acceptance: all points of the record button chain.
#   --doctor diagnosis is unchanged.
#   --uninstall delete containers and module; entries and bot profile remain.
#   --save-images collect/find images and save them to .tar for another server.
#   --sanitize to make an impersonal copy of the package for publication on GitHub.
#
# ==========================================================================
set -Eeuo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly HERE

R=$'\033[0m'; B=$'\033[1m'; E=$'\033[31m'; Y=$'\033[33m'
export R B E Y

PHASE=""
ANSWERS=""
PYTHON=""
EXTRA=()

cleanup_on_error() {
    local code=$1 line=$2 cmd=$3
    printf '\n%sXX установка остановлена%s\n' "$E" "$R" >&2
    printf '   код возврата : %s\n' "$code" >&2
    printf '   строка       : %s\n' "$line" >&2
    printf '   команда      : %s\n' "$cmd" >&2
    printf '   каталог      : %s\n' "$PWD" >&2
    printf '\n  Ничего не удалено. Исправьте причину и повторите ту же команду.\n' >&2
    printf '  Если непонятно - снимите диагностику: bash install.sh --doctor %s\n\n' \
        "${ANSWERS:-<answers>}" >&2
    exit "$code"
}
trap 'cleanup_on_error $? $LINENO "$BASH_COMMAND"' ERR

usage() {
    cat <<'EOF'
Использование:
  bash install.sh <режим> <файл-ответов>

Режимы:
  --check         только проверка: план, блокеры. Ничего не меняет.
  --install       установка или обновление.
  --verify        приёмка: все точки цепочки кнопки записи.
  --doctor        диагностика без изменений.
  --uninstall     удалить контейнеры и модуль; записи и профиль бота остаются.
  --save-images   найти/собрать образы и сохранить их в .tar для другого сервера.
  --sanitize      обезличенная копия пакета для публикации на GitHub.
  --import-secrets найти пароли ботов в старой установке (монолит/Traefik-плагин)
                  и записать их файлами 0600 в RECORDER_BOT_PASSWORD_DIR.

Опции:
  -a, --answers <файл>      путь к файлу ответов (иначе ./answers.env)
      --build-images        разрешить сборку образов плагина из src/
      --image-source <s>    auto|local|build|pull
      --install-profile <p> gateway|full|auto
  -h, --help                эта справка

Примеры:
  cp answers.example /root/answers.env && chmod 600 /root/answers.env
  $EDITOR /root/answers.env
  bash install.sh --check   /root/answers.env
  bash install.sh --install /root/answers.env
  bash install.sh --verify  /root/answers.env
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --check|--install|--verify|--doctor|--uninstall|--save-images|--sanitize|--import-secrets)
            PHASE="${1#--}"; shift ;;
        -a|--answers)
            [ $# -ge 2 ] || { printf '%sпосле %s нужен путь к файлу%s\n\n' "$E" "$1" "$R" >&2; usage; exit 2; }
            ANSWERS="$2"; shift 2 ;;
        --answers=*) ANSWERS="${1#*=}"; shift ;;
        --out) [ $# -ge 2 ] || exit 2; EXTRA+=(--out "$2"); shift 2 ;;
        --build-images) EXTRA+=(--build-images); shift ;;
        --image-source) EXTRA+=(--image-source "$2"); shift 2 ;;
        --install-profile) EXTRA+=(--install-profile "$2"); shift 2 ;;
        -y|--yes) shift ;;
        -h|--help) usage; exit 0 ;;
        --*) printf '%sнеизвестная опция: %s%s\n\n' "$E" "$1" "$R" >&2; usage; exit 2 ;;
        *)
            if [ -z "$ANSWERS" ]; then ANSWERS="$1"; else
                printf '%sлишний аргумент: %s%s\n\n' "$E" "$1" "$R" >&2; usage; exit 2
            fi
            shift ;;
    esac
done

[ -n "$PHASE" ] || { usage; exit 2; }

# Python 3.10+ из системы: сторонних пакетов установщику не нужно.
for candidate in python3 python3.13 python3.12 python3.11 python3.10 python; do
    if command -v "$candidate" >/dev/null 2>&1; then PYTHON="$candidate"; break; fi
done
[ -n "$PYTHON" ] || { printf '%spython3 не найден. Установите: apt-get install -y python3%s\n' "$E" "$R" >&2; exit 1; }

if [ -z "$ANSWERS" ]; then ANSWERS="answers.env"; fi
# --sanitize работает без файла ответов: публикационная копия от стенда не зависит.
if [ "$PHASE" != "sanitize" ] && [ ! -f "$ANSWERS" ]; then
    printf '%sфайл ответов не найден: %s%s\n' "$E" "$ANSWERS" "$R" >&2
    printf '  Скопируйте образец: cp answers.example answers.env && chmod 600 answers.env\n' >&2
    exit 2
fi
case "$(stat -c '%a' "$ANSWERS" 2>/dev/null || echo '')" in
    600|400) : ;;
    "")      : ;;
    *)       printf '%s!! на %s права %s, ожидается 600%s\n' "$Y" "$ANSWERS" \
                "$(stat -c '%a' "$ANSWERS")" "$R" >&2
             printf '   исправьте: chmod 600 %s\n' "$ANSWERS" >&2 ;;
esac

exec "$PYTHON" "$HERE/installer/install.py" "$PHASE" "$ANSWERS" "${EXTRA[@]+"${EXTRA[@]}"}"
