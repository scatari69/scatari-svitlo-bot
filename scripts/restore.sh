#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ "$#" -lt 1 ] || [ "$#" -gt 2 ] || [ ! -f "$1" ]; then
    printf 'Использование: %s ПУТЬ_К_КОПИИ [НОВАЯ_БАЗА]\n' "$0" >&2
    exit 2
fi
backup=$1
database=${2:-svitlo_restore}
case "$database" in
    svitlo|postgres|template*|''|*[!a-z0-9_]*)
        printf 'Укажите новое безопасное имя базы из строчных латинских букв, цифр и подчёркиваний.\n' >&2
        exit 2 ;;
esac
if [ "${#database}" -gt 63 ]; then
    printf 'Слишком длинное имя базы.\n' >&2
    exit 2
fi
docker compose exec -T db createdb -U svitlo -- "$database"
printf 'База %s создана; выполняется восстановление.\n' "$database"
if ! docker compose exec -T db pg_restore -U svitlo -d "$database" --no-owner --exit-on-error < "$backup"; then
    printf 'Восстановление не завершено; частичная база %s сохранена для проверки.\n' "$database" >&2
    exit 1
fi
printf 'Копия восстановлена в отдельную базу %s.\n' "$database"
