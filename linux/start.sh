#!/bin/bash
# 启动「洛河大王八」值守（视觉值守 luohe_watch.py + mcode + linux_send）
cd "$(dirname "$0")"
if [ -f .env ]; then set -a; . ./.env; set +a; fi
if [ -f watch.pid ] && kill -0 "$(cat watch.pid)" 2>/dev/null; then
  echo "already running: pid $(cat watch.pid)"; exit 0
fi
export PATH="$HOME/.minimax-code/bin:$PATH"
export DISPLAY="${LUOHE_DISPLAY:-:1}"
export XAUTHORITY="${LUOHE_XAUTHORITY:-$HOME/.Xauthority}"
nohup python3 -u luohe_watch.py >/dev/null 2>>watch.err &
echo $! > watch.pid
sleep 1
if kill -0 "$(cat watch.pid)" 2>/dev/null; then echo "started: $(cat watch.pid)"; else echo "start failed, see watch.log"; tail -20 watch.log; fi
