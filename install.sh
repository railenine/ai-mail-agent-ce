#!/bin/sh
# Fresh installations only. No shell evaluation of the generated .env.
set -eu

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

CDPATH='' cd -P -- "$(dirname -- "$0")"
root=$(pwd -P)
[ -f docker-compose.yml ] && [ -f scripts/setup_env.py ] || fail "Запусти установщик из полной копии проекта."
for path in .env mailagent.db mailagent.db-shm mailagent.db-wal mail-storage; do
    if [ -e "$path" ] || [ -L "$path" ]; then
        fail "Обнаружена прежняя установка. Настройки не изменены. Для обновления сохрани её .env и имя проекта."
    fi
done
# Shell overrides take precedence over the wizard's fresh project and credentials.
if [ -n "${APP_ENV_FILE+x}${APP_SETUP_KEY+x}${COMPOSE_FILE+x}${COMPOSE_PROJECT_NAME+x}\
${APP_PORT+x}${APP_AUTH_USERNAME+x}${APP_AUTH_PASSWORD+x}\
${APP_TOTP_SECRET+x}${APP_TOTP_REQUIRED+x}${APP_ALLOWED_HOSTS+x}\
${POSTGRES_DB+x}${POSTGRES_USER+x}${POSTGRES_PASSWORD+x}\
${COMPOSE_ENV_FILES+x}${DOCKER_HOST+x}${DOCKER_CONTEXT+x}" ]; then
    fail "Найдены переменные Docker, Compose или приложения. Открой чистый терминал с локальным Docker."
fi
case "$root" in
    *,*|*\"*) fail "Для подключения папки к Docker нужен путь без запятых и двойных кавычек." ;;
esac
command -v docker >/dev/null 2>&1 || fail "Установи Docker с плагином Compose."
case "$(docker context inspect --format '{{.Endpoints.docker.Host}}')" in
    unix:///*) ;;
    *) fail "Для установки нужен локальный Docker с Unix-сокетом." ;;
esac
docker compose version >/dev/null || fail "Нужен Docker Compose v2 или новее."
security=$(docker info --format '{{json .SecurityOptions}}') || fail "Запусти Docker и проверь доступ текущего пользователя."
case "$security" in
    *rootless*) owner=0:0 ;;
    *) owner="$(id -u):$(id -g)" ;;
esac

if [ "$#" -gt 1 ] || { [ "$#" -eq 1 ] && [ "$1" != "--web" ]; }; then
    fail "Допустимый параметр — --web"
fi
# Only this temporary container needs Python. It cannot reach the mail server.
docker run --rm -it --network none --read-only --log-driver none --cap-drop ALL \
    --security-opt no-new-privileges --user "$owner" \
    --mount "type=bind,source=$root,target=/setup" \
    python:3.11-slim python -I -B /setup/scripts/setup_env.py --docker-install "$@" || exit $?

[ -f .env ] && [ ! -L .env ] || fail "Мастер не создал обычный файл .env. Запуск остановлен."
[ "$(head -n 1 .env)" = '# Created by scripts/setup_env.py. Private file. Do not commit or share.' ] ||
    fail "Неожиданный формат .env. Запуск остановлен."
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env)
port=$(sed -n 's/^APP_PORT=//p' .env)
# Check complete values, including duplicate lines, before using them as arguments.
case "$project" in
    mail-????????????????) suffix=${project#mail-} ;;
    *) fail "Не удалось определить имя новой установки." ;;
esac
case "$suffix" in
    *[!0-9a-f]*) fail "Некорректное имя проекта." ;;
esac
case "$port" in
    ''|*[!0-9]*|??????*) fail "Некорректный порт панели." ;;
esac
[ "$port" -ge 1 ] && [ "$port" -le 65535 ] || fail "Некорректный порт панели."

if ! docker compose --env-file .env -f docker-compose.yml -p "$project" up -d --build --wait; then
    printf '%s\n' "Не удалось запустить панель. Сохрани .env и проверь, свободен ли порт $port." \
        "После исправления повтори в каталоге проекта" \
        "docker compose --env-file .env -f docker-compose.yml -p $project up -d --build --wait" >&2
    exit 1
fi
printf '\nПанель готова. Открой http://127.0.0.1:%s/ на этой машине.\n' "$port"
