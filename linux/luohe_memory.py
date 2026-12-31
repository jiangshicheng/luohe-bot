#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""洛河大王八 · 记忆抽取模块 + 群成员定期画像（v3）

两件事（设计见 luohe-watch-architecture 第 3 页）：
  1. 记忆抽取器 extract_memories()：每 20 条新消息 / 每 30 分钟（或手动 --extract）
     输入最近 20 条 messages.jsonl + 新增 group_raw 原文 + 旧版 project.md / group_2027.md
     调 mcode exec --effort low 输出 JSON 补丁 → 去重 / 冲突标「待确认」→ .bak → 写回 auto 区
  2. 群成员画像器 profile_members()：每群每日 23:00 后一次（或手动 --profile [--group 群]）
     遍历本群成员 roster，已建档成员只跑当日有新发言的人；输出八字段成员卡（含偏好/性格/特长），整段替换 ### 名称 段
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
GROUPS_REGISTRY_FILE = os.path.join(MEMORY_DIR, "groups.json")
OTHER_GROUPS_CTX_CAP = 2500
PROFILE_HISTORY_LIMIT = 40
BOT_SENDER_NAMES = {"洛河大王八", "洛书", "河图"}
MEMBER_CARD_FIELDS = ("角色", "分工", "关注点", "偏好", "性格", "特长", "近况", "上次更新日")
MEMBER_CARD_FIELD_MAX = 110      # 单字段正文字符上限
MEMBER_CARD_MAX = 1800           # 整卡字符上限（8 字段后放宽，旧卡仍可读）
MEMBER_CARD_USAGE = "仅用于调整称呼、语气、详略和夸点，不要复述卡片内容或当成事实断言"


# ---------- 多群配置与路径（焦点群沿用旧文件，其他群按 slug 独立） ----------

def _slugify(s):
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "", s or "")
    s = s.strip("-_")
    return s[:24] or "group"


def _load_registry():
    reg = _load_state(GROUPS_REGISTRY_FILE)
    if not isinstance(reg, dict):
        reg = {}
    if not isinstance(reg.get("groups"), dict):
        reg["groups"] = {}
    return reg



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


def _runtime_group_profiles():
    """运行时群配置：优先读 daemon.GROUP_PROFILES（真实群名只在运行期配置里），失败回退环境变量。"""
    try:
        import luohe_daemon as dm
        focus = (getattr(dm, "FOCUS_GROUP", "") or "").strip()
        profiles = getattr(dm, "GROUP_PROFILES", None)
        enabled = getattr(dm, "ENABLED_GROUPS", None)
        if isinstance(profiles, dict) and profiles:
            names = [g for g in profiles if g in enabled] if enabled else list(profiles.keys())
            if focus and focus in profiles and focus not in names:
                names.insert(0, focus)
            out = {}
            for g in names:
                if g not in profiles:
                    continue
                p = profiles.get(g) or {}
                aliases = [str(a).strip() for a in (p.get("aliases") or [g]) if str(a).strip()]
                out[g] = {"short": str(p.get("short") or ""), "aliases": aliases or [g]}
            if focus and focus not in out:
                out = {focus: {"short": "", "aliases": [focus]}, **out}
            if out:
                return (focus or next(iter(out))), out
    except Exception:
        pass
    focus = (os.environ.get("LUOHE_FOCUS_GROUP") or "项目群").strip()
    out = {focus: {"short": "项目群", "aliases": [focus]}}
    other = (os.environ.get("LUOHE_KUAKUA_GROUP") or "").strip()
    if other and other != focus:
        out[other] = {"short": "", "aliases": [other]}
    return focus, out


def _group_configs():
    focus, raw_groups = _runtime_group_profiles()
    reg = _load_registry()
    if not focus:
        focus = next(iter(raw_groups), "")
    if not reg.get("legacy_focus") and focus:
        reg["legacy_focus"] = focus
    legacy_focus = reg.get("legacy_focus") or focus
    reg_groups = reg["groups"]
    ordered = []
    if focus:
        ordered.append(focus)
    for g in raw_groups:
        if g and g not in ordered:
            ordered.append(g)
    used = set()
    for g, e in reg_groups.items():
        if g not in ordered and isinstance(e, dict) and e.get("slug"):
            used.add(e["slug"])
    cfgs = []
    for g in ordered:
        p = raw_groups.get(g) or {}
        entry = reg_groups.get(g) if isinstance(reg_groups.get(g), dict) else {}
        slug = str(entry.get("slug") or "").strip()
        if not slug:
            cand = _slugify(p.get("short") or g)
            slug = cand
            n = 2
            while slug in used:
                slug = "%s_%d" % (cand, n)
                n += 1
            entry = dict(entry)
            entry["slug"] = slug
            reg_groups[g] = entry
        if slug in used:
            cand = slug
            n = 2
            while slug in used:
                slug = "%s_%d" % (cand, n)
                n += 1
            entry = dict(entry)
            entry["slug"] = slug
            reg_groups[g] = entry
        used.add(slug)
        aliases = [str(a).strip() for a in (p.get("aliases") or []) if str(a).strip()]
        if g not in aliases:
            aliases = [g] + aliases
        cfgs.append({
            "group": g,
            "slug": slug,
            "short": str(p.get("short") or ""),
            "aliases": aliases,
            "focus": bool(focus and g == focus),
            "legacy": bool(focus and g == focus and legacy_focus == g),
        })
    new_reg = {"legacy_focus": legacy_focus, "groups": reg_groups}
    if new_reg != _load_registry():
        try:
            with memory_lock():
                tmp = GROUPS_REGISTRY_FILE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(new_reg, f, ensure_ascii=False, indent=1)
                os.replace(tmp, GROUPS_REGISTRY_FILE)
        except Exception:
            pass
    return cfgs


