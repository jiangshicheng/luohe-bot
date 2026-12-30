#!/bin/bash
cd "$(dirname "$0")"
for f in watch.pid daemon.pid; do
  if [ -f "$f" ] && kill "$(cat $f)" 2>/dev/null; then echo "stopped pid $(cat $f)"; fi
  rm -f "$f"
done
pkill -f 'dbus-monitor --session' 2>/dev/null
echo done
