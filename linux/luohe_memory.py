#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""洛河大王八 · 记忆抽取模块 + 群成员定期画像（v3）

两件事（设计见 luohe-watch-architecture 第 3 页）：
  1. 记忆抽取器 extract_memories()：每 20 条新消息 / 每 30 分钟（或手动 --extract）
     输入最近 20 条 messages.jsonl + 新增 group_raw 原文 + 旧版 project.md / group_2027.md
     调 mcode exec --effort low 输出 JSON 补丁 → 去重 / 冲突标「待确认」→ .bak → 写回 auto 区
  2. 群成员画像器 profile_members()：每日 23:00（或手动 --profile）
     遍历 members.md 的 roster，只跑当日有新发言的人；输出成员卡，整段替换 ### 名称 段
  3. auto 区滚动归并 consolidate_memories()：tick 检查 + 手动 --consolidate
     超过 7 天的旧 auto bullet 或整卡超出 build_context 截断上限时，调 mcode 压成一条
     「历史摘要」放在 auto 区顶部；人工区与最近 bullet 原样保留
状态：memory/.extract_state.json、memory/.profile_state.json、memory/.consolidate_state.json
日志：memory_ops.log

用法：
  python3 luohe_memory.py --extract      # 手动跑一次记忆抽取
  python3 luohe_memory.py --profile      # 手动跑一次成员画像
  python3 luohe_memory.py --consolidate  # 手动跑一次 auto 区滚动归并
  python3 luohe_memory.py --status       # 看状态
