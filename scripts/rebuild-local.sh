#!/usr/bin/env bash
# Быстрая пересборка образов api и dashboard без обращения к Docker Hub.
#
# Зачем: обычный `docker compose build dashboard` начинается с FROM node:22-alpine
# и тянет его с Docker Hub. На медленном канале это десятки минут, причём при
# каждой сборке заново (слой не успевает скачаться и не кэшируется). Здесь
# фронтенд собирается локальным Node, а новый код копируется поверх уже готовых
# образов techdebtmanager-pipeline и techdebtmanager-dashboard.
#
# Когда нужна обычная сборка (`docker compose build`): при изменении
# requirements.txt, системных пакетов, версий Node/nginx/sonar-scanner или
# структуры Dockerfile.

set -euo pipefail

cd "$(dirname "$0")/.."

BUILD_DIR=".build-local"

if ! docker image inspect techdebtmanager-pipeline:latest >/dev/null 2>&1 \
   || ! docker image inspect techdebtmanager-dashboard:latest >/dev/null 2>&1; then
    echo "Нет локальных образов techdebtmanager-*: нужна первая полная сборка." >&2
    echo "Выполните: docker compose --profile cloudpub build" >&2
    exit 1
fi

cleanup() { rm -rf "$BUILD_DIR"; }
trap cleanup EXIT

echo "[1/3] Фронтенд: npm run build"
(cd dashboard && npm run build)

echo "[2/3] Образ dashboard"
mkdir -p "$BUILD_DIR/dashboard"
cp -r dashboard/dist "$BUILD_DIR/dashboard/dist"
cp dashboard/nginx.conf "$BUILD_DIR/dashboard/nginx.conf"
cat > "$BUILD_DIR/dashboard/Dockerfile" <<'EOF'
FROM techdebtmanager-dashboard:latest
RUN rm -rf /usr/share/nginx/html/*
COPY dist /usr/share/nginx/html/
COPY nginx.conf /etc/nginx/conf.d/default.conf
EOF
docker build -q -t techdebtmanager-dashboard:latest "$BUILD_DIR/dashboard"

echo "[3/3] Образ api"
mkdir -p "$BUILD_DIR/api"
cp main.py api.py auth.py priority_ml.py "$BUILD_DIR/api/"
cp -r db "$BUILD_DIR/api/"
if [ -d tests ]; then cp -r tests "$BUILD_DIR/api/"; fi
cat > "$BUILD_DIR/api/Dockerfile" <<'EOF'
FROM techdebtmanager-pipeline:latest
WORKDIR /app
COPY main.py api.py auth.py ./
RUN rm -rf /app/tests /app/db
COPY db ./db
COPY tests ./tests
EOF
docker build -q -t techdebtmanager-pipeline:latest "$BUILD_DIR/api"

echo
echo "Готово. Запуск без пересборки:"
echo "  docker compose --profile cloudpub up -d"