def _resolve_group_cfg(group=None):
    cfgs = _group_configs()
    if not cfgs:
        return None
    if not group:
        for c in cfgs:
            if c["focus"]:
                return c
        return cfgs[0]
    g = str(group).strip()
    for c in cfgs:
        if g == c["group"] or g == c["slug"] or (c["short"] and g == c["short"]):
            return c
        if g in c["aliases"]:
            return c
    return None


def _group_paths(cfg):
    if cfg.get("legacy"):
        return {
            "group_md": GROUP_MEMORY,
            "members_md": MEMBERS_MEMORY,
            "extract_state": EXTRACT_STATE_FILE,
            "profile_state": PROFILE_STATE_FILE,
        }
    slug = cfg.get("slug") or _slugify(cfg.get("group") or "group")
    return {
        "group_md": os.path.join(MEMORY_DIR, "group_%s.md" % slug),
        "members_md": os.path.join(MEMORY_DIR, "members_%s.md" % slug),
        "extract_state": os.path.join(MEMORY_DIR, ".extract_state_%s.json" % slug),
        "profile_state": os.path.join(MEMORY_DIR, ".profile_state_%s.json" % slug),
    }


def _title_matches(title, cfg):
    t = (title or "").strip()
    if not t or not cfg:
        return False
    g = (cfg.get("group") or "").strip()
    if g and (t == g or g in t):
        return True
    if not cfg.get("focus"):
        for a in cfg.get("aliases") or []:
            if a and (t == a or (len(a) >= 4 and a in t)):
                return True
    return False


def _ensure_group_card(path, group):
    if os.path.exists(path):
        return False
    os.makedirs(os.path.dirname(path) or MEMORY_DIR, exist_ok=True)
    text = ("# 群档案：%s\n\n"
            "> 长期记忆（自动生成）。人工区可改；末尾 auto 区由助手自动追加。\n\n"
            "## 群概况\n- 群名：%s\n\n%s\n%s\n" % (group, group, AUTO_START, AUTO_END))
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return True


def _ensure_members_file(path, group):
    if os.path.exists(path):
        return False
    os.makedirs(os.path.dirname(path) or MEMORY_DIR, exist_ok=True)
    text = ("# 群成员卡：%s\n\n"
            "> 每个成员一个 `### 昵称` 小节。人工维护区可改；自动提取的新信息会追加到对应成员小节下，新成员会自动新建小节。\n\n"
            "%s\n%s\n" % (group, AUTO_START, AUTO_END))
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return True


def _read_text_capped(path, cap=4000):
    text = _read(path).strip()
    if len(text) <= cap:
        return text
    head = int(cap * 0.6)
    tail = cap - head
    return text[:head].rstrip() + "\n…（中间略）…\n" + text[-tail:].lstrip()


def _member_card_in_text(text, name):
    name = (name or "").strip()
    if not name:
        return ""
    lines = (text or "").splitlines()
    hit = None
    for i, ln in enumerate(lines):
        if ln.startswith("### "):
            title = ln[4:].strip()
            if title == name or (title and (title in name or name in title)):
                hit = i
                break
    if hit is None:
        return ""
    out = [lines[hit]]
    for ln in lines[hit + 1:]:
        if ln.startswith("### ") or ln.strip().startswith("<!-- auto:"):
            break
        out.append(ln)
    return "\n".join(out).strip()