环境变量 LUOHE_DATA_DIR 可覆盖数据目录（兼容旧名 LUOHE_DIR）。
"""
import argparse
import contextlib
import datetime
import difflib
import fcntl
import json
import os
import re
import shutil
import sys
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
DATA_DIR = os.environ.get("LUOHE_DATA_DIR") or os.environ.get("LUOHE_DIR") or BASE_DIR

MEMORY_DIR = os.path.join(DATA_DIR, "memory")
PROJECT_MEMORY = os.path.join(MEMORY_DIR, "project.md")
GROUP_MEMORY = os.path.join(MEMORY_DIR, "group_2027.md")
MEMBERS_MEMORY = os.path.join(MEMORY_DIR, "members.md")
MSG_FILE = os.path.join(DATA_DIR, "messages.jsonl")
GROUP_RAW_FILE = os.path.join(DATA_DIR, "group_raw.jsonl")
EXTRACT_STATE_FILE = os.path.join(MEMORY_DIR, ".extract_state.json")
PROFILE_STATE_FILE = os.path.join(MEMORY_DIR, ".profile_state.json")
LOCK_FILE = os.path.join(MEMORY_DIR, ".memory.lock")
OPS_LOG = os.path.join(DATA_DIR, "memory_ops.log")

EXTRACT_MSG_BATCH = 20          # 触发阈值：新消息条数
EXTRACT_INTERVAL_SEC = 1800     # 触发阈值：30 分钟
EXTRACT_INPUT_LIMIT = 20        # 喂给模型最近 messages.jsonl 条数
EXTRACT_RAW_LIMIT = 40          # 喂给模型新增 group_raw 条数上限
PROFILE_HOUR = 23               # 每日 23:00 之后跑画像
FAIL_BACKOFF_SEC = 600          # 失败后 10 分钟再试
AUTO_START = "<!-- auto:updates:start -->"
AUTO_END = "<!-- auto:updates:end -->"
MCODE_EFFORT = "low"
MCODE_TIMEOUT = 150

# auto 区滚动归并：超过窗口的旧 bullet 压成一条「历史摘要」，人工区永远不动
CONSOLIDATE_DAYS = 7                # 超过 N 天的旧 auto bullet 滚进历史摘要
CONSOLIDATE_MIN_OLD = 4             # 旧 bullet 少于此数（且未超上限）就先不调模型
CONSOLIDATE_COOLDOWN_SEC = 6 * 3600 # 两次归并之间至少间隔 6 小时，避免聊天活跃时反复归并
CONSOLIDATE_STATE_FILE = os.path.join(MEMORY_DIR, ".consolidate_state.json")
PROJECT_CAP = 3500                  # 与 luohe_daemon.MEM_CTX_CAP_PROJECT 一致
GROUP_CAP = 3000                    # 与 luohe_daemon.MEM_CTX_CAP_GROUP 一致
HISTORY_PREFIX = "历史摘要"
HISTORY_MAX_CHARS = 900             # 历史摘要正文字符上限
RECENT_KEEP_MIN_PROJECT = 12        # 超上限时至少保留最近 N 条原文 bullet
RECENT_KEEP_MIN_GROUP = 10
SIZE_RESERVE = 200                  # 给下次抽取前的新 bullet 留的余量

_mcode = None                   # 测试注入：callable(prompt) -> str
_tick_lock = threading.Lock()
_worker = None


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(OPS_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


# ---------- 基础工具 ----------

@contextlib.contextmanager
def memory_lock():
    """文件锁：抽取器 / 画像器 / watcher 写 group_raw 互斥。"""
    os.makedirs(MEMORY_DIR, exist_ok=True)
    f = open(LOCK_FILE, "a+")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()


def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def _read_jsonl(path):
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    rows.append(json.loads(ln))
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return rows


def _line_count(path):
    try:
        with open(path, "rb") as f:
            return sum(1 for ln in f if ln.strip())
    except Exception:
        return 0


def _relevant_messages():
    """只取项目相关消息（私聊 + 项目群）；夸夸群的消息不进项目记忆抽取。"""
    out = []
    for r in _read_jsonl(MSG_FILE):
        if r.get("chat_type") == "private":
            out.append(r)
            continue
        title = r.get("title") or ""
        focus_group = os.environ.get("LUOHE_FOCUS_GROUP", "项目群")
        if focus_group and focus_group in title:
            out.append(r)
    return out


def _load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        log("save_state error %s: %r" % (path, e))


def _write_with_bak(path, text):
    """写前先 .bak 备份，tmp + replace 原子替换。"""
    if os.path.exists(path):
        try:
            shutil.copy2(path, path + ".bak")
        except Exception as e:  # noqa: BLE001
            log("bak error %s: %r" % (path, e))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def call_mcode(prompt):
    if _mcode is not None:
        return _mcode(prompt)
    import luohe_daemon as dm
    return dm.mcode_exec(prompt, timeout=MCODE_TIMEOUT, effort=MCODE_EFFORT, mode="lightweight")


def parse_json_obj(text):
    """从 mcode 输出里抠出第一个 JSON 对象（容忍前后废话 / 代码块）。"""
    s = (text or "").strip()
    i = s.find("{")
    if i < 0:
        return None
    dec = json.JSONDecoder()
    try:
        obj, _ = dec.raw_decode(s[i:])
        return obj if isinstance(obj, dict) else None
    except Exception:
        j = s.rfind("}")
        if j > i:
            try:
                obj = json.loads(s[i:j + 1])
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
        return None


def _fmt_ts(ts):
    """'2026-12-29 22:40:31' -> '12-29 22:40'"""
    m = re.match(r"^\d{4}-(\d{2})-(\d{2})[ T](\d{2}:\d{2})", (ts or "").strip())
    if m:
        return "%s-%s %s" % (m.group(1), m.group(2), m.group(3))
    return (ts or "").strip()


def _now_ts_short():
    return datetime.datetime.now().strftime("%m-%d %H:%M")


def _valid_time(t):
    return bool(re.match(r"^\d{1,2}-\d{1,2}(\s+\d{1,2}:\d{2})?$", (t or "").strip()))


def _norm(s):
    return re.sub(r"[\s，。、；：！？,.;:!?（）()【】\[\]「」『』\"'“”…\-—·•*]+", "", s or "")


# ---------- group_raw.jsonl 入库（watcher 调） ----------

def log_group_raw(units):
    """watcher 每次 OCR 到群聊新消息时调用：追加到 group_raw.jsonl（按最近 40 条去重）。"""
    if not units:
        return 0
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with memory_lock():
        recent = _read_jsonl(GROUP_RAW_FILE)[-40:]
        seen = {((r.get("sender") or "").strip(), (r.get("text") or "").strip()) for r in recent}
        add = []
        for u in units:
            text = (u.get("text") or "").strip()
            if not text:
                continue
            sender = (u.get("sender") or "").strip()
            key = (sender, text)
            if key in seen:
                continue
            seen.add(key)
            add.append({"time": now, "sender": sender, "text": text})
        if add:
            with open(GROUP_RAW_FILE, "a", encoding="utf-8") as f:
                for r in add:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return len(add)


# ---------- 记忆抽取器 ----------

def _auto_section_bullets(text):
    """auto 区里已有的 bullet 正文（去日期前缀），用于去重。"""
    out = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s.startswith("- "):
            continue
        s = re.sub(r"^-\s*（[^）]{1,24}）\s*", "", s)
        s = re.sub(r"^-\s*", "", s)
        if s:
            out.append(s)
    return out


def _is_dup(cand, existing_norms, existing_texts):
    cn = _norm(cand)
    if not cn:
        return True
    if cn in existing_norms:
        return True
    for n, t in zip(existing_norms, existing_texts):
        if len(cn) >= 6 and (cn in n or n in cn):
            return True
        if difflib.SequenceMatcher(None, cn, n).ratio() >= 0.82:
            return True
    return False


def append_auto_bullets(text, bullets):
    """把 bullets 追加到 auto:updates 区的末尾。"""
    if not bullets:
        return text
    block = "\n".join(bullets)
    if AUTO_START in text and AUTO_END in text:
        head, rest = text.split(AUTO_START, 1)
        mid, tail = rest.split(AUTO_END, 1)
        if not mid.strip():
            new_mid = "\n" + block + "\n"
        elif mid.endswith("\n"):
            new_mid = mid + block + "\n"
        else:
            new_mid = mid + "\n" + block + "\n"
        return head + AUTO_START + new_mid + AUTO_END + tail
    sep = "" if (not text or text.endswith("\n")) else "\n"
    return (text + sep + "\n" + AUTO_START + "\n" + block + "\n" + AUTO_END + "\n")


def _fmt_bullet(text, tm, prefix=""):
    t = _now_ts_short() if not _valid_time(tm) else tm.strip()
    body = (prefix + text).strip()
    return "- （%s）%s" % (t, body)


def _apply_updates(proj_text, grp_text, data):
    """把 LLM 返回的补丁应用到两张卡（去重 / 冲突待确认 / low confidence 待确认）。"""
    proj_norms = [_norm(x) for x in _auto_section_bullets(proj_text)]
    proj_texts = _auto_section_bullets(proj_text)
    grp_norms = [_norm(x) for x in _auto_section_bullets(grp_text)]
    grp_texts = _auto_section_bullets(grp_text)
    proj_bullets, grp_bullets = [], []
    stats = {"proj_added": 0, "grp_added": 0, "conflicts": 0, "dup": 0, "invalid": 0}

    def handle_list(items, target):
        nonlocal proj_norms, proj_texts, grp_norms, grp_texts, proj_bullets, grp_bullets
        if not isinstance(items, list):
            return
        for it in items:
            if isinstance(it, dict):
                text = str(it.get("text") or "").strip()
                tm = str(it.get("time") or "").strip()
                conf = str(it.get("confidence") or "").strip().lower()
                reason = str(it.get("reason") or "").strip()
            else:
                text, tm, conf, reason = str(it).strip(), "", "", ""
            if len(text) < 4:
                stats["invalid"] += 1
                continue
            if len(text) > 160:
                text = text[:158] + "…"
            prefix = ""
            if target == "conflict":
                prefix = "待确认："
                if reason:
                    text = text + "（与旧卡冲突：%s）" % reason[:60]
            elif conf == "low":
                prefix = "待确认（低置信）："
            if target == "project":
                if _is_dup(text, proj_norms, proj_texts):
                    stats["dup"] += 1
                    continue
                b = _fmt_bullet(text, tm, prefix)
                proj_bullets.append(b)
                proj_norms.append(_norm(text))
                proj_texts.append(text)
                stats["proj_added"] += 1
            elif target == "group":
                if _is_dup(text, grp_norms, grp_texts):
                    stats["dup"] += 1
                    continue
                b = _fmt_bullet(text, tm, prefix)
                grp_bullets.append(b)
                grp_norms.append(_norm(text))
                grp_texts.append(text)
                stats["grp_added"] += 1
            else:  # conflict
                tgt = "project" if (isinstance(it, dict) and str(it.get("target") or "").lower().startswith("proj")) else "group"
                if tgt == "project":
                    if _is_dup(text, proj_norms, proj_texts):
                        stats["dup"] += 1
                        continue
                    proj_bullets.append(_fmt_bullet(text, tm, prefix))
                    proj_norms.append(_norm(text))
                    proj_texts.append(text)
                else:
                    if _is_dup(text, grp_norms, grp_texts):
                        stats["dup"] += 1
                        continue
                    grp_bullets.append(_fmt_bullet(text, tm, prefix))
                    grp_norms.append(_norm(text))
                    grp_texts.append(text)
                stats["conflicts"] += 1

    handle_list(data.get("project_updates"), "project")
    handle_list(data.get("group_updates"), "group")
    handle_list(data.get("conflicts"), "conflict")
    new_proj = append_auto_bullets(proj_text, proj_bullets)
    new_grp = append_auto_bullets(grp_text, grp_bullets)
    stats["project_text"] = new_proj
    stats["group_text"] = new_grp
    stats["project_bullets"] = proj_bullets
    stats["group_bullets"] = grp_bullets
    return stats


def _extract_prompt(proj, grp, msgs, raw_new):
    lines = [
        "你是梅花拳元旦视频项目的记忆抽取器。只输出一个 JSON 对象，不要任何解释或代码块标记。",
        "",
        "【任务】从下面新消息里抽取值得长期记住的事实，分别更新项目卡 project.md 和群档案 group_2027.md。",
        "只抽：项目进度、分工、决定、时间点、素材事实、待办/承诺变化。",
        "不抽：寒暄、表情、重复信息、助手已回过的客套话。",
        "",
        "【规则】",
        "1. 每条 text ≤60 字，第三人称陈述句，写清谁/什么时候/做了什么。",
        "2. 与旧卡已有内容重复的不要输出。",
        "3. 与旧卡矛盾的新信息不要覆盖：放 conflicts，reason 写清与旧卡哪句冲突（会被标「待确认」）。",
        "4. 不确定的不要编造；confidence 用 high/medium/low。",
        "5. 输出格式：",
        '{"project_updates":[{"text":"...","time":"MM-DD HH:MM","confidence":"high"}],'
        ' "group_updates":[{"text":"...","time":"MM-DD HH:MM","confidence":"high"}],'
        ' "conflicts":[{"target":"project|group","text":"...","reason":"...","time":"MM-DD HH:MM"}]}',
        "没有就给空数组。",
        "",
        "【现有 project.md】",
        proj or "(空)",
        "",
        "【现有 group_2027.md】",
        grp or "(空)",
        "",
        "【新消息 · messages.jsonl 最近 %d 条（含助手回复）】" % len(msgs),
    ]
    if not msgs:
        lines.append("(无)")
    for r in msgs:
        ts = _fmt_ts(r.get("time"))
        sender = r.get("sender") or "?"
        txt = r.get("text") or ""
        rep = (r.get("reply") or "").strip()
        if r.get("replied") and rep:
            lines.append("[%s] %s: %s → 助手回: %s" % (ts, sender, txt, rep))
        else:
            lines.append("[%s] %s: %s (%s)" % (ts, sender, txt, r.get("note") or "未回"))
    lines.append("")
    lines.append("【新消息 · group_raw 新增群聊原文 %d 条】" % len(raw_new))
    if not raw_new:
        lines.append("(无)")
    for r in raw_new:
        lines.append("[%s] %s: %s" % (_fmt_ts(r.get("time")), r.get("sender") or "群友", r.get("text") or ""))
    return "\n".join(lines)


def extract_memories(manual=False):
    """记忆抽取一次。返回 summary dict。"""
    relevant = _relevant_messages()
    n_msg = len(relevant)
    n_raw = _line_count(GROUP_RAW_FILE)
    ex = _load_state(EXTRACT_STATE_FILE)
    msgs = relevant[-EXTRACT_INPUT_LIMIT:]
    raw_all = _read_jsonl(GROUP_RAW_FILE)
    start_raw = int(ex.get("raw_line") or 0)
    if manual and start_raw >= len(raw_all):
        raw_new = raw_all[-EXTRACT_INPUT_LIMIT:]
    else:
        raw_new = raw_all[start_raw:][-EXTRACT_RAW_LIMIT:]
    if not msgs and not raw_new:
        log("extract: 无可抽取消息，跳过")
        return {"ok": False, "reason": "no_data"}
    proj = _read(PROJECT_MEMORY)
    grp = _read(GROUP_MEMORY)
    prompt = _extract_prompt(proj, grp, msgs, raw_new)
    t0 = time.time()
    out = call_mcode(prompt)
    dt = time.time() - t0
    data = parse_json_obj(out)
    if not isinstance(data, dict):
        log("extract: LLM 输出无法解析（%.1fs）：%r" % (dt, (out or "")[:160]))
        with memory_lock():
            ex = _load_state(EXTRACT_STATE_FILE)
            ex["last_fail_ts"] = time.time()
            _save_state(EXTRACT_STATE_FILE, ex)
        return {"ok": False, "reason": "bad_output", "sec": round(dt, 1)}
    with memory_lock():
        proj_now = _read(PROJECT_MEMORY)
        grp_now = _read(GROUP_MEMORY)
        res = _apply_updates(proj_now, grp_now, data)
        if res["project_bullets"]:
            _write_with_bak(PROJECT_MEMORY, res["project_text"])
        if res["group_bullets"]:
            _write_with_bak(GROUP_MEMORY, res["group_text"])
        ex = _load_state(EXTRACT_STATE_FILE)
        ex.update({
            "msg_line": n_msg,
            "raw_line": n_raw,
            "last_run_ts": time.time(),
            "last_run": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "last_added_project": res["proj_added"],
            "last_added_group": res["grp_added"],
            "last_conflicts": res["conflicts"],
        })
        ex.pop("last_fail_ts", None)
        _save_state(EXTRACT_STATE_FILE, ex)
    log("extract: +%d project, +%d group, %d conflicts, %d dup, %d invalid (%.1fs)"
        % (res["proj_added"], res["grp_added"], res["conflicts"], res["dup"], res["invalid"], dt))
    return {"ok": True, "project": res["proj_added"], "group": res["grp_added"],
            "conflicts": res["conflicts"], "dup": res["dup"], "sec": round(dt, 1)}


# ---------- 群成员画像器 ----------

def _roster():
    text = _read(MEMBERS_MEMORY)
    names = []
    for ln in text.splitlines():
        if ln.strip().startswith("<!-- auto:"):
            break
        if ln.startswith("### "):
            n = ln[4:].strip()
            if n and n not in names:
                names.append(n)
    return names


def _member_aliases(name):
    aliases = [name]
    for part in re.findall(r"[^（）()\s]+", name):
        if part and part not in aliases:
            aliases.append(part)
    return aliases


def _sender_match(name, sender):
    s = (sender or "").strip()
    if not s:
        return False
    for a in _member_aliases(name):
        if len(a) >= 2 and (a in s or s in a):
            return True
    return False


def _member_section(text, name):
    lines = text.splitlines()
    out = []
    hit = False
    for ln in lines:
        if ln.startswith("### "):
            if hit:
                break
            if ln[4:].strip() == name:
                hit = True
                out.append(ln)
                continue
        if hit:
            if ln.strip().startswith("<!-- auto:"):
                break
            out.append(ln)
    return "\n".join(out).strip() if hit else ""


def replace_member_section(text, name, card_body):
    lines = text.splitlines()
    out = []
    i = 0
    replaced = False
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("### ") and ln[4:].strip() == name:
            out.append("### " + name)
            out.append(card_body.rstrip())
            i += 1
            while i < len(lines) and not lines[i].startswith("### ") and not lines[i].strip().startswith("<!-- auto:"):
                i += 1
            out.append("")
            replaced = True
            continue
        out.append(ln)
        i += 1
    res = "\n".join(out)
    if not res.endswith("\n"):
        res += "\n"
    return res if replaced else text


def _sanitize_card(card, today, name):
    lines = []
    for ln in (card or "").splitlines():
        s = ln.rstrip()
        if s.startswith("### "):
            continue
        if not s.strip():
            continue
        if not s.lstrip().startswith("- "):
            s = "- " + s.lstrip()
        lines.append(s)
    if not lines:
        return ""
    if not any("上次更新日" in x for x in lines):
        lines.append("- 上次更新日：%s" % today)
    body = "\n".join(lines)
    if len(body) > 1500:
        return ""
    return body


def _profile_prompt(name, card, rows, today):
    lines = [
        "你是梅花拳元旦视频项目的群成员画像器。只输出一个 JSON 对象，不要解释或代码块标记。",
        "",
        "【任务】根据旧成员卡和 %s 今日（%s）在微信群的发言，更新这个成员的画像卡。" % (name, today),
        "",
        "【规则】",
        "1. 只写发言里能证实的事实；不臆测性格，不编造没说过的事。",
        "2. 五个字段：角色 / 分工 / 关注点 / 近况 / 上次更新日。旧卡里仍然有效的信息保留，新事实合并或替换过期信息。",
        "3. card 字段输出完整成员卡正文：markdown 无序列表（每行以「- 」开头），不要 ### 标题，不要别的段落。",
        "4. 近况写今天说过/做过的事（有日期带上）；上次更新日写 %s。" % today,
        '5. 今日发言没有产生任何新信息就返回 {"skip": true}。',
        '6. 输出格式：{"card":"- 角色：...\\n- 分工：...\\n- 关注点：...\\n- 近况：...\\n- 上次更新日：%s","new_facts":["..."]}' % today,
        "",
        "【旧成员卡】",
        card or "### " + name + "\n(暂无)",
        "",
        "【%s 今日群聊发言】" % name,
    ]
    for r in rows:
        ts = _fmt_ts(r.get("time"))
        hm = ts[-5:] if re.search(r"\d{2}:\d{2}$", ts) else ""
        lines.append("[%s] %s" % (hm or ts, r.get("text") or ""))
    return "\n".join(lines)


def profile_members(manual=False):
    """群成员画像一次（只跑当日有新发言的 roster 成员）。返回 summary。"""
    now = datetime.datetime.now()
    today = now.strftime("%Y-%m-%d")
    raw = _read_jsonl(GROUP_RAW_FILE)
    today_rows = [r for r in raw if (r.get("time") or "").startswith(today)]
    names = _roster()
    vp = _load_state(PROFILE_STATE_FILE)
    vp.setdefault("members", {})
    if not today_rows:
        log("profile: 今日 group_raw 无新消息，跳过")
        vp.update({"last_date": today, "last_run": now.strftime("%Y-%m-%d %H:%M:%S")})
        with memory_lock():
            _save_state(PROFILE_STATE_FILE, vp)
        return {"ok": True, "updated": 0, "skipped": 0, "failed": 0, "reason": "no_today_messages"}
    text = _read(MEMBERS_MEMORY)
    updated, skipped, failed = [], [], []
    for name in names:
        mrows = [r for r in today_rows if _sender_match(name, r.get("sender") or "")]
        if not mrows:
            continue
        card = _member_section(text, name)
        out = call_mcode(_profile_prompt(name, card, mrows, today))
        data = parse_json_obj(out)
        if not isinstance(data, dict):
            failed.append(name)
            log("profile: %s 输出无法解析" % name)
            continue
        if data.get("skip"):
            skipped.append(name)
            log("profile: %s skip（今日无新信息）" % name)
            continue
        body = _sanitize_card(str(data.get("card") or ""), today, name)
        if not body:
            skipped.append(name)
            log("profile: %s card 为空/超长，跳过" % name)
            continue
        new_text = replace_member_section(text, name, body)
        if new_text != text:
            text = new_text
            updated.append(name)
            log("profile: %s 更新（%d 条今日发言）" % (name, len(mrows)))
    if updated:
        with memory_lock():
            _write_with_bak(MEMBERS_MEMORY, text)
    vp["members"].update({n: today for n in (updated + skipped)})
    vp["last_run"] = now.strftime("%Y-%m-%d %H:%M:%S")
    if not failed:
        vp["last_date"] = today
        vp.pop("last_fail_ts", None)
    else:
        vp["last_fail_ts"] = time.time()
    with memory_lock():
        _save_state(PROFILE_STATE_FILE, vp)
    log("profile: updated=%s skipped=%s failed=%s" % (updated, skipped, failed))
    return {"ok": not failed, "updated": len(updated), "skipped": len(skipped), "failed": len(failed),
            "names": updated}


# ---------- auto 区滚动归并 ----------

_BULLET_DATE_RE = re.compile(r"^-\s*（(\d{1,2})-(\d{1,2})(?:\s+\d{1,2}:\d{2})?）")
_HISTORY_RE = re.compile(r"^-\s*（历史摘要(?:\s+(\d{1,2}-\d{1,2})～(\d{1,2}-\d{1,2}))?）(.*)$")


def _split_auto_region(text):
    """拆出 auto 区：返回 (before, mid, after)，before 到 AUTO_START 止，after 从 AUTO_END 起。"""
    if AUTO_START not in text or AUTO_END not in text:
        return None
    i = text.find(AUTO_START)
    j = text.find(AUTO_END, i + len(AUTO_START))
    if j < 0:
        return None
    return text[:i + len(AUTO_START)], text[i + len(AUTO_START):j], text[j:]


def _bullet_date(line, today):
    """bullet 行首的 MM-DD 转 date（跨年自动回退一年）；不是日期 bullet 返回 None。"""
    m = _BULLET_DATE_RE.match((line or "").strip())
    if not m:
        return None
    month, day = int(m.group(1)), int(m.group(2))
    try:
        d = datetime.date(today.year, month, day)
    except ValueError:
        return None
    if d > today + datetime.timedelta(days=1):
        try:
            d = datetime.date(today.year - 1, month, day)
        except ValueError:
            return None
    return d


def _plan_consolidate(text, kind, now=None):
    """算本轮要归并哪些行（纯本地，不调模型）。不需要归并返回 None。

    规则：① 超过 CONSOLIDATE_DAYS 天的旧 bullet 够数就滚进历史摘要；
         ② 整卡超出 build_context 截断上限时，再从最旧的非历史 bullet 补进归并列表，
            至少保留最近 keep_min 条原文；
         ③ 人工区（AUTO_START 之前）与无法识别的行一律不动。
    """
    now = now or datetime.datetime.now()
    today = now.date()
    split = _split_auto_region(text)
    if not split:
        return None
    before, mid, after = split
    cap = PROJECT_CAP if kind == "project" else GROUP_CAP
    keep_min = RECENT_KEEP_MIN_PROJECT if kind == "project" else RECENT_KEEP_MIN_GROUP
    lines = [ln.strip() for ln in mid.splitlines() if ln.strip()]
    history = None
    dated = []
    for idx, ln in enumerate(lines):
        m = _HISTORY_RE.match(ln)
        if m:
            if history is not None:
                return None                      # 多条历史摘要：交给人工处理
            history = {"idx": idx, "start": m.group(1), "end": m.group(2),
                       "body": (m.group(3) or "").strip(), "line": ln}
            continue
        d = _bullet_date(ln, today)
        if d is None:
            return None                          # 有认不出的行：宁可不归并
        dated.append({"idx": idx, "date": d, "line": ln})
    if not dated:
        return None
    cutoff = today - datetime.timedelta(days=CONSOLIDATE_DAYS)
    old = [b for b in dated if b["date"] < cutoff]
    merge_ids = {b["idx"] for b in old}
    reason = "age" if len(old) >= CONSOLIDATE_MIN_OLD else ""
    budget_auto = max(600, cap - len(before) - len(after) - SIZE_RESERVE)
    if history:
        est_hist = len(history["line"]) + 200      # 已有摘要：按实际长度 + 少量增长余量估
    else:
        est_hist = len("- （历史摘要 12-12～12-29）") + HISTORY_MAX_CHARS

    def _est():
        kept = [b for b in dated if b["idx"] not in merge_ids]
        return est_hist + sum(len(b["line"]) + 1 for b in kept)

    if _est() > budget_auto:
        extra_candidates = sorted((b for b in dated if b["idx"] not in merge_ids),
                                  key=lambda b: (b["date"], b["idx"]))
        for b in extra_candidates:
            remain = len(dated) - len(merge_ids)
            if remain <= keep_min or _est() <= budget_auto:
                break
            merge_ids.add(b["idx"])
            reason = reason or "size"
    if not merge_ids:
        return None
    if not reason:
        return None                              # 既不超龄也不超限，不动
    merged = sorted((b for b in dated if b["idx"] in merge_ids), key=lambda b: b["idx"])
    kept = [b for b in dated if b["idx"] not in merge_ids]
    ds = sorted(b["date"] for b in merged)
    start_label = (history.get("start") if history and history.get("start") else None) \
        or "%02d-%02d" % (ds[0].month, ds[0].day)
    end_label = "%02d-%02d" % (ds[-1].month, ds[-1].day)
    return {
        "reason": reason,
        "history_line": history["line"] if history else None,
        "history_body": history["body"] if history else "",
        "merged_lines": [b["line"] for b in merged],
        "kept_lines": [b["line"] for b in kept],
        "start_label": start_label,
        "end_label": end_label,
        "kind": kind,
    }


def _consolidate_prompt(kind, history_body, merged_lines, max_chars):
    title = "项目卡 project.md" if kind == "project" else "群档案 group_2027.md"
    lines = [
        "你是梅花拳元旦视频项目的记忆卡维护器。只输出一个 JSON 对象，不要任何解释或代码块标记。",
        "",
        "【任务】把 %s 的 auto 区里这些过期待归并记录压缩成一段「历史摘要」，供后续长期记忆使用。" % title,
        "【保留】拍板的决定、分工变化、时间节点、已交付产出、未完成承诺/待办、稳定事实。",
        "【删除】一次性寒暄、重复问答、临时查书问答（问完已答复的）、过程性细节。",
        "【写法】第三人称陈述句，用中文逗号或分号连成一段；不要分点、不要换行；总长不超过 %d 字。" % max_chars,
        "【合并】如有旧历史摘要，与新记录合并去重：仍然有效的保留，已过时或被推翻的删掉。",
        '【输出】{"summary":"……"}',
        "",
        "【旧历史摘要】",
        history_body or "(无)",
        "",
        "【待归并记录（共 %d 条）】" % len(merged_lines),
    ]
    lines.extend(merged_lines)
    return "\n".join(lines)


def consolidate_card(path, kind, now=None):
    """对一张卡做一次 auto 区滚动归并。返回 summary dict。"""
    now = now or datetime.datetime.now()
    text = _read(path)
    plan = _plan_consolidate(text, kind, now=now)
    if not plan:
        return {"ok": True, "changed": False, "reason": "nothing_to_merge"}
    prompt = _consolidate_prompt(kind, plan["history_body"], plan["merged_lines"], HISTORY_MAX_CHARS)
    t0 = time.time()
    out = call_mcode(prompt)
    dt = time.time() - t0
    data = parse_json_obj(out)
    summary = str(data.get("summary") or "").strip() if isinstance(data, dict) else ""
    summary = re.sub(r"\s+", " ", summary).strip()
    if len(summary) < 8:
        log("consolidate[%s]: LLM 输出无法解析或为空（%.1fs）：%r" % (kind, dt, (out or "")[:160]))
        return {"ok": False, "changed": False, "reason": "bad_output", "sec": round(dt, 1)}
    if len(summary) > HISTORY_MAX_CHARS:
        summary = summary[:HISTORY_MAX_CHARS - 1] + "…"
    history_line = "- （%s %s～%s）%s" % (HISTORY_PREFIX, plan["start_label"], plan["end_label"], summary)
    with memory_lock():
        cur = _read(path)
        split = _split_auto_region(cur)
        if not split:
            return {"ok": False, "changed": False, "reason": "markers_missing"}
        before, mid, after = split
        cur_lines = [ln.strip() for ln in mid.splitlines() if ln.strip()]
        merge_set = set(plan["merged_lines"])
        if plan["history_line"]:
            merge_set.add(plan["history_line"])
        cur_set = set(cur_lines)
        missing = [ln for ln in merge_set if ln not in cur_set]
        if missing:
            # 调模型期间卡片被改过（手工改动等）：放弃本次，避免写坏
            log("consolidate[%s]: 卡片在调模型期间有变化，放弃本次（缺 %d 行）" % (kind, len(missing)))
            return {"ok": False, "changed": False, "reason": "concurrent_change"}
        kept_cur = [ln for ln in cur_lines if ln not in merge_set]
        new_mid = "\n".join([history_line] + kept_cur)
        new_text = before + "\n" + new_mid + "\n" + after
        _write_with_bak(path, new_text)
    return {"ok": True, "changed": True, "reason": plan["reason"],
            "merged": len(plan["merged_lines"]), "kept": len(plan["kept_lines"]),
            "summary_chars": len(summary), "sec": round(dt, 1),
            "range": "%s～%s" % (plan["start_label"], plan["end_label"])}


def consolidate_memories(now=None):
    """检查并归并 project.md / group_2027.md 的 auto 区。返回 summary dict。"""
    now = now or datetime.datetime.now()
    ts_now = now.timestamp()
    results = {}
    any_fail = False
    changed = False
    for kind, path in (("project", PROJECT_MEMORY), ("group", GROUP_MEMORY)):
        try:
            r = consolidate_card(path, kind, now=now)
        except Exception as e:  # noqa: BLE001
            log("consolidate[%s] crash: %r" % (kind, e))
            r = {"ok": False, "changed": False, "reason": "crash"}
        results[kind] = r
        if not r.get("ok"):
            any_fail = True
        if r.get("changed"):
            changed = True
            log("consolidate[%s]: 归并 %d 条旧记录 → 摘要 %d 字（%s）"
                % (kind, r.get("merged", 0), r.get("summary_chars", 0), r.get("range", "")))
    if changed or any_fail:
        with memory_lock():
            cs = _load_state(CONSOLIDATE_STATE_FILE)
            cs["last_run"] = now.strftime("%Y-%m-%d %H:%M:%S")
            cs["last_run_ts"] = ts_now
            cs["last_changed"] = changed
            if any_fail:
                cs["last_fail_ts"] = ts_now
            else:
                cs.pop("last_fail_ts", None)
            _save_state(CONSOLIDATE_STATE_FILE, cs)
    return {"ok": not any_fail, "changed": changed, "results": results}


# ---------- 定时触发（watcher 主循环调 tick） ----------

def _ensure_baseline():
    """首次运行：把 extract 状态基线设成当前行数，避免刚上线就对旧消息跑一次。"""
    if os.path.exists(EXTRACT_STATE_FILE):
        return
    with memory_lock():
        if os.path.exists(EXTRACT_STATE_FILE):
            return
        _save_state(EXTRACT_STATE_FILE, {
            "msg_line": len(_relevant_messages()),
            "raw_line": _line_count(GROUP_RAW_FILE),
            "last_run_ts": time.time(),
            "last_run": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "baseline": True,
        })


def _due_jobs(now=None):
    now = now or datetime.datetime.now()
    _ensure_baseline()
    jobs = []
    ex = _load_state(EXTRACT_STATE_FILE)
    n_msg = len(_relevant_messages())
    n_raw = _line_count(GROUP_RAW_FILE)
    new_msg = max(0, n_msg - int(ex.get("msg_line") or 0))
    new_raw = max(0, n_raw - int(ex.get("raw_line") or 0))
    new_total = new_msg + new_raw
    if new_total > 0 and (time.time() - float(ex.get("last_fail_ts") or 0) >= FAIL_BACKOFF_SEC):
        if new_total >= EXTRACT_MSG_BATCH:
            jobs.append("extract")
        elif time.time() - float(ex.get("last_run_ts") or 0) >= EXTRACT_INTERVAL_SEC:
            jobs.append("extract")
    vp = _load_state(PROFILE_STATE_FILE)
    today = now.strftime("%Y-%m-%d")
    if (now.hour >= PROFILE_HOUR and vp.get("last_date") != today
            and time.time() - float(vp.get("last_fail_ts") or 0) >= FAIL_BACKOFF_SEC):
        jobs.append("profile")
    cs = _load_state(CONSOLIDATE_STATE_FILE)
    ts_now = now.timestamp()
    if (ts_now - float(cs.get("last_fail_ts") or 0) >= FAIL_BACKOFF_SEC
            and ts_now - float(cs.get("last_run_ts") or 0) >= CONSOLIDATE_COOLDOWN_SEC):
        need = False
        for kind, path in (("project", PROJECT_MEMORY), ("group", GROUP_MEMORY)):
            try:
                if _plan_consolidate(_read(path), kind, now=now):
                    need = True
                    break
            except Exception:  # noqa: BLE001
                pass
        if need:
            jobs.append("consolidate")
    return jobs


def _run_jobs(jobs):
    for j in jobs:
        try:
            if j == "extract":
                extract_memories()
            elif j == "profile":
                profile_members()
            elif j == "consolidate":
                consolidate_memories()
        except Exception as e:  # noqa: BLE001
            log("%s crash: %r" % (j, e))


def tick(paused=False):
    """watcher 主循环每轮调一次：到点就在后台线程里低优先级跑（同一时刻只跑一个，不和回复抢）。"""
    global _worker
    if paused:
        return
    with _tick_lock:
        if _worker is not None and _worker.is_alive():
            return
        try:
            jobs = _due_jobs()
        except Exception as e:  # noqa: BLE001
            log("tick due error: %r" % (e,))
            return
        if not jobs:
            return
        log("tick: launch %s" % jobs)
        _worker = threading.Thread(target=_run_jobs, args=(jobs,), name="mem-maint", daemon=True)
        _worker.start()


def status():
    ex = _load_state(EXTRACT_STATE_FILE)
    vp = _load_state(PROFILE_STATE_FILE)
    info = {
        "base_dir": DATA_DIR,
        "messages_lines": _line_count(MSG_FILE),
        "group_raw_lines": _line_count(GROUP_RAW_FILE),
        "extract_state": ex,
        "profile_state": vp,
        "consolidate_state": _load_state(CONSOLIDATE_STATE_FILE),
        "backups": [f for f in os.listdir(MEMORY_DIR) if f.endswith(".bak")] if os.path.isdir(MEMORY_DIR) else [],
    }
    print(json.dumps(info, ensure_ascii=False, indent=1))
    return info


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--extract", action="store_true")
    ap.add_argument("--profile", action="store_true")
    ap.add_argument("--consolidate", action="store_true")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()
    if args.extract:
        print(json.dumps(extract_memories(manual=True), ensure_ascii=False))
    elif args.profile:
        print(json.dumps(profile_members(manual=True), ensure_ascii=False))
    elif args.consolidate:
        print(json.dumps(consolidate_memories(), ensure_ascii=False))
    elif args.status:
        status()
    else:
        ap.print_help()
