#!/bin/bash
# 启动「洛河大王八」值守（Docker 容器，隔离运行）
cd "$(dirname "$0")"
if ! command -v docker >/dev/null 2>&1; then
  echo "docker not found"; exit 1
fi
if [ -n "$(docker compose ps --status running -q 2>/dev/null)" ]; then
  echo "already running: $(docker compose ps --status running --format '{{.Name}}' 2>/dev/null | head -n 1)"
  exit 0
fi
docker compose up -d --build
sleep 1
if [ -n "$(docker compose ps --status running -q 2>/dev/null)" ]; then
  echo "started: $(docker compose ps --status running --format '{{.Name}}' 2>/dev/null | head -n 1)"
else
  echo "start failed, see: docker compose logs --tail=50"
  docker compose logs --tail=20 2>/dev/null
  exit 1
fi