def group_context_parts(group, sender=None, card_cap=GROUP_CAP, member_cap=1200):
    """读取某个群的档案/成员名单/当前说话人成员卡，供回复上下文注入；缺失时返回空，不回退读别的群。"""
    cfg = _resolve_group_cfg(group)
    if not cfg:
        return []
    paths = _group_paths(cfg)
    parts = []
    card = _read_text_capped(paths["group_md"], card_cap)
    if card:
        parts.append("【群档案】\n" + card)
    names = _roster(paths["members_md"])
    if names:
        parts.append("【群成员名单】\n" + "、".join(names[:80]))
    if sender:
        mcard = _member_card_in_text(_read_text_capped(paths["members_md"], 12000), sender)
        if mcard:
            if len(mcard) > member_cap:
                mcard = mcard[:member_cap - 1] + "…"
            parts.append("【当前说话人成员卡】（%s）\n" % MEMBER_CARD_USAGE + mcard)
    return parts


def other_groups_context(cap=OTHER_GROUPS_CTX_CAP):
    """非焦点群记忆的简要汇总（私聊查各群/成员画像时用），总量受 cap 限制。"""
    blocks = []
    for cfg in _group_configs():
        if cfg.get("focus"):
            continue
        paths = _group_paths(cfg)
        card = _read_text_capped(paths["group_md"], 1600)
        members = _read_text_capped(paths["members_md"], 1600)
        sub = []
        if card:
            sub.append("【群档案：%s】\n%s" % (cfg["group"], card))
        if members:
            sub.append("【群成员卡：%s】\n%s" % (cfg["group"], members))
        if sub:
            blocks.append("\n".join(sub))
    if not blocks:
        return ""
    text = "\n\n".join(blocks)
    if len(text) > cap:
        text = text[:cap - 1] + "…"
    return "【其他群记忆】（成员卡%s）\n" % MEMBER_CARD_USAGE + text


def _relevant_messages(group=None, cfg=None):
    """按群取相关消息：只有旧的 legacy 焦点群沿用「私聊 + 焦点群」；其他群（含迁移后的新焦点群）只取本群消息。"""
    cfg = cfg or _resolve_group_cfg(group)
    if not cfg:
        return []
    out = []
    include_private = bool(cfg.get("focus") and cfg.get("legacy"))
    for r in _read_jsonl(MSG_FILE):
        if r.get("chat_type") == "private":
            if include_private:
                out.append(r)
            continue
        if _title_matches(r.get("title"), cfg):
            out.append(r)
    return out


def _raw_rows_for(cfg, raw_all=None):
    if not cfg:
        return []
    if raw_all is None:
        raw_all = _read_jsonl(GROUP_RAW_FILE)
    out = []
    for r in raw_all:
        g = (r.get("group") or "").strip()
        if not g:
            if cfg.get("focus"):
                out.append(r)
            continue
        if g == cfg.get("group") or g in (cfg.get("aliases") or []):
            out.append(r)
        elif cfg.get("focus") and (cfg.get("group") or "") in g:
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

def log_group_raw(units, group=None):
    """watcher 每次 OCR 到群聊新消息时调用：追加到 group_raw.jsonl（按群内最近 40 条去重）。"""
    if not units:
        return 0
    cfg = _resolve_group_cfg(group)
    gname = cfg["group"] if cfg else (str(group).strip() if group else "")
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with memory_lock():
        all_rows = _read_jsonl(GROUP_RAW_FILE)
        recent = _raw_rows_for(cfg, all_rows)[-40:] if cfg else all_rows[-40:]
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
            add.append({"time": now, "sender": sender, "text": text, "group": gname})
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


def _extract_focus_legacy(cfg, manual=False):
    """焦点群（沿用旧 project.md / group_2027.md / 旧状态）抽取一次。"""
    relevant = _relevant_messages(cfg=cfg)
    n_msg = len(relevant)
    raw_all = _read_jsonl(GROUP_RAW_FILE)
    focus_raw = _raw_rows_for(cfg, raw_all)
    n_raw = len(focus_raw)
    ex = _load_state(EXTRACT_STATE_FILE)
    msgs = relevant[-EXTRACT_INPUT_LIMIT:]
    start_raw = int(ex.get("raw_line") or 0)
    if manual and start_raw >= len(focus_raw):
        raw_new = focus_raw[-EXTRACT_INPUT_LIMIT:]
    else:
        raw_new = focus_raw[start_raw:][-EXTRACT_RAW_LIMIT:]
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


