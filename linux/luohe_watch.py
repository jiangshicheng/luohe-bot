#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""洛河大王八 · 云端 Linux 视觉值守 v2（共享群组记忆 + 并行 mcode 池 + 单次 OCR）

v2 改造（2026-12-29）针对 v1 实测「单条 23–31s」：
  1. 一次 scrot + 一次 RapidOCR：裁 (320,25)-(1600,850) 合并标题+聊天区，1x 不放大
     （v1 是 read_header tesseract + ocr_chat 2x RapidOCR，两次截屏两次 OCR ≈11–21s）
  2. 固定 sleep：activate 后 0.3s（activate_wechat 内含 0.5s）、click 后 0.9s（原 1.0/1.4）
  3. 多条新消息并行调 mcode：ThreadPoolExecutor 默认 3 路，各自独立 session
     （实测同一 session 并发会 local_session_busy，所以共享的是 memory/ 记忆文件而不是 session）
  4. 发送：点一次输入框，逐条 paste + Enter

用法：
  python3 luohe_watch.py            # 常驻
  python3 luohe_watch.py --read     # 调试：OCR 当前窗口并打印
  python3 luohe_watch.py --once     # 调试：直接处理一次（不检查 attention flag）
"""
import datetime
import difflib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
DATA_DIR = os.environ.get("LUOHE_DATA_DIR") or BASE_DIR
import linux_cu as cu          # noqa: E402
import linux_send              # noqa: E402
import luohe_daemon as dm      # noqa: E402
import luohe_memory as mm      # noqa: E402
import luohe_trace as trace    # noqa: E402

STATE_FILE = os.path.join(DATA_DIR, "watch_state.json")
WORK = os.path.join(DATA_DIR, "work")
SHOT = os.path.join(WORK, "shot.png")

CROP_X, CROP_Y, CROP_X2, CROP_Y2 = 320, 25, 1600, 850
CHAT_TOP = 95
CHAT_BOTTOM = 850
ROW1_XY = (160, 115)
POLL_SEC = 1.2
MAX_WORKERS = 3

BOT_ALIASES = {"洛书", "洛河大王八", "大王八", "大王", "河图", "助手", "机器人"}
_QUOTE_RE = re.compile(r"^([^:：\n]{1,12})[:：]\s*(.+)$")
_SYSTEM_MSG_RE = re.compile(
    r"邀请你加入群聊|进入可查看详情|撤回了一条消息|以上是打招呼的内容|拍了拍|"
    r"加入了群聊|修改群名为|开启了朋友验证|领取了红包"
)

_ocr_engine = None


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(os.path.join(DATA_DIR, "watch.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def _engine():
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr_engine = RapidOCR()
    return _ocr_engine


def ocr_frame():
    """截屏一次 -> PIL 裁 (320,25)-(1600,850) -> RapidOCR 1x -> 坐标换算回屏幕绝对坐标。"""
    cu.snap()
    from PIL import Image
    import numpy as np
    im = Image.open(SHOT).convert("RGB")
    arr = np.array(im.crop((CROP_X, CROP_Y, CROP_X2, CROP_Y2)))
    res, _ = _engine()(arr)
    rows = []
    for box, text, score in (res or []):
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        r = {"text": (text or "").strip(),
             "x": min(xs) + CROP_X, "x2": max(xs) + CROP_X,
             "y": min(ys) + CROP_Y, "y2": max(ys) + CROP_Y,
             "score": score}
        r["cx"] = (r["x"] + r["x2"]) / 2.0
        r["cy"] = (r["y"] + r["y2"]) / 2.0
        rows.append(r)
    return rows


def parse_title(rows):
    """标题区（cy < CHAT_TOP）：取最上面一行的文字拼起来。"""
    cand = [r for r in rows if r["cy"] < CHAT_TOP and r["text"]]
    if not cand:
        return ""
    cand.sort(key=lambda r: (r["cy"], r["x"]))
    top = cand[0]["cy"]
    line = [r for r in cand if abs(r["cy"] - top) <= 12]
    line.sort(key=lambda r: r["x"])
    return " ".join(r["text"] for r in line).strip()


def _is_time(t):
    return re.fullmatch(r"\d{1,2}:\d{2}", t.strip()) is not None


def roster_names():
    names = set()
    try:
        with open(dm.MEMBERS_MEMORY, "r", encoding="utf-8") as f:
            for ln in f:
                if ln.startswith("### "):
                    names.add(ln[4:].strip())
    except Exception:
        pass
    names.add(dm.PRIVATE_FOCUS)
    return names


def _join_lines(texts):
    """OCR 把同一气泡的折行拆成多行时拼回去（中文直接相连，英文加空格）。"""
    out = ""
    for t in texts:
        if not out:
            out = t
        elif out[-1].isascii() and out[-1].isalnum() and t[:1].isascii() and t[:1].isalnum():
            out += " " + t
        else:
            out += t
    return out.strip()


def parse_private_units(rows):
    """私聊：左侧（x<500）的连续 OCR 行聚成一个气泡块；卡片/多行只算一条消息。"""
    blocks = []
    cur = None

    def flush():
        nonlocal cur
        if cur and cur["rows"]:
            blocks.append(cur)
        cur = None

    for r in sorted(rows, key=lambda r: (r["cy"], r["x"])):
        t = r["text"].strip()
        if not t or _is_time(t):
            continue
        if r["cy"] < CHAT_TOP or r["cy"] > CHAT_BOTTOM:
            continue
        if r["x"] >= 500:            # 右侧 = 自己的消息
            flush()
            continue
        # 同一个气泡内的折行间距 <=28px；不同消息气泡间距 ≈56px
        if cur is not None and (r["cy"] - cur["last_y"]) <= 28:
            cur["rows"].append(t)
            cur["last_y"] = r["cy"]
            continue
        flush()
        cur = {"rows": [t], "last_y": r["cy"]}
    flush()
    units = []
    for b in blocks:
        text = _join_lines(b["rows"])
        if not text:
            continue
        if _SYSTEM_MSG_RE.search(text):
            continue
        units.append({"sender": dm.PRIVATE_FOCUS, "text": text})
    return units


def parse_group_units(rows, extra_names=None):
    """群聊：按昵称行把气泡分成一条条逻辑消息，并剔除引用块/系统行/折行。

    extra_names（set，可选）：调用方传入的本群已知昵称集合；解析过程中会把
    引用块里看到的新昵称补进去，供后续识别。
    """
    names = roster_names() | set(BOT_ALIASES) | set(extra_names or ())
    blocks = []
    pending = None
    cur = None

    def flush():
        nonlocal cur
        if cur and cur["rows"]:
            blocks.append(cur)
        cur = None

    for r in sorted(rows, key=lambda r: (r["cy"], r["x"])):
        t = r["text"].strip()
        if not t or _is_time(t):
            continue
        if r["cy"] < CHAT_TOP or r["cy"] > CHAT_BOTTOM:
            continue
        if r["x"] >= 500:           # 右侧 = 自己的消息
            flush()
            pending = None
            continue
        if r["x"] < 376:
            # 微信 Linux 群聊：昵称在左侧昵称列（x≈369-370），气泡正文从 x≈382 起。
            # 用几何列区分，避免顶部消息被裁掉昵称后，把正文误当昵称导致整窗错位
            flush()
            pending = t
            continue
        # 正文列（376 <= x < 500）
        if cur is not None and pending is None:
            cur["rows"].append(r)
            continue
        flush()
        cur = {"sender": pending or "", "rows": [r]}
        pending = None
    flush()

    units = []
    for b in blocks:
        rows_b = b["rows"]
        # 引用块：微信把被引用的话放在正文下方（灰色小字，以“昵称：”开头，首行间距≈33px）
        quote_start = None
        for i, r in enumerate(rows_b):
            m = _QUOTE_RE.match(r["text"].strip())
            if not m:
                continue
            qname = m.group(1).strip()
            if i == 0:
                # 整条消息就是引用（没有自己的新文字）
                if qname in names or qname in BOT_ALIASES:
                    quote_start = 0
                    break
                continue
            gap = r["cy"] - rows_b[i - 1]["cy"]
            h = r["y2"] - r["y"]
            if qname in names or qname in BOT_ALIASES or gap >= 26 or h <= 18:
                quote_start = i
                if isinstance(extra_names, set) and qname:
                    extra_names.add(qname)
                break
        body = rows_b if quote_start is None else rows_b[:quote_start]
        text = _join_lines([r["text"].strip() for r in body])
        if not text:
            continue
        if _SYSTEM_MSG_RE.search(text):
            continue
        units.append({"sender": b["sender"], "text": text})
    return units


def _norm_text(t):
    return re.sub(r"[\s\u3000，。！？、；：,.!?;:…~～\"'“”‘’（）()\[\]【】]+", "", t or "")


def _sim(a, b):
    na, nb = _norm_text(a), _norm_text(b)
    if na == nb:
        return 1.0
    if not na or not nb:
        return 0.0
    if min(len(na), len(nb)) >= 2 and (na in nb or nb in na) and abs(len(na) - len(nb)) <= 2:
        return 0.92
    return difflib.SequenceMatcher(None, na, nb).ratio()


def diff_new(prev, cur, thresh=0.80):
    """cur 比 prev 多出来的尾部；用模糊比对容忍 OCR 抖动（多字/少字/标点）。"""
    if not prev:
        return []
    maxk = min(len(prev), len(cur))
    for k in range(maxk, 0, -1):
        ok = True
        for i in range(k):
            if _sim(prev[-k + i], cur[i]) < thresh:
                ok = False
                break
        if ok:
            return cur[k:]
    if cur and _sim(cur[-1], prev[-1]) < 0.8:
        return [cur[-1]]
    return []


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def record(rec):
    try:
        with open(dm.MSG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def send_replies(replies):
    """当前会话已打开：点一次输入框，逐条 xclip 粘贴 + Enter。"""
    g = cu.wgeom() or {"x": 0, "y": 0, "w": 1600, "h": 900}
    ix = int(g["x"] + g["w"] * 0.45)
    iy = int(g["y"] + g["h"] * 0.885)
    cu.click(ix, iy)
    time.sleep(0.15)
    oks = []
    for text in replies:
        if not text:
            oks.append(False)
            continue
        cu.paste_text(text)
        time.sleep(0.2)
        cu.key("Return")
        time.sleep(0.35)
        oks.append(True)
    return oks


def send_in_open_chat(text):
    """兼容旧接口：发一条。"""
    return send_replies([text])[0]


def try_handle(rows, state):
    """对一帧 OCR 结果做判断/处理。返回 (status, title, key)。
    status: handled（发了回复）/ no_new（是目标会话但无新消息）/ not_target（标题不是目标）"""
    title = parse_title(rows)
    is_private = dm.PRIVATE_FOCUS in title
    group = None if is_private else dm.match_group(title)
    is_group = group is not None
    if not (is_private or is_group):
        return "not_target", title, ""
    key = dm.PRIVATE_FOCUS if is_private else group
    st = state.setdefault(key, {})
    if is_private:
        units = parse_private_units(rows)
    else:
        learned = set(st.get("names") or [])
        units = parse_group_units(rows, extra_names=learned)
        if learned:
            st["names"] = list(learned)[-80:]
    prev = st.get("tail")
    cur = [u["text"] for u in units]
    if not prev:
        # 首次见到该会话（或上次窗口内没有可解析的对方消息）：只把最后一条当新消息
        extras = cur[-1:] if cur else []
    else:
        extras = diff_new(prev, cur)
    st["tail"] = cur[-30:]
    save_state(state)
    if not extras:
        return "no_new", title, key
    tid = trace.new_trace_id()
    t_start = time.time()
    chat_type = "private" if is_private else "group"
    log("NEW %s: %r" % (key, extras))
    if is_group and group == dm.FOCUS_GROUP:
        try:
            n_raw = mm.log_group_raw(units[-len(extras):])
            if n_raw:
                log("RAW +%d group msgs" % n_raw)
        except Exception as e:  # noqa: BLE001
            log("group_raw error: %r" % (e,))
    new_units = units[-len(extras):] if extras else []
    trace.emit(tid, "recv", source="watch", chat_type=chat_type, conversation=key,
               title=title, count=len(new_units),
               messages=[{"sender": u.get("sender") or (dm.PRIVATE_FOCUS if is_private else ""),
                          "text": u["text"]} for u in new_units])
    todo = []
    deferred = []          # 未触发/未回复消息的记录，补在整批回复之后写，保持时间顺序
    for idx, u in enumerate(new_units):
        content = u["text"]
        sender = u.get("sender") or (dm.PRIVATE_FOCUS if is_private else "")
        if _SYSTEM_MSG_RE.search(content):
            trace.emit(tid, "should_reply", ok=False, reason="system", group=group,
                       match=None, msg_index=idx, sender=sender, text=content)
            log("skip system msg: %s" % content[:60])
            continue
        if is_group:
            allowed = dm.should_reply(content, group=group, trace_id=tid,
                                      msg_index=idx, sender=sender)
        else:
            allowed = True
            trace.emit(tid, "should_reply", ok=True, reason="private", group=None,
                       match=None, msg_index=idx, sender=sender, text=content)
        if not allowed:
            enabled = dm.group_reply_enabled(group)
            log("skip reply (%s): %s" % ("group reply disabled" if not enabled else "not triggered", content[:60]))
            if group == dm.KUAKUA_GROUP:
                # 夸夸群未触发的消息也入库，作为后续回复的上下文
                deferred.append({"time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                 "title": key, "chat_type": "group", "sender": sender,
                                 "text": content, "replied": False, "reply": "",
                                 "note": "未回复：群回复已关闭" if not enabled else "未回复：未触发夸夸群规则"})
            continue
        todo.append((sender, content))
    if not todo:
        trace.emit(tid, "final", replied=False, reason="no_todo", reply="",
                   ms=round((time.time() - t_start) * 1000, 1))
    if todo:
        # 整批合并成一条回复：去重保序，内容最多取最近 3 条，合并后最多 140 字
        texts = []
        for _, content in todo:
            if content not in texts:
                texts.append(content)
        sender_target = ""
        for s, _ in reversed(todo):
            if s:
                sender_target = s
                break
        if not sender_target and is_private:
            sender_target = dm.PRIVATE_FOCUS
        picked = texts[-3:]
        merged = (" / ".join(picked))[:140]
        t1 = time.time()
        reply = ""
        quick_used = False
        if len(texts) == 1:
            q = dm.quick_reply(sender_target, texts[0], is_private=is_private, group=group)
            if q:
                reply = q
                quick_used = True
                log("QUICK %r -> %s" % (texts[0][:20], q))
        if reply:
            trace.emit(tid, "path", path="quick", merged=merged, batch=len(todo),
                       unique=len(texts), effort=None)
        else:
            eff = "low" if all(dm.pick_effort(t, group=group) == "low" for t in texts) else dm.MCODE_EFFORT
            trace.emit(tid, "path", path="mcode", merged=merged, batch=len(todo),
                       unique=len(texts), effort=eff)
            log("EFFORT %s <- %r" % (eff, merged[:40]))
            try:
                reply = dm.make_reply(sender_target, merged, is_private=is_private,
                                      effort=eff, group=group, trace_id=tid)
            except Exception as ex:  # noqa: BLE001
                log("make_reply error: %r" % (ex,))
                trace.emit(tid, "error", where="make_reply", error=repr(ex))
                reply = ""
        t_llm = time.time() - t1
        if len(todo) > 1:
            log("BATCH %d msgs -> 1 reply (unique=%d)" % (len(todo), len(texts)))
        log("LLM %s in %.1fs (quick=%d, msgs=%d)"
            % ("quick" if quick_used else "1 reply", t_llm, 1 if quick_used else 0, len(todo)))
        t2 = time.time()
        oks = send_replies([reply])
        t_send = time.time() - t2
        ok = bool(oks and oks[0])
        trace.emit(tid, "send", ok=ok, ms=round(t_send * 1000, 1),
                   chars=len(reply or ""), method="watch_ocr",
                   detail=("" if ok else ("empty_reply" if not reply else "send_failed")))
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for idx, (sender, content) in enumerate(todo):
            is_last = idx == len(todo) - 1
            record({"time": now, "title": key,
                    "chat_type": "private" if is_private else "group",
                    "sender": sender, "text": content,
                    "replied": ok if is_last else False,
                    "reply": reply if is_last else "",
                    "note": "" if is_last else "并入同批回复"})
        log("REPLY -> %s | %s" % (key, reply))
        log("LLM+SEND %.1fs + %.1fs" % (t_llm, t_send))
        trace.emit(tid, "final", replied=ok,
                   reason="" if ok else ("empty_reply" if not reply else "send_failed"),
                   reply=reply, quick=bool(quick_used),
                   ms=round((time.time() - t_start) * 1000, 1))
    for rec in deferred:
        record(rec)
    return "handled", title, key


def process_attention(state):
    """v2.1：先 OCR 已打开的聊天（是目标且有新消息就直接处理，不点列表，避免
    点已打开会话 toggle 收起导致多一次 OCR）；否则点列表第一行再判一次。"""
    t0 = time.time()
    w = cu.find_wechat()
    if not w:
        return
    cu.activate_wechat(maximize=True)   # 内含 sleep 0.5
    time.sleep(0.3)
    rows = ocr_frame()
    status, title, key = try_handle(rows, state)
    log("frame1 title=%r status=%s (%.1fs)" % (title, status, time.time() - t0))
    if status == "handled":
        cu.minimize_wechat()
        return
    cu.click(*ROW1_XY)                  # 新消息会话被顶到列表第一行
    time.sleep(0.9)
    rows = ocr_frame()
    status, title, key = try_handle(rows, state)
    log("frame2 title=%r status=%s (%.1fs)" % (title, status, time.time() - t0))
    if status == "handled":
        cu.minimize_wechat()
        return
    if status == "not_target" and not title:
        cu.click(*ROW1_XY)              # 点了刚打开的会话被 toggle 收起 → 再点开
        time.sleep(0.9)
        rows = ocr_frame()
        status, title, key = try_handle(rows, state)
        log("frame3 title=%r status=%s (%.1fs)" % (title, status, time.time() - t0))
    cu.minimize_wechat()


def watch_loop():
    log("watch start")
    cu.activate_wechat(maximize=True)
    time.sleep(1)
    cu.minimize_wechat()
    state = load_state()
    while True:
        busy = False
        try:
            w = cu.find_wechat()
            if w:
                out, _ = cu._run(["xprop", "-id", w["id"], "_NET_WM_STATE"])
                if "DEMANDS_ATTENTION" in out:
                    log("attention flag detected")
                    busy = True
                    try:
                        process_attention(state)
                    finally:
                        busy = False
        except Exception as e:  # noqa: BLE001
            log("loop error: %r" % (e,))
            busy = False
        try:
            mm.tick(paused=busy)      # 记忆抽取 / 成员画像定时器（后台线程低优先级跑）
        except Exception as e:  # noqa: BLE001
            log("mem tick error: %r" % (e,))
        time.sleep(POLL_SEC)


def debug_read():
    rows = ocr_frame()
    print("title:", parse_title(rows))
    for r in sorted(rows, key=lambda r: (r["cy"], r["x"])):
        if CHAT_TOP <= r["cy"] <= CHAT_BOTTOM:
            print("%5d,%5d  %s" % (r["cx"], r["cy"], r["text"]))


if __name__ == "__main__":
    if "--read" in sys.argv:
        debug_read()
    elif "--once" in sys.argv:
        process_attention(load_state())
    else:
        watch_loop()
