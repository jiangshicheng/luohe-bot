#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端 Linux 版「手」：X11 截屏 + tesseract OCR + xdotool 点击/输入/剪贴板。

替代 macOS 版 mac_look.py（cua-driver + Vision OCR）。跑在 Xtigervnc :1 虚拟屏上。
CLI:
  python3 linux_cu.py snap                  # 截全屏到 work/shot.png
  python3 linux_cu.py ocr [--json]          # 截一帧 + OCR，打印文本行（含中心坐标）
  python3 linux_cu.py click X Y
  python3 linux_cu.py click-text "文字"     # 找最新一帧含该文字的行，点其中心
  python3 linux_cu.py type "文字"           # 剪贴板 + ctrl+v
  python3 linux_cu.py key Return
  python3 linux_cu.py windows
  python3 linux_cu.py wgeom
"""
import json
import os
import re
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("LUOHE_DATA_DIR") or BASE_DIR
WORK = os.path.join(DATA_DIR, "work")
SHOT = os.path.join(WORK, "shot.png")

ENV = dict(os.environ)
ENV["DISPLAY"] = os.environ.get("LUOHE_DISPLAY", ":1")
ENV["XAUTHORITY"] = os.environ.get("LUOHE_XAUTHORITY") or os.path.expanduser("~/.Xauthority")

WECHAT_TITLES = ("Weixin", "WeChat", "微信")


def _run(cmd, timeout=30, input_data=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env=ENV, input=input_data)
        return p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return "", "timeout"


def snap(path=SHOT):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _run(["scrot", "-o", path])
    return path


def windows():
    out, _ = _run(["wmctrl", "-l"])
    rows = []
    for ln in out.splitlines():
        parts = ln.split(None, 3)
        if len(parts) == 4:
            rows.append({"id": parts[0], "title": parts[3].strip()})
    return rows


def find_wechat():
    for w in windows():
        if w["title"] in WECHAT_TITLES:
            return w
    return None


def wgeom():
    """返回微信窗口的屏幕几何 {x,y,w,h,id}（无窗口返回 None）。"""
    w = find_wechat()
    if not w:
        return None
    out, _ = _run(["xdotool", "getwindowgeometry", "--shell", w["id"]])
    g = {}
    for ln in out.splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            g[k.strip()] = v.strip()
    try:
        return {"id": w["id"], "x": int(g["X"]), "y": int(g["Y"]),
                "w": int(g["WIDTH"]), "h": int(g["HEIGHT"])}
    except Exception:
        return None


def activate_wechat(maximize=True):
    """激活微信窗口（可选最大化到 1600x900，坐标才稳定）。"""
    w = find_wechat()
    if not w:
        return None
    _run(["wmctrl", "-i", "-a", w["id"]])
    if maximize:
        _run(["wmctrl", "-i", "-r", w["id"], "-b", "add,maximized_vert,maximized_horz"])
    time.sleep(0.5)
    return w


def minimize_wechat():
    """最小化微信窗口（让新消息能弹出系统通知；微信在前台时不会发通知）。"""
    w = find_wechat()
    if w:
        _run(["xdotool", "windowminimize", w["id"]])


def ocr(path=None, lang="chi_sim+eng", psm=6):
    """对截图做 OCR，返回按行合并的列表: [{text,x,y,w,h,cx,cy}]。"""
    if path is None:
        path = snap()
    out, _ = _run(["tesseract", path, "stdout", "-l", lang, "--psm", str(psm), "tsv"], timeout=90)
    groups = {}
    for ln in out.splitlines()[1:]:
        cols = ln.split("\t")
        if len(cols) < 12:
            continue
        try:
            conf = float(cols[10])
            left, top, wd, ht = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
        except Exception:
            continue
        txt = cols[11].strip()
        if not txt or conf < 30:
            continue
        key = (cols[2], cols[3], cols[4])
        b = groups.setdefault(key, {"toks": [], "l": 10**9, "t": 10**9, "r": 0, "b": 0})
        b["toks"].append(txt)
        b["l"] = min(b["l"], left)
        b["t"] = min(b["t"], top)
        b["r"] = max(b["r"], left + wd)
        b["b"] = max(b["b"], top + ht)
    rows = []
    for key in sorted(groups.keys(), key=lambda k: (int(k[0]), int(k[1]), int(k[2]))):
        b = groups[key]
        sep = "" if "chi_sim" in lang else " "
        text = sep.join(b["toks"]).strip()
        if not text:
            continue
        rows.append({"text": text, "x": b["l"], "y": b["t"],
                     "w": b["r"] - b["l"], "h": b["b"] - b["t"],
                     "cx": (b["l"] + b["r"]) // 2, "cy": (b["t"] + b["b"]) // 2})
    return rows


def click(x, y, button=1):
    _run(["xdotool", "mousemove", str(int(x)), str(int(y)), "click", str(button)])


def click_text(needle, rows=None, row_pred=None):
    """在最新一帧 OCR 里找含 needle 的行并点其中心；找不到返回 None。"""
    rows = rows if rows is not None else ocr()
    for r in rows:
        if needle in r["text"] and (row_pred is None or row_pred(r)):
            click(r["cx"], r["cy"])
            return r
    return None


def paste_text(text):
    """把 text 放进剪贴板，再 ctrl+v 粘贴（中文只能这样输入）。"""
    # xclip 会 fork 子进程常驻持有剪贴板；不能让它继承 capture 管道，否则 subprocess.run 会一直等不到 EOF
    subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode("utf-8"),
                   env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    time.sleep(0.2)
    _run(["xdotool", "key", "--clearmodifiers", "ctrl+v"])


def key(k):
    _run(["xdotool", "key", "--clearmodifiers", k])


def type_text(text):
    paste_text(text)


def _main(argv):
    if not argv:
        print(__doc__)
        return 1
    cmd = argv[0]
    if cmd == "snap":
        print(snap())
    elif cmd == "ocr":
        rows = ocr()
        if "--json" in argv:
            print(json.dumps(rows, ensure_ascii=False))
        else:
            for r in rows:
                print("%4d,%4d  %s" % (r["cx"], r["cy"], r["text"]))
    elif cmd == "click":
        click(int(argv[1]), int(argv[2]))
    elif cmd == "click-text":
        r = click_text(argv[1])
        print("clicked", r)
    elif cmd in ("type", "type-text"):
        paste_text(argv[1])
    elif cmd == "key":
        key(argv[1])
    elif cmd == "windows":
        print(json.dumps(windows(), ensure_ascii=False, indent=1))
    elif cmd == "wgeom":
        print(json.dumps(wgeom(), ensure_ascii=False))
    else:
        print("unknown:", cmd)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