def _group_extract_prompt(cfg, grp, msgs):
    lines = [
        "你是微信群聊记忆抽取器。只输出一个 JSON 对象，不要任何解释或代码块标记。",
        "",
        "【任务】从下面新消息里抽取值得长期记住的群事实，更新群「%s」的群档案。" % cfg["group"],
        "只抽：群主题与常见话题、群规则/约定、活动与打卡安排、关键决定、时间点、成员动态（谁在做什么）、待办/承诺变化。",
        "不抽：寒暄、表情、重复信息、助手已回过的客套话、单次知识问答的具体答案（除非沉淀为长期约定或结论）。",
        "",
        "【规则】",
        "1. 每条 text ≤60 字，第三人称陈述句，写清谁/什么时候/做了什么。",
        "2. 与旧群档案已有内容重复的不要输出。",
        "3. 与旧群档案矛盾的新信息不要覆盖：放 conflicts，reason 写清与旧档案哪句冲突（会被标「待确认」）。",
        "4. 不确定的不要编造；confidence 用 high/medium/low。",
        "5. 输出格式：",
        '{"group_updates":[{"text":"...","time":"MM-DD HH:MM","confidence":"high"}],'
        ' "conflicts":[{"target":"group","text":"...","reason":"...","time":"MM-DD HH:MM"}]}',
        "没有就给空数组。",
        "",
        "【现有群档案】",
        grp or "(空)",
        "",
        "【新消息 · 本群最近 %d 条（含助手回复）】" % len(msgs),
    ]
    if not msgs:
        lines.append("(无)")
    for r in msgs:
        ts = _fmt_ts(r.get("time"))
        sender = r.get("sender") or "群友"
        txt = r.get("text") or ""
        rep = (r.get("reply") or "").strip()
        if r.get("replied") and rep:
            lines.append("[%s] %s: %s → 助手回: %s" % (ts, sender, txt, rep))
        else:
            lines.append("[%s] %s: %s (%s)" % (ts, sender, txt, r.get("note") or "未回"))
    return "\n".join(lines)


def _extract_group(cfg, manual=False):
    """非焦点群抽取：按群独立文件/状态，首次触发即有 1 条就建卡，积压按每批 20 条排空。"""
    paths = _group_paths(cfg)
    state_path = paths["extract_state"]
    _ensure_group_card(paths["group_md"], cfg["group"])
    relevant = _relevant_messages(cfg=cfg)
    ex = _load_state(state_path)
    cursor = int(ex.get("msg_line") or 0)
    if cursor > len(relevant):
        cursor = 0
    pending = relevant[cursor:]
    reextract = False
    if pending:
        batch = pending[:EXTRACT_INPUT_LIMIT]
    elif manual and relevant:
        batch = relevant[-EXTRACT_INPUT_LIMIT:]
        reextract = True
    else:
        log("extract[%s]: 无可抽取消息，跳过" % cfg["group"])
        return {"ok": False, "reason": "no_data", "target": cfg["group"]}
    grp = _read(paths["group_md"])
    prompt = _group_extract_prompt(cfg, grp, batch)
    t0 = time.time()
    out = call_mcode(prompt)
    dt = time.time() - t0
    data = parse_json_obj(out)
    if not isinstance(data, dict):
        log("extract[%s]: LLM 输出无法解析（%.1fs）：%r" % (cfg["group"], dt, (out or "")[:160]))
        with memory_lock():
            ex = _load_state(state_path)
            ex["last_fail_ts"] = time.time()
            _save_state(state_path, ex)
        return {"ok": False, "reason": "bad_output", "target": cfg["group"], "sec": round(dt, 1)}
    with memory_lock():
        _ensure_group_card(paths["group_md"], cfg["group"])
        grp_now = _read(paths["group_md"])
        res = _apply_updates("", grp_now, data)
        if res["group_bullets"]:
            _write_with_bak(paths["group_md"], res["group_text"])
        new_cursor = len(relevant) if reextract else cursor + len(batch)
        ex = _load_state(state_path)
        ex.update({
            "msg_line": new_cursor,
            "raw_line": len(_raw_rows_for(cfg)),
            "draining": bool(new_cursor < len(relevant)),
            "last_run_ts": time.time(),
            "last_run": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "last_added_project": 0,
            "last_added_group": res["grp_added"],
            "last_conflicts": res["conflicts"],
        })
        ex.pop("last_fail_ts", None)
        _save_state(state_path, ex)
    log("extract[%s]: +%d group, %d conflicts, %d dup, %d invalid (%.1fs)"
        % (cfg["group"], res["grp_added"], res["conflicts"], res["dup"], res["invalid"], dt))
    return {"ok": True, "target": cfg["group"], "project": 0, "group": res["grp_added"],
            "conflicts": res["conflicts"], "dup": res["dup"], "sec": round(dt, 1)}


def extract_memories(manual=False, group=None):
    """记忆抽取一次。group 为 None 时跑焦点群；其他群按群独立抽取。返回 summary dict。"""
    cfg = _resolve_group_cfg(group)
    if cfg is None:
        log("extract: 未知群 %r" % (group,))
        return {"ok": False, "reason": "unknown_group"}
    if cfg.get("legacy"):
        return _extract_focus_legacy(cfg, manual=manual)
    return _extract_group(cfg, manual=manual)


