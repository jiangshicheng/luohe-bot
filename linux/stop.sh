#!/bin/bash
# 停止「洛河大王八」值守容器
cd "$(dirname "$0")"
if command -v docker >/dev/null 2>&1; then
  docker compose down -t 15 2>/dev/null || true
fi
echo done
