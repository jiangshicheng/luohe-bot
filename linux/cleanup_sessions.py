#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清理旧的 mcode exec 单轮会话目录（云端 cron 每日跑，默认只列出不删）。

只删 ~/.minimax/v2/sessions/YYYY/MM/DD/*-session_* 里同时满足以下条件的目录：
  - 有 manifest.json，sessionId 形如 mvs_...，source == "local-runtime"
  - messages.jsonl 里恰好 1 条 role=user 的消息（单轮 exec；多轮 TUI 会话不删）
  - 不含 snapshots/ 目录（有压缩快照的会话留作排查）
  - 目录内最新文件 mtime 距今 >= --min-age-hours（默认 6h，远大于 mcode 2m 超时，避免删正在写的）
  - sessionId 不在保护名单（--keep 或环境变量 LUOHE_KEEP_SESSION_IDS，逗号分隔；保护当前会话）
默认 dry-run；加 --apply 才真删，删完顺带清掉变空的日期/月目录。

用法：
  python3 cleanup_sessions.py                      # dry-run，列出将删除的会话
  python3 cleanup_sessions.py --apply              # 真删（cron 用这个）
  python3 cleanup_sessions.py --min-age-hours 1 --apply --keep mvs_xxx
"""
import argparse
import glob
import json
import os
import shutil
import sys
import time

DEFAULT_DIR = os.path.expanduser("~/.minimax/v2/sessions")


def _iter_session_dirs(root):
    pat = os.path.join(root, "[0-9][0-9][0-9][0-9]", "[0-9][0-9]", "[0-9][0-9]", "*-session_*")
    return sorted(p for p in glob.glob(pat) if os.path.isdir(p))


def _dir_stats(d):
    """返回 (最新 mtime, 总字节数)。"""
    latest = os.path.getmtime(d)
    size = 0
    for dp, dns, fns in os.walk(d):
        for n in dns:
            try:
                latest = max(latest, os.path.getmtime(os.path.join(dp, n)))
            except OSError:
                pass
        for n in fns:
            p = os.path.join(dp, n)
            try:
                st = os.stat(p)
                latest = max(latest, st.st_mtime)
                size += st.st_size
            except OSError:
                pass
    return latest, size


def _user_msg_count(d):
    """messages.jsonl 里 role=user 的条数；读不了返回 -1。"""
    path = os.path.join(d, "messages.jsonl")
    if not os.path.isfile(path):
        return -1
    n = 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    m = json.loads(ln).get("message") or {}
                except Exception:
                    continue
                if m.get("role") == "user":
                    n += 1
    except Exception:
        return -1
    return n


def _read_manifest(d):
    try:
        with open(os.path.join(d, "manifest.json"), "r", encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else None
    except Exception:
        return None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions-dir", default=os.environ.get("LUOHE_SESSIONS_DIR") or DEFAULT_DIR)
    ap.add_argument("--min-age-hours", type=float, default=6.0)
    ap.add_argument("--keep", action="append", default=[],
                    help="要保护的 sessionId（可多次传，也可逗号分隔）")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    keep = set()
    for k in os.environ.get("LUOHE_KEEP_SESSION_IDS", "").split(","):
        if k.strip():
            keep.add(k.strip())
    for k in args.keep:
        for part in k.split(","):
            if part.strip():
                keep.add(part.strip())

    root = args.sessions_dir
    if not os.path.isdir(root):
        print("sessions dir not found: %s" % root)
        return 0

    now = time.time()
    min_age = args.min_age_hours * 3600
    total = 0
    skipped = {"recent": 0, "keep": 0, "snapshots": 0, "multi_turn": 0, "bad": 0}
    victims = []
    for d in _iter_session_dirs(root):
        total += 1
        m = _read_manifest(d)
        if not m:
            skipped["bad"] += 1
            continue
        sid = str(m.get("sessionId") or "")
        if not sid.startswith("mvs_") or m.get("source") != "local-runtime":
            skipped["bad"] += 1
            continue
        if sid in keep or os.path.basename(d) in keep:
            skipped["keep"] += 1
            continue
        if os.path.isdir(os.path.join(d, "snapshots")):
            skipped["snapshots"] += 1
            continue
        if _user_msg_count(d) != 1:
            skipped["multi_turn"] += 1
            continue
        latest, size = _dir_stats(d)
        if now - latest < min_age:
            skipped["recent"] += 1
            continue
        victims.append((d, sid, size))

    freed = 0
    removed = 0
    for d, sid, size in victims:
        print("%s %s %s %d bytes" % ("DELETE" if args.apply else "DRYRUN-DELETE",
                                      os.path.relpath(d, root), sid, size))
        if args.apply:
            try:
                shutil.rmtree(d)
                removed += 1
                freed += size
            except OSError as e:
                print("  rm failed: %r" % (e,))
    if args.apply and removed:
        for d, sid, size in victims:
            p = os.path.dirname(d)
            while os.path.abspath(p) != os.path.abspath(root) and os.path.isdir(p):
                try:
                    if os.listdir(p):
                        break
                    os.rmdir(p)
                except OSError:
                    break
                p = os.path.dirname(p)
    print("sessions=%d candidates=%d deleted=%d freed_bytes=%d mode=%s skipped=%s" % (
        total, len(victims), removed, freed, "apply" if args.apply else "dry-run", skipped))
    return 0


if __name__ == "__main__":
    sys.exit(main())
