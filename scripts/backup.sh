#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
mkdir -p backups
target=${1:-backups/svitlo-$(date -u +%Y%m%dT%H%M%SZ).dump}
tmp=$(mktemp "${target}.tmp.XXXXXX")
trap 'rm -f "$tmp"' EXIT HUP INT TERM
docker compose exec -T db pg_dump -U svitlo -d svitlo -Fc > "$tmp"
# A hard link fails if the target exists, preventing accidental overwrites.
ln "$tmp" "$target"
printf 'Резервная копия создана: %s\n' "$target"