# ---------- 群成员画像器 ----------

def _roster(path=None):
    text = _read(path or MEMBERS_MEMORY)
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


def replace_member_section(text, name, card_body, create=False):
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
    if replaced:
        return res
    if not create:
        return text
    section = "### " + name + "\n" + (card_body or "").rstrip() + "\n"
    if AUTO_START in text:
        idx = text.find(AUTO_START)
        before = text[:idx].rstrip()
        after = text[idx:]
        prefix = (before + "\n\n") if before else ""
        res = prefix + section + "\n" + after
    else:
        base = text.rstrip()
        res = (base + "\n\n" if base else "") + section
    if not res.endswith("\n"):
        res += "\n"
    return res


_CARD_FIELD_RE = re.compile(r"^-\s*([^：:]{1,8})[：:]\s*(.*)$")


def _sanitize_card(card, today, name):
    order, fields, extras = [], {}, []
    for raw in (card or "").splitlines():
        s = raw.rstrip()
        if not s.strip() or s.startswith("### "):
            continue
        if not s.lstrip().startswith("- "):
            s = "- " + s.lstrip()
        m = _CARD_FIELD_RE.match(s)
        label = m.group(1).strip() if m else ""
        if m and label in MEMBER_CARD_FIELDS:
            val = m.group(2).strip()
            if len(val) > MEMBER_CARD_FIELD_MAX:
                val = val[:MEMBER_CARD_FIELD_MAX - 1].rstrip() + "…"
            if label not in fields:
                order.append(label)
            fields[label] = val
        else:
            extras.append(s)
    if not order and not extras:
        return ""
    for k in ("偏好", "性格", "特长"):
        if k in fields and not fields[k]:
            fields[k] = "未体现"
    if "上次更新日" not in fields:
        order.append("上次更新日")
        fields["上次更新日"] = today
    lines = ["- %s：%s" % (k, fields[k]) for k in order]
    lines.extend(extras)
    body = "\n".join(lines)
    if len(body) > MEMBER_CARD_MAX:
        base = "\n".join("- %s：%s" % (k, fields[k]) for k in order)
        room = MEMBER_CARD_MAX - len(base)
        if room < 20:
            return ""
        kept, used = [], 0
        for ex in extras:
            if used + len(ex) + 1 > room:
                break
            kept.append(ex)
            used += len(ex) + 1
        body = "\n".join([base] + kept) if kept else base
    return body


def _member_card_rules(scope, today):
    return [
        "1. 只写发言里能证实的事实和可观察到的沟通表现；不臆测、不贴人格标签、不编造没说过的事。",
        "2. 八个字段：角色 / 分工 / 关注点 / 偏好 / 性格 / 特长 / 近况 / 上次更新日。旧卡里仍然有效的信息保留，新事实合并或替换过期信息。",
        "3. 偏好：发言里表现出的偏好（希望被怎么称呼、回复风格/详略、口味、作息、喜欢被夸的点等），写成能指导回复的短句。",
        "4. 性格：只写发言里能观察到的沟通风格（如说话直接、爱开玩笑、常用语气词），并用括号附简短依据（如「据 12-31 发言」）；不贴标签、不猜测动机；证据不足写「未体现」。",
        "5. 特长：发言中展示过的技能、经验或擅长的事；证据不足写「未体现」。",
        "6. 偏好/性格/特长供回复时调整称呼、语气、详略和夸点，不要写成对群友的评判。",
        "7. 旧卡中已有的字段，%s没有新证据时必须原样保留旧值，不得清空也不得写成「未体现」；只有旧卡本来没有该字段时，才按发言归纳并填写，确实没有证据写「未体现」。" % scope,
        "8. 每个字段写一句话、不超过 80 字；整张卡不超过 900 字。",
        "9. card 字段输出完整成员卡正文：markdown 无序列表（每行以「- 」开头），不要 ### 标题，不要别的段落。",
        "10. 近况写%s说过/做过的事（有日期带上）；上次更新日写 %s。" % (scope, today),
        '11. %s没有产生任何可补充或修正的信息（包括偏好/性格/特长线索）就返回 {"skip": true}。' % scope,
        '12. 输出格式：{"card":"- 角色：...\\n- 分工：...\\n- 关注点：...\\n- 偏好：...\\n- 性格：...\\n- 特长：...\\n- 近况：...\\n- 上次更新日：%s","new_facts":["..."]}' % today,
    ]


