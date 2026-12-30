#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在云端 Linux 微信 4.1.13 里给指定会话发一条文本 —— Linux 版 mac_send.py。

依赖 linux_cu.py（scrot + tesseract + xdotool + xclip）。
流程: 激活/最大化微信窗口 -> 在左侧会话列表 OCR 找到目标会话并点击（找不到才退回搜索框）
      -> 点输入框 -> 剪贴板粘贴回复 -> 回车。

实测（2026-12-29，1600x873 最大化）：
  - 搜索框只出「Internet search results」，找不到本地会话，所以先走列表点击
  - 输入框在窗口下方 y≈760~890，点 (0.45w, 0.885h) 有效，回车发送

用法:
    python3 linux_send.py <会话名> <文字>
    import linux_send; ok, detail = linux_send.send_text("联系人", "文字")
"""
import os
import re
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
import linux_cu as cu

LEFT_LIST_MAX_X = 340          # 左侧会话列表的右边界（x 再大就是聊天区）
INPUT_BOX_FRAC = (0.45, 0.885)  # 输入框点击位置: 窗口宽/高比例
SEARCH_WAIT = 1.2


def _norm(s):
    return re.sub(r"\s+", "", s or "").lower()


def _find(rows, needles, pred=None):
    for r in rows:
        if any(_norm(n) in _norm(r["text"]) for n in needles) and (pred is None or pred(r)):
            return r
    return None


def _is_open(rows, chat):
    """聊天区顶部标题（x>320, y<120）是不是目标会话。"""
    target = _norm(chat)
    return any(r["cx"] > 320 and r["cy"] < 120 and target in _norm(r["text"]) for r in rows)


def open_chat(chat):
    """激活微信 -> 在会话列表点目标会话（OCR 定位）；找不到再退回搜索框。

    注意：微信 4.x 点「当前已打开会话」的列表行会 toggle 收起（实测），所以先看标题栏，
    已经开着就不再点；点完没打开（被 toggle 关了）就再点一次。
    """
    if cu.activate_wechat(maximize=True) is None:
        return False
    time.sleep(0.4)
    rows = cu.ocr()
    if _is_open(rows, chat):
        return True
    target = _norm(chat)
    hit = None
    for r in rows:
        if r["cx"] < LEFT_LIST_MAX_X and target and target in _norm(r["text"]):
            hit = r
            break
    if hit:
        cu.click(hit["cx"], hit["cy"])
        time.sleep(1.0)
        rows2 = cu.ocr()
        if not _is_open(rows2, chat):
            cu.click(hit["cx"], hit["cy"])   # 上一次把已开会话 toggle 收起 -> 再点一次
            time.sleep(1.0)
        return True
    # 兜底: 搜索框（本机实测基本找不到本地会话，只当备用）
    s = _find(rows, ("Search", "搜索"), pred=lambda r: r["cy"] < 130 and r["cx"] < LEFT_LIST_MAX_X)
    if s:
        cu.click(s["cx"], s["cy"])
    else:
        cu.click(170, 82)
    time.sleep(0.3)
    cu.key("ctrl+a")
    cu.paste_text(chat)
    time.sleep(SEARCH_WAIT)
    cu.key("Return")
    time.sleep(0.8)
    return True


def send_text(chat, text):
    """给会话 chat 发一条文本；返回 (ok, detail)。"""
    try:
        if not open_chat(chat):
            return False, "未找到微信窗口"
        g = cu.wgeom() or {"x": 0, "y": 27, "w": 1600, "h": 873}
        ix = int(g["x"] + g["w"] * INPUT_BOX_FRAC[0])
        iy = int(g["y"] + g["h"] * INPUT_BOX_FRAC[1])
        cu.click(ix, iy)
        time.sleep(0.3)
        cu.paste_text(text)
        time.sleep(0.4)
        cu.key("Return")
        time.sleep(0.3)
        cu.minimize_wechat()   # 发完就最小化，否则微信在前台时收不到新消息通知
        return True, "sent"
    except Exception as e:  # noqa: BLE001
        return False, "异常:%r" % (e,)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    ok, detail = send_text(sys.argv[1], sys.argv[2])
    print("ok=%s detail=%s" % (ok, detail))
