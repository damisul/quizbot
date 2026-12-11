#!/usr/bin/env bash
# Обновление quizbot на проде: свежий образ из GHCR, пересоздание контейнера
# и уборка прежних образов quizbot — остаётся только тот, на котором он работает.
set -euo pipefail

cd "$(dirname "$0")"

PROJECT=quizbot
CONTAINER=quizbot
IMAGE_SOURCE=org.opencontainers.image.source=https://github.com/damisul/quizbot

podman-compose -p "$PROJECT" pull
podman-compose -p "$PROJECT" down
podman-compose -p "$PROJECT" up -d

status=""
for _ in $(seq 1 30); do
    status=$(podman inspect --format '{{.State.Health.Status}}' "$CONTAINER")
    [ "$status" = "healthy" ] && break
    sleep 2
done
podman ps --filter "name=$CONTAINER" --format '{{.Names}}: {{.Status}}'
if [ "$status" != "healthy" ]; then
    echo "контейнер не стал healthy — последние строки лога:" >&2
    podman logs --tail 20 "$CONTAINER" >&2
    exit 1
fi

current=$(podman inspect --format '{{.Image}}' "$CONTAINER")
for id in $(podman images --filter "label=$IMAGE_SOURCE" --format '{{.ID}}'); do
    case "$current" in
        "$id"*) continue ;;
    esac
    echo "удаляю прежний образ $id"
    podman rmi -f "$id" >/dev/null
done