def _profile_prompt(name, card, rows, today):
    lines = [
        "你是梅花拳元旦视频项目的群成员画像器。只输出一个 JSON 对象，不要解释或代码块标记。",
        "",
        "【任务】根据旧成员卡和 %s 今日（%s）在微信群的发言，更新这个成员的画像卡。" % (name, today),
        "",
        "【规则】",
    ]
    lines.extend(_member_card_rules("今日发言", today))
    lines += [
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


def _profile_focus_legacy(cfg, manual=False):
    """焦点群成员画像（旧行为：只读当日 group_raw + 既有 roster）。"""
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


def _group_profile_prompt(cfg, name, card, rows, today, scope):
    lines = [
        "你是微信群成员画像器。只输出一个 JSON 对象，不要解释或代码块标记。",
        "",
        "【任务】根据旧成员卡和 %s 在「%s」%s的发言，更新这个成员的画像卡。" % (name, cfg["group"], scope),
        "",
        "【规则】",
    ]
    lines.extend(_member_card_rules(scope, today))
    lines += [
        "",
        "【旧成员卡】",
        card or "### " + name + "\n(暂无)",
        "",
        "【%s %s群聊发言】" % (name, scope),
    ]
    for r in rows:
        lines.append("[%s] %s" % (_fmt_ts(r.get("time")), r.get("text") or ""))
    return "\n".join(lines)


def _profile_group(cfg, manual=False):
    """非焦点群成员画像：优先当日 group_raw、无则回退当日消息；没有卡片的成员按近期历史首次建档。"""
    now = datetime.datetime.now()
    today = now.strftime("%Y-%m-%d")
    paths = _group_paths(cfg)
    state_path = paths["profile_state"]
    members_path = paths["members_md"]
    raw_rows = _raw_rows_for(cfg)
    msg_rows = _relevant_messages(cfg=cfg)
    today_raw = [r for r in raw_rows if (r.get("time") or "").startswith(today)]
    if today_raw:
        today_rows = today_raw
    else:
        today_rows = [{"time": r.get("time"), "sender": r.get("sender") or "", "text": r.get("text") or ""}
                      for r in msg_rows if (r.get("time") or "").startswith(today)]
    all_rows = msg_rows if msg_rows else raw_rows
    vp = _load_state(state_path)
    vp.setdefault("members", {})
    if not today_rows and not all_rows:
        log("profile[%s]: 无可用消息，跳过" % cfg["group"])
        vp.update({"last_date": today, "last_run": now.strftime("%Y-%m-%d %H:%M:%S")})
        with memory_lock():
            _save_state(state_path, vp)
        return {"ok": True, "target": cfg["group"], "updated": 0, "skipped": 0, "failed": 0,
                "reason": "no_today_messages"}
    _ensure_members_file(members_path, cfg["group"])
    text = _read(members_path)
    names = _roster(members_path)

    def _add_sender(s):
        s = (s or "").strip()
        if not s or len(s) > 24 or s in BOT_SENDER_NAMES:
            return
        if s not in names:
            names.append(s)

    for r in today_rows:
        _add_sender(r.get("sender"))
    for r in all_rows:
        _add_sender(r.get("sender"))
    updated, skipped, failed = [], [], []
    for name in names:
        section = _member_section(text, name)
        mrows_today = [r for r in today_rows if _sender_match(name, r.get("sender") or "")]
        if section:
            mrows = mrows_today
            scope = "今日（%s）" % today
        else:
            hist = [r for r in all_rows if _sender_match(name, r.get("sender") or "")]
            mrows = hist[-PROFILE_HISTORY_LIMIT:]
            scope = "近期"
        if not mrows:
            continue
        out = call_mcode(_group_profile_prompt(cfg, name, section, mrows, today, scope))
        data = parse_json_obj(out)
        if not isinstance(data, dict):
            failed.append(name)
            log("profile[%s]: %s 输出无法解析" % (cfg["group"], name))
            continue
        if data.get("skip"):
            skipped.append(name)
            log("profile[%s]: %s skip（无新信息）" % (cfg["group"], name))
            continue
        body = _sanitize_card(str(data.get("card") or ""), today, name)
        if not body:
            skipped.append(name)
            log("profile[%s]: %s card 为空/超长，跳过" % (cfg["group"], name))
            continue
        new_text = replace_member_section(text, name, body, create=True)
        if new_text != text:
            text = new_text
            updated.append(name)
            log("profile[%s]: %s %s（%d 条发言）" % (cfg["group"], name, "更新" if section else "新建", len(mrows)))
    if updated:
        with memory_lock():
            _write_with_bak(members_path, text)
    vp["members"].update({n: today for n in (updated + skipped)})
    vp["last_run"] = now.strftime("%Y-%m-%d %H:%M:%S")
    if not failed:
        vp["last_date"] = today
        vp.pop("last_fail_ts", None)
    else:
        vp["last_fail_ts"] = time.time()
    with memory_lock():
        _save_state(state_path, vp)
    log("profile[%s]: updated=%s skipped=%s failed=%s" % (cfg["group"], updated, skipped, failed))
    return {"ok": not failed, "target": cfg["group"], "updated": len(updated), "skipped": len(skipped),
            "failed": len(failed), "names": updated}


def profile_members(manual=False, group=None):
    """群成员画像一次。group 为 None 时跑焦点群（旧行为）。返回 summary。"""
    cfg = _resolve_group_cfg(group)
    if cfg is None:
        return {"ok": False, "reason": "unknown_group"}
    if cfg.get("legacy"):
        return _profile_focus_legacy(cfg, manual=manual)
    return _profile_group(cfg, manual=manual)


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


def _consolidate_prompt(kind, history_body, merged_lines, max_chars, group=None, card_name=None):
    legacy_like = (group is None or group.get("legacy"))
    if kind == "project":
        title = "项目卡 project.md"
        intro = "你是梅花拳元旦视频项目的记忆卡维护器。只输出一个 JSON 对象，不要任何解释或代码块标记。"
    elif legacy_like:
        title = "群档案 group_2027.md"
        intro = "你是梅花拳元旦视频项目的记忆卡维护器。只输出一个 JSON 对象，不要任何解释或代码块标记。"
    else:
        title = "群档案 %s" % (card_name or ("group_%s.md" % (group.get("slug") or "group")))
        intro = "你是微信群记忆卡维护器。只输出一个 JSON 对象，不要任何解释或代码块标记。"
    lines = [
        intro,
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


def consolidate_card(path, kind, now=None, group=None, card_name=None):
    """对一张卡做一次 auto 区滚动归并。返回 summary dict。"""
    now = now or datetime.datetime.now()
    text = _read(path)
    plan = _plan_consolidate(text, kind, now=now)
    if not plan:
        return {"ok": True, "changed": False, "reason": "nothing_to_merge"}
    prompt = _consolidate_prompt(kind, plan["history_body"], plan["merged_lines"], HISTORY_MAX_CHARS,
                                 group=group, card_name=card_name)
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


def _consolidate_targets(cfgs):
    out = []
    for cfg in cfgs:
        paths = _group_paths(cfg)
        if cfg.get("focus"):
            out.append(("project", PROJECT_MEMORY, None, None))
        out.append(("group", paths["group_md"], cfg,
                    "group_2027.md" if cfg.get("legacy") else os.path.basename(paths["group_md"])))
    return out


def consolidate_memories(now=None, group=None):
    """检查并归并所有群档案（焦点群另含 project.md）的 auto 区。返回 summary dict。"""
    now = now or datetime.datetime.now()
    ts_now = now.timestamp()
    results = {}
    any_fail = False
    changed = False
    cfgs = _group_configs()
    if group:
        cfg = _resolve_group_cfg(group)
        if cfg is None:
            return {"ok": False, "changed": False, "results": {}, "reason": "unknown_group"}
        targets = [t for t in _consolidate_targets(cfgs)
                   if t[2] is not None and t[2]["group"] == cfg["group"]]
    else:
        targets = _consolidate_targets(cfgs)
    for kind, path, cfg, card_name in targets:
        if kind == "group" and cfg is not None:
            key = "group" if cfg.get("legacy") else "group:" + (cfg.get("slug") or cfg["group"])
        else:
            key = kind
        try:
            r = consolidate_card(path, kind, now=now, group=cfg, card_name=card_name)
        except Exception as e:  # noqa: BLE001
            log("consolidate[%s] crash: %r" % (key, e))
            r = {"ok": False, "changed": False, "reason": "crash"}
        results[key] = r
        if not r.get("ok"):
            any_fail = True
        if r.get("changed"):
            changed = True
            log("consolidate[%s]: 归并 %d 条旧记录 → 摘要 %d 字（%s）"
                % (key, r.get("merged", 0), r.get("summary_chars", 0), r.get("range", "")))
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
    """首次运行：把焦点群 extract 状态基线设成当前行数，避免刚上线就对旧消息跑一次。"""
    cfg = _resolve_group_cfg()
    if not cfg or not cfg.get("legacy") or os.path.exists(EXTRACT_STATE_FILE):
        return
    with memory_lock():
        if os.path.exists(EXTRACT_STATE_FILE):
            return
        _save_state(EXTRACT_STATE_FILE, {
            "msg_line": len(_relevant_messages(cfg=cfg)),
            "raw_line": len(_raw_rows_for(cfg)),
            "last_run_ts": time.time(),
            "last_run": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "baseline": True,
        })


def _group_has_rows(cfg):
    if _raw_rows_for(cfg):
        return True
    return bool(_relevant_messages(cfg=cfg))


def _due_jobs(now=None):
    now = now or datetime.datetime.now()
    cfgs = _group_configs()
    focus_cfg = next((c for c in cfgs if c["focus"]), None)
    if focus_cfg and focus_cfg.get("legacy"):
        _ensure_baseline()
    jobs = []
    ts = time.time()
    for cfg in cfgs:
        paths = _group_paths(cfg)
        state_path = paths["extract_state"]
        ex = _load_state(state_path)
        if ts - float(ex.get("last_fail_ts") or 0) < FAIL_BACKOFF_SEC:
            continue
        n_msg = len(_relevant_messages(cfg=cfg))
        if cfg.get("legacy"):
            raw_group = _raw_rows_for(cfg)
            new_msg = max(0, n_msg - int(ex.get("msg_line") or 0))
            new_raw = max(0, len(raw_group) - int(ex.get("raw_line") or 0))
            new_total = new_msg + new_raw
            if new_total > 0:
                if new_total >= EXTRACT_MSG_BATCH:
                    jobs.append(("extract", cfg["group"]))
                elif ts - float(ex.get("last_run_ts") or 0) >= EXTRACT_INTERVAL_SEC:
                    jobs.append(("extract", cfg["group"]))
        else:
            cursor = int(ex.get("msg_line") or 0)
            if cursor > n_msg:
                cursor = 0
            new_msg = n_msg - cursor
            if new_msg <= 0:
                continue
            if not os.path.exists(state_path):
                jobs.append(("extract", cfg["group"]))
            elif (ex.get("draining") or new_msg >= EXTRACT_MSG_BATCH
                  or ts - float(ex.get("last_run_ts") or 0) >= EXTRACT_INTERVAL_SEC):
                jobs.append(("extract", cfg["group"]))
    today = now.strftime("%Y-%m-%d")
    for cfg in cfgs:
        paths = _group_paths(cfg)
        vp = _load_state(paths["profile_state"])
        if ts - float(vp.get("last_fail_ts") or 0) < FAIL_BACKOFF_SEC:
            continue
        if vp.get("last_date") == today:
            continue
        if cfg.get("legacy"):
            if now.hour >= PROFILE_HOUR:
                jobs.append(("profile", cfg["group"]))
        else:
            members_exists = os.path.exists(paths["members_md"])
            if now.hour >= PROFILE_HOUR or (not members_exists and _group_has_rows(cfg)):
                jobs.append(("profile", cfg["group"]))
    cs = _load_state(CONSOLIDATE_STATE_FILE)
    ts_now = now.timestamp()
    if (ts_now - float(cs.get("last_fail_ts") or 0) >= FAIL_BACKOFF_SEC
            and ts_now - float(cs.get("last_run_ts") or 0) >= CONSOLIDATE_COOLDOWN_SEC):
        need = False
        for kind, path, cfg, card_name in _consolidate_targets(cfgs):
            try:
                if _plan_consolidate(_read(path), kind, now=now):
                    need = True
                    break
            except Exception:  # noqa: BLE001
                pass
        if need:
            jobs.append(("consolidate", None))
    return jobs


def _run_jobs(jobs):
    for j in jobs:
        name, group = (j[0], j[1]) if isinstance(j, (tuple, list)) else (j, None)
        try:
            if name == "extract":
                extract_memories(group=group)
            elif name == "profile":
                profile_members(group=group)
            elif name == "consolidate":
                consolidate_memories(group=group)
        except Exception as e:  # noqa: BLE001
            log("%s crash: %r" % (name, e))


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
    groups = {}
    for cfg in _group_configs():
        paths = _group_paths(cfg)
        groups[cfg["group"]] = {
            "slug": cfg["slug"],
            "short": cfg["short"],
            "focus": cfg["focus"],
            "legacy": cfg["legacy"],
            "group_md": os.path.basename(paths["group_md"]),
            "members_md": os.path.basename(paths["members_md"]),
            "extract_state": _load_state(paths["extract_state"]),
            "profile_state": _load_state(paths["profile_state"]),
        }
    info = {
        "base_dir": DATA_DIR,
        "messages_lines": _line_count(MSG_FILE),
        "group_raw_lines": _line_count(GROUP_RAW_FILE),
        "extract_state": ex,
        "profile_state": vp,
        "consolidate_state": _load_state(CONSOLIDATE_STATE_FILE),
        "groups": groups,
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
    ap.add_argument("--group", default=None, help="群名或 slug（默认焦点群）")
    args = ap.parse_args()
    if args.extract:
        print(json.dumps(extract_memories(manual=True, group=args.group), ensure_ascii=False))
    elif args.profile:
        print(json.dumps(profile_members(manual=True, group=args.group), ensure_ascii=False))
    elif args.consolidate:
        print(json.dumps(consolidate_memories(group=args.group), ensure_ascii=False))
    elif args.status:
        status()
    else:
        ap.print_help()
