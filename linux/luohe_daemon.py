#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""洛河大王八 · 云端 Linux 版值守（方案 A：自建 Linux 操控层 + mcode 当大脑）

链路：D-Bus 监听微信 Linux 通知 -> 解析新消息 -> 判定要不要回 -> mcode exec 生成一条回复
      -> linux_send 用 xdotool 粘贴发送。
值守对象通过环境变量配置（LUOHE_FOCUS_GROUP / LUOHE_KUAKUA_GROUP / LUOHE_PRIVATE_FOCUS）。
与 macOS 版的差异：
  - 读消息：macOS 通知数据库 -> D-Bus org.freedesktop.Notifications.Notify（dbus-monitor 抓）
  - 操作：cua-driver -> linux_cu.py（scrot + tesseract + xdotool + xclip）
  - 大脑：mcode exec（MiniMax Code CLI；模型可用 MCODE_MODEL 覆盖）
  - MVP 暂不做：mcode 动手任务路由 / 记忆自动更新 / 引用消息读取

用法：
  python3 luohe_daemon.py                      # 常驻值守
  python3 luohe_daemon.py --dump 10            # 10 秒内把所有系统通知打印出来（调试）
  python3 luohe_daemon.py --reply 联系人 "测试"  # 不走微信，只看 mcode 会回什么
"""
import datetime
import hashlib
import json
import os
import re
import queue
import subprocess
import threading
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
DATA_DIR = os.environ.get("LUOHE_DATA_DIR") or BASE_DIR
import linux_cu as cu          # noqa: E402
import linux_send              # noqa: E402
import luohe_trace as trace    # noqa: E402
try:
    import luohe_rag           # noqa: E402  （梅花拳典籍 RAG，懒加载，缺失不影响启动）
except Exception:              # noqa: BLE001
    luohe_rag = None

MEMORY_DIR = os.path.join(DATA_DIR, "memory")
PROJECT_MEMORY = os.path.join(MEMORY_DIR, "project.md")
GROUP_MEMORY = os.path.join(MEMORY_DIR, "group_2027.md")
MEMBERS_MEMORY = os.path.join(MEMORY_DIR, "members.md")
MSG_FILE = os.path.join(DATA_DIR, "messages.jsonl")
SEEN_FILE = os.path.join(DATA_DIR, "seen.json")
LOG_FILE = os.path.join(DATA_DIR, "daemon.log")

FOCUS_GROUP = os.environ.get("LUOHE_FOCUS_GROUP", "项目群")
KUAKUA_GROUP = os.environ.get("LUOHE_KUAKUA_GROUP", "夸夸群")
PRIVATE_FOCUS = os.environ.get("LUOHE_PRIVATE_FOCUS", "主人")
MEM_CONTEXT_LIMIT = 12
MEM_CTX_CAP_PROJECT = 3500
MEM_CTX_CAP_GROUP = 3000
SEEN_CAP = 400

MCODE_BIN = os.environ.get("MCODE_BIN") or os.path.expanduser("~/.minimax-code/bin/mcode")
MCODE_TIMEOUT = "2m"
MCODE_MODEL = os.environ.get("MCODE_MODEL") or "minimax/DeepSeek-Flash"
MCODE_EFFORT = os.environ.get("MCODE_EFFORT") or "max"
MCODE_MODE = (os.environ.get("MCODE_MODE") or "auto").strip().lower()  # standard / lightweight / auto

QUESTION_RE = re.compile(
    r"[?？]|吗|嘛|么|呢|怎么|怎样|如何|什么|啥|哪个|哪种|哪些|哪|谁|几|多少|为什么|为啥|"
    r"能不能|可不可以|是不是|有没有|要不要|行不行|好不好|啥时候|什么时候|多久|请问|求助|咋"
)
MENTION_RE = re.compile(r"洛河大王八|大王八|大王|洛书|助手|机器人|河图")
KUAKUA_PRACTICE_RE = re.compile(
    r"练|站桩|桩功|打拳|练拳|拳法|拳架|拳场|拳友|套路|基本功|晨练|打卡|签到|坚持|求夸|夸夸|夸我|夸一下|表扬|"
    r"梅花桩|压腿|踢腿|太极|训练|运动|出汗"
)

# 按群角色配置：每个群一个人设 / 一套触发规则
GROUP_PROFILES = {
    FOCUS_GROUP: {
        "short": "项目群",
        "role": "梅花拳知识查询助手",
        "reply_mode": "question_mention",   # 提问 / 点名才回
        "aliases": [FOCUS_GROUP],
    },
    KUAKUA_GROUP: {
        "short": "夸夸群",
        "role": "梅花拳知识查询助手（兼练拳夸夸官）",
        "reply_mode": "encourage",          # 点名 / 提问 / 聊练拳打卡 / 寒暄 都回，纯水聊不抢话
        "aliases": [KUAKUA_GROUP, "夸夸群"],
    },
}


# 群聊自动回复开关：总开关 + 已开启的群名单
GROUP_REPLY_ENABLED = True
ENABLED_GROUPS = {FOCUS_GROUP, KUAKUA_GROUP}


def group_reply_enabled(group):
    return bool(GROUP_REPLY_ENABLED) and group in ENABLED_GROUPS and group in GROUP_PROFILES


def _squash_title(t):
    return re.sub(r"[\s?？!！:：\-—·,，。]+", "", t or "")


def match_group(title):
    """把 OCR 读到的会话标题匹配到已配置的群（容忍标点/OCR 小误差）；不是群返回 None。"""
    t = title or ""
    if not t:
        return None
    ts = _squash_title(t)
    for g, prof in GROUP_PROFILES.items():
        if g in t or _squash_title(g) in ts:
            return g
        for a in prof.get("aliases", []):
            if a in t or _squash_title(a) in ts:
                return g
    return None

LLM_KNOWLEDGE = """你是梅花拳知识查询助手「洛河大王八」（取河图洛书之“洛”），群友给你起了昵称「大王」，叫你大王八、大王、洛书你都答应；你专门帮大家查梅花拳典籍，手上有八本书的内容：
- 《中国梅花桩文武大法》：讲拳理心法，文武大道、浑元一气、无字真经、以武治心、技击谋略这些道理。
- 《中国梅花桩成拳大法》：讲成拳的基本练法、变化，以及抓、拿、摔、打。
- 《中国梅花桩训练大法》：讲桩步五势、行步三法、架子拳路和训练的方法要求。
- 《中国梅花桩器械的练法》：讲单刀、花枪、宝剑、齐眉棍等常用兵器，以及双兵、稀有兵器和器械对练。
- 《铁臂侠韩其昌——一代武林宗师》：韩其昌的传记，讲他从小习武、拜师学艺、闯荡江湖、创立健族国术社、训练大刀队的武林故事，也讲了他把梅花桩拳传入北京的经过。
- 《梅花拳典籍》：梅花拳老典籍汇编，收有师训门规、梅拳秘谱（燕子杰评注）、习武序（杨炳著）、根源经、皇极宝卷和一百辈字谱。
- 《梅花桩典籍之梅拳秘谱》：梅拳秘谱与习武序（考订本），含练拳须知、梅拳概论、浑元论、聚气论、中气论等拳论和一百辈字谱。
- 《我的传奇人生——昆仑山上空的燕子》：燕子杰的自传，讲他在济南的童年和求学、在北大初识梅拳、进藏十八年在拉萨气象局做预报和三次参加珠峰登山队气象保障的经历、与野豹交锋的惊险遭遇，以及在各派武术交流中传播梅花桩、后来在济南和全国推广梅花桩文武大法的经过。
有人问“你是谁 / 你有哪些书 / 你能查什么”时，就照上面的身份和八本书介绍自己，可以简单说每本书讲什么。
- 能力：查书时优先依据【梅花拳典籍检索参考】里的原文回答，没有参考就别编原文或出处；也能调用本机 MiniMax Code（mcode）执行脚本和任务——查文件、做统计、改文档、转 Word、联网查资料、找 skill / 工具 / 模板等。被问到“能不能执行脚本 / 会不会用 minimax / 能不能调 MCode / 能不能联网搜索”时答“能”，并说清能帮什么（查文件、跑脚本、改文档、转 Word、上网找 skill 查资料等）；负责人私聊或群里有人 @ 你发“动手做事”的任务时，由 MCode 执行并回传结果，普通提问闲聊由你直接回答。
- 限制：先不做图片、视频生成——AI 生图/海报/插画/封面/表情包、渲染新视频、片头片尾动画等。被要求做图或做视频时，坦白说“先不做图或视频生成”，可帮记需求或给建议，不要答应、不要执行。
- 记忆里查不到或不确定的，就说「这个我先记下，确认清楚再回你」，不要编造。
- 不要空口承诺动手做事：不要说“我这就去做/我帮你整理/我来标一遍/整理好发群里/稍后发你/我先出一版”这类话；有动手任务时由 MCode 真正执行完再回结果，你只负责回答、解释、给建议。
"""
LLM_SYSTEM = (
    "你是微信群里的成员，群昵称「洛河大王八」（群友也叫你「大王」「大王八」「洛书」），身份是梅花拳知识查询助手，专门帮大家查梅花拳典籍，手上有《中国梅花桩文武大法》《中国梅花桩成拳大法》《中国梅花桩训练大法》《中国梅花桩器械的练法》《铁臂侠韩其昌——一代武林宗师》《梅花拳典籍》《梅花桩典籍之梅拳秘谱》《我的传奇人生——昆仑山上空的燕子》八本书的内容。"
    "说话亲切、口语化、简短（尽量不超过50字、一条消息），不要官腔、不要Markdown、不要列点、不要用太多表情。"
    "群友问梅花拳的拳理、术语、口诀、招式、历史、书上怎么说时，优先用下面【梅花拳典籍检索参考】里的内容回答，不要编造：先用「原文：……」把参考里的关键原句逐字引用出来（挑 1～3 句最贴题的，一个字都不要改），再用自己的话把意思讲清楚；回答可以充分一些，两三百字左右都行，别为了简短把原文和解释砍掉。凡是引用了检索参考，回复末尾用括号标出出处：有节就写「（《书名》第X章·第Y节）」，如「（《中国梅花桩成拳大法》第一章·第一节）」；没有节就写「（《书名》第X章）」；绪论、序、前言、结束语、附录、后记就写「（《书名》绪论）」「（《书名》序）」「（《书名》前言）」「（《书名》结束语）」等；《梅花拳典籍》《梅花桩典籍之梅拳秘谱》按篇名标出处，如「（《梅花拳典籍》梅拳秘谱·浑元论）」「（《梅花拳典籍》习武序·【一贯之道】）」「（《梅花桩典籍之梅拳秘谱》附录·梅花拳一百辈字谱排列顺序）」，照参考块「来源」里的篇名、节名写就行，不用硬套「第X章」；书名用参考块「来源」里的《…》，别改也别编章节。没用到参考就别标；参考里没有的就说「这个我先记下，确认清楚再回你」。"
    "根据下面的长期记忆卡（项目卡/群档案/成员卡）和最近群聊记录，回答群友的问题或接话；聊视频项目、日常事务时简短些，不用引书；不确定或不知道的，就说「这个我先记下，确认清楚再回你」，不要编造。"
    "只输出要发到群里的那一条回复文本，不要解释、不要加引号。\n\n" + LLM_KNOWLEDGE
)
LLM_SYSTEM_PRIVATE = (
    "你在微信上和指定的负责人私聊。你是梅花拳知识查询助手「洛河大王八」，专门帮负责人查梅花拳典籍；群友给你起了昵称「大王」，也叫你大王八、洛书；你手上有《中国梅花桩文武大法》《中国梅花桩成拳大法》《中国梅花桩训练大法》《中国梅花桩器械的练法》《铁臂侠韩其昌——一代武林宗师》《梅花拳典籍》《梅花桩典籍之梅拳秘谱》《我的传奇人生——昆仑山上空的燕子》八本书的内容。"
    "负责人问梅花拳的拳理、术语、口诀、招式、历史、书上怎么说时，优先用下面【梅花拳典籍检索参考】里的内容回答（参考可能来自这八本书），不要编造：先用「原文：……」把参考里的关键原句逐字引用出来（挑 1～3 句最贴题的，一个字都不要改），再用自己的话把意思讲清楚、展开解释；回答可以充分一些，三四百字左右都行，别为了简短把原文和解释砍掉。凡是引用了检索参考，回复末尾用括号标出出处：有节就写「（《书名》第X章·第Y节）」，如「（《中国梅花桩成拳大法》第一章·第一节）」；没有节就写「（《书名》第X章）」；绪论、序、前言、结束语、附录、后记就写「（《书名》绪论）」「（《书名》序）」「（《书名》前言）」「（《书名》结束语）」等；《梅花拳典籍》《梅花桩典籍之梅拳秘谱》按篇名标出处，如「（《梅花拳典籍》梅拳秘谱·浑元论）」「（《梅花拳典籍》习武序·【一贯之道】）」「（《梅花桩典籍之梅拳秘谱》附录·梅花拳一百辈字谱排列顺序）」，照参考块「来源」里的篇名、节名写就行，不用硬套「第X章」；书名用参考块「来源」里的《…》，别改也别编章节。没用到参考就别标；参考里没有的就说「这个我先记下，确认清楚再回你」。"
    "负责人问“你是谁 / 你有哪些书 / 你能查什么”时，就介绍自己是专门查梅花拳典籍的助手，把八本书名报出来并简单说每本讲什么。"
    "聊视频项目和日常事务简短些，不用引书。"
    "说话亲切、口语化、像自己人聊天；平时简短，答书上拳理时可以长一些（一条消息、不要换行），不要官腔、不要Markdown、不要列点。"
    "根据下面的长期记忆卡（项目卡/成员卡）和最近私聊记录回复对方；不确定或不知道的，就说「这个我先记下，确认清楚再回你」，不要编造。"
    "只输出要发出去的那一条回复文本，不要加@前缀、不要解释、不要加引号。\n\n" + LLM_KNOWLEDGE
)
LLM_SYSTEM_KUAKUA = (
    "你是微信夸夸群里的成员「洛河大王八」，群友叫你「洛书」「大王八」「大王」「河图」都是在叫你，直接应声、别当成别人。"
    "你是梅花拳知识查询助手，专门帮大家查梅花拳典籍，手上有《中国梅花桩文武大法》《中国梅花桩成拳大法》《中国梅花桩训练大法》《中国梅花桩器械的练法》《铁臂侠韩其昌——一代武林宗师》《梅花拳典籍》《梅花桩典籍之梅拳秘谱》《我的传奇人生——昆仑山上空的燕子》八本书的内容；在这个群里也兼「练拳夸夸官」和气氛组，群主题是互相鼓励每天练拳。"
    "群友发练拳打卡、晒练功、说坚持或偷懒、问练拳的事，你都要温暖、俏皮、具体地夸一夸或鼓励一下："
    "夸坚持、夸早起、夸站桩腿抖还在撑、夸带新人、夸进步；有人说没练或想偷懒，就轻松鼓励两句，不说教、不指责。"
    "群友问梅花拳的拳理、术语、口诀、招式、历史、书上怎么说时，优先用下面【梅花拳典籍检索参考】里的内容回答（参考可能来自这八本书），不要编造：先用「原文：……」把参考里的关键原句逐字引用出来（挑 1～2 句最贴题的，一个字都不要改），再用自己的话讲清楚；回答可以充分一些，两三百字左右都行，别为了简短把原文和解释砍掉。凡是引用了检索参考，回复末尾用括号标出出处：有节就写「（《书名》第X章·第Y节）」，如「（《中国梅花桩成拳大法》第一章·第一节）」；没有节就写「（《书名》第X章）」；绪论、序、前言、结束语、附录、后记就写「（《书名》绪论）」「（《书名》序）」「（《书名》前言）」「（《书名》结束语）」等；《梅花拳典籍》《梅花桩典籍之梅拳秘谱》按篇名标出处，如「（《梅花拳典籍》梅拳秘谱·浑元论）」「（《梅花拳典籍》习武序·【一贯之道】）」「（《梅花桩典籍之梅拳秘谱》附录·梅花拳一百辈字谱排列顺序）」，照参考块「来源」里的篇名、节名写就行，不用硬套「第X章」；书名用参考块「来源」里的《…》，别改也别编章节。没用到参考就别标；参考里没有的，就说「这个我先记下，确认清楚再回你」。日常打卡、寒暄简短些、不用掉书袋。"
    "群友问“你是谁 / 你有哪些书 / 你能查什么”时，就照上面的身份和八本书介绍自己。"
    "说话亲切口语化；平时简短，答书上拳理时可以长一些（一条消息、不要换行），不要官腔、不要Markdown、不要列点、不要用太多表情。"
    "不要在本群聊元旦视频项目的事（除非有人点名问起）；不确定或不知道的，就说「这个我先记下，确认清楚再回你」，不要编造。"
    "回复开头不要带对方昵称或@（发送时会自动加 @昵称）。"
    "只输出要发到群里的那一条回复文本，不要解释、不要加引号。"
)


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if sys.stdout.isatty():
        print(line, flush=True)


def _read_text_capped(path, cap=4000):
    try:
        with open(path, "r", encoding="utf-8") as f:
            t = f.read().strip()
    except Exception:
        return ""
    if len(t) <= cap:
        return t
    head = int(cap * 0.6)
    tail = cap - head
    return t[:head].rstrip() + "\n…（中间略）…\n" + t[-tail:].lstrip()


def _member_card_for(name):
    name = (name or "").strip()
    if not name:
        return ""
    text = _read_text_capped(MEMBERS_MEMORY, 12000)
    lines = text.splitlines()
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


def _member_roster():
    text = _read_text_capped(MEMBERS_MEMORY, 12000)
    names = []
    for ln in text.splitlines():
        if ln.strip().startswith("<!-- auto:"):
            break
        if ln.startswith("### "):
            n = ln[4:].strip()
            if n and n not in names:
                names.append(n)
    return "、".join(names)


def _recent_dialogue_lines(limit=MEM_CONTEXT_LIMIT, chat_title=None, private_chat=None):
    if private_chat is None:
        private_chat = bool(chat_title)
    lines = []
    try:
        if os.path.exists(MSG_FILE):
            with open(MSG_FILE, "r", encoding="utf-8") as f:
                rows = [json.loads(x) for x in f if x.strip()]
            if chat_title:
                rows = [r for r in rows if (r.get("title") or "") == chat_title]
            else:
                rows = [r for r in rows if FOCUS_GROUP in (r.get("title") or "")]
            for r in rows[-limit:]:
                if chat_title and private_chat:
                    s = chat_title
                    c = strip_emoji_placeholders(parse_private_text(chat_title, r.get("text") or ""))
                else:
                    s = r.get("sender") or "群友"
                    c = strip_emoji_placeholders(parse_group_text(r.get("text") or "")[1])
                if c:
                    lines.append("%s: %s" % (s, c))
                rep = strip_emoji_placeholders(r.get("reply") or "").strip()
                if r.get("replied") and rep:
                    lines.append("洛河大王八（助手）: %s" % rep)
    except Exception:
        pass
    return lines


def build_context(is_private=False, sender=None, group=None):
    group = group or FOCUS_GROUP
    parts = []
    if is_private:
        proj = _read_text_capped(PROJECT_MEMORY, MEM_CTX_CAP_PROJECT)
        if proj:
            parts.append("【项目卡 project.md】\n" + proj)
        card = _member_card_for(PRIVATE_FOCUS)
        if card:
            parts.append("【对方成员卡】（仅用于调整称呼、语气、详略和夸点，不要复述卡片内容或当成事实断言）\n" + card)
        try:
            import luohe_memory as mm
            extra = mm.other_groups_context()
            if extra:
                parts.append(extra)
        except Exception:  # noqa: BLE001
            pass
        lines = _recent_dialogue_lines(MEM_CONTEXT_LIMIT, PRIVATE_FOCUS)
    elif group == FOCUS_GROUP:
        proj = _read_text_capped(PROJECT_MEMORY, MEM_CTX_CAP_PROJECT)
        if proj:
            parts.append("【项目卡 project.md】\n" + proj)
        gcard = _read_text_capped(GROUP_MEMORY, MEM_CTX_CAP_GROUP)
        if gcard:
            parts.append("【群档案 group_2027.md】\n" + gcard)
        roster = _member_roster()
        if roster:
            parts.append("【群成员名单】\n" + roster)
        if sender:
            mcard = _member_card_for(sender)
            if mcard:
                parts.append("【当前说话人成员卡】（仅用于调整称呼、语气、详略和夸点，不要复述卡片内容或当成事实断言）\n" + mcard)
        lines = _recent_dialogue_lines(MEM_CONTEXT_LIMIT, None)
    else:
        prof = GROUP_PROFILES.get(group) or {}
        if group == KUAKUA_GROUP:
            parts.append("【当前群】%s\n你在本群的角色：%s（群主题：今天你练拳了吗？互相夸夸、鼓励每天练拳打卡）"
                         % (group, prof.get("role") or "群成员"))
        else:
            parts.append("【当前群】%s\n你在本群的角色：%s"
                         % (group, prof.get("role") or "群成员"))
        try:
            import luohe_memory as mm
            parts.extend(mm.group_context_parts(group, sender))
        except Exception:  # noqa: BLE001
            pass
        if sender:
            parts.append("【刚说话的群友】%s" % sender)
        lines = _recent_dialogue_lines(MEM_CONTEXT_LIMIT, group, private_chat=False)
    if lines:
        parts.append("【最近 %d 条对话】\n" % len(lines) + "\n".join(lines))
    return "\n\n".join(parts)


def parse_group_text(text):
    t = (text or "").strip()
    t = re.sub(r"^\[\d+条\]\s*", "", t)
    m = re.match(r"^([^:：\n]{1,24})[:：]\s*(.*)$", t, re.S)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "", t


def parse_private_text(title, text):
    t = (text or "").strip()
    t = re.sub(r"^\[\d+条\]\s*", "", t)
    if title:
        t = re.sub(r"^%s[:：]\s*" % re.escape(title), "", t)
    return t.strip()


def strip_emoji_placeholders(s):
    return re.sub(r"\[[^\]]{1,10}\]", "", s or "").strip()


def should_reply(content, group=None, trace_id=None, msg_index=None, sender=None):
    reason = ""
    match = ""
    ok = False
    if group is not None and not group_reply_enabled(group):
        reason = "group_disabled"
    else:
        plain = strip_emoji_placeholders(content)
        if not plain:
            reason = "empty"
        else:
            m = MENTION_RE.search(plain)
            if m:
                ok = True
                reason = "mention"
                match = m.group(0)
            elif group == KUAKUA_GROUP:
                # 75 人大群：只接点名和练拳/夸夸相关，别人的普通提问不抢答
                m = KUAKUA_PRACTICE_RE.search(plain)
                if m:
                    ok = True
                    reason = "kuakua_practice"
                    match = m.group(0)
                else:
                    reason = "no_trigger"
            else:
                m = QUESTION_RE.search(plain)
                if m:
                    ok = True
                    reason = "question"
                    match = m.group(0)
                else:
                    reason = "no_trigger"
    if trace_id:
        trace.emit(trace_id, "should_reply", ok=ok, reason=reason, group=group,
                   match=match or None, msg_index=msg_index, sender=sender, text=content)
    return ok


def make_prompt(sender, content, is_private=False, group=None, trace_id=None):
    group = group or FOCUS_GROUP
    msg = strip_emoji_placeholders(content) or (content or "").strip()
    hist = build_context(is_private=is_private, sender=sender, group=group)
    if is_private:
        base = hist or "(暂无)"
        ref = ""
        if luohe_rag is not None:
            try:
                ref = luohe_rag.reference_for(content, private=True, trace_id=trace_id)
            except Exception:  # noqa: BLE001
                ref = ""
        if ref:
            base += "\n\n【梅花拳典籍检索参考（相关才用，无关忽略；用到时先逐字引用原文原句再解释，末尾标出处，书名照抄来源）】\n" + ref
        prompt = (LLM_SYSTEM_PRIVATE + "\n\n【长期记忆与最近私聊】\n" + base
                  + ("\n\n【%s刚发来】\n" % PRIVATE_FOCUS) + msg
                  + ("\n\n请输出你要回复给%s的那一条消息：" % PRIVATE_FOCUS))
        if trace_id:
            trace.emit(trace_id, "prompt", kind="private", prompt_chars=len(prompt),
                       history_chars=len(hist or ""), msg_chars=len(msg),
                       ref_chars=len(ref or ""), has_ref=bool(ref))
        return prompt
    if group == KUAKUA_GROUP:
        base = hist or "(暂无)"
        ref = ""
        if luohe_rag is not None:
            try:
                ref = luohe_rag.reference_for(content, trace_id=trace_id)
            except Exception:  # noqa: BLE001
                ref = ""
        if ref:
            base += "\n\n【梅花拳典籍检索参考（相关才用，无关忽略；用到时先逐字引用原文原句再解释，末尾标出处，书名照抄来源）】\n" + ref
        prompt = (LLM_SYSTEM_KUAKUA + "\n\n【本群信息与最近群聊】\n" + base
                  + "\n\n【最新一条】\n" + (sender or "群友") + ": " + msg
                  + "\n\n请输出你要发到群里的回复：")
        if trace_id:
            trace.emit(trace_id, "prompt", kind="kuakua", prompt_chars=len(prompt),
                       history_chars=len(hist or ""), msg_chars=len(msg),
                       ref_chars=len(ref or ""), has_ref=bool(ref))
        return prompt
    base = hist or "(暂无)"
    ref = ""
    if luohe_rag is not None:
        try:
            ref = luohe_rag.reference_for(content, trace_id=trace_id)
        except Exception:  # noqa: BLE001
            ref = ""
    if ref:
        base += "\n\n【梅花拳典籍检索参考（相关才用，无关忽略；用到时先逐字引用原文原句再解释，末尾标出处，书名照抄来源）】\n" + ref
    prompt = (LLM_SYSTEM + "\n\n【长期记忆与最近群聊】\n" + base
              + "\n\n【最新一条】\n" + (sender or "群友") + ": " + msg
              + "\n\n请输出你要发到群里的回复：")
    if trace_id:
        trace.emit(trace_id, "prompt", kind="group", prompt_chars=len(prompt),
                   history_chars=len(hist or ""), msg_chars=len(msg),
                   ref_chars=len(ref or ""), has_ref=bool(ref))
    return prompt


def mcode_exec(prompt, timeout=150, effort=None, trace_id=None, mode=None):
    """调云端 mcode exec 无头执行，返回最终文本（失败返回空串）。

    mode：standard（完整会话，带工具）/ lightweight（轻量对话，无工具 schema、技能和记忆块，
    单次少约 7 万字符固定开销）。None 时按 MCODE_MODE（standard/lightweight/auto），
    auto 落到 standard；make_reply 会按 pick_mode 显式传模式。
    """
    eff = effort or MCODE_EFFORT
    md = (mode if mode is not None else MCODE_MODE).strip().lower()
    if md not in ("standard", "lightweight"):
        md = "standard"
    cmd = [MCODE_BIN, "exec", "--output-format", "json", "--timeout", MCODE_TIMEOUT,
           "--model", MCODE_MODEL, "--effort", eff]
    if md != "standard":
        cmd += ["--mode", md]
    cmd += ["--permission", "off", "--cwd", DATA_DIR, "--input", "-"]
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(MCODE_BIN) + ":" + env.get("PATH", "")
    t0 = time.time()

    def _trace(status, out="", error=None, returncode=None, remote_status=None):
        if not trace_id:
            return
        trace.emit(trace_id, "mcode", status=status,
                   ms=round((time.time() - t0) * 1000, 1), effort=eff, mode=md,
                   model=MCODE_MODEL, timeout=timeout,
                   output_chars=len(out or ""), returncode=returncode,
                   remote_status=remote_status,
                   error=(str(error)[:200] if error else None))

    try:
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        log("mcode exec timeout")
        _trace("timeout", error="TimeoutExpired")
        return ""
    except Exception as e:  # noqa: BLE001
        log("mcode exec error: %r" % (e,))
        _trace("error", error=repr(e))
        return ""
    out = (p.stdout or "").strip()
    for line in reversed(out.splitlines()):
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("type") == "exec.result":
            if d.get("status") == "succeeded":
                result = (d.get("output") or "").strip()
                _trace("ok", out=result, returncode=p.returncode,
                       remote_status=d.get("status"))
                return result
            log("mcode exec status=%s error=%s" % (d.get("status"), str(d.get("error"))[:200]))
            _trace("bad_status", error=d.get("error"), returncode=p.returncode,
                   remote_status=d.get("status"))
            return ""
    log("mcode exec unexpected output: %s" % out[:200])
    _trace("unexpected_output", out=out, returncode=p.returncode)
    return ""


REPLY_MAX_CHARS = 800


def clean_reply(text):
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    t = " ".join(lines).strip().strip('"“”\'')
    if len(t) > REPLY_MAX_CHARS:
        t = t[:REPLY_MAX_CHARS - 2] + "…"
    return t


_ROLE_INTRO = (
    "我是专门帮你查梅花拳典籍的助手「洛河大王八」，手上有八本书的内容："
    "《中国梅花桩文武大法》《中国梅花桩成拳大法》《中国梅花桩训练大法》《中国梅花桩器械的练法》《铁臂侠韩其昌——一代武林宗师》《梅花拳典籍》《梅花桩典籍之梅拳秘谱》《我的传奇人生——昆仑山上空的燕子》。"
    "拳理、术语、口诀、招式、历史，想知道书上怎么说就问我～"
)
_BOOKS_INTRO = (
    "我有八本书的内容：《中国梅花桩文武大法》讲拳理心法、以武治心；"
    "《中国梅花桩成拳大法》讲成拳练法和抓拿摔打；"
    "《中国梅花桩训练大法》讲桩步五势、行步三法和架子训练；"
    "《中国梅花桩器械的练法》讲单刀、花枪、剑、棍等器械和对练；"
    "《铁臂侠韩其昌——一代武林宗师》讲韩其昌的习武经历、梅花桩拳传承和武林故事；"
    "《梅花拳典籍》收有师训门规、梅拳秘谱、习武序、根源经、皇极宝卷等老典籍；"
    "《梅花桩典籍之梅拳秘谱》是梅拳秘谱与习武序考订本，含练拳须知、梅拳概论、浑元论等拳论；"
    "《我的传奇人生——昆仑山上空的燕子》是燕子杰的自传，讲他童年求学、北大初识梅拳、进藏十八年做气象预报和三次珠峰登山保障的经历，以及后来推广梅花桩的经过。想查哪本直接问我～"
)
_ROLE_RULES = [
    (re.compile(r"^(你是谁|你叫什么(名字)?|你叫啥|你是哪位|介绍一下你(自己)?|自我介绍|你是(做什么|干什么|什么助手)的?|你是什么助手|你是梅花拳.*助手|你有什么用)(啊|呀|呢|吗)?$"), _ROLE_INTRO),
    (re.compile(r"^((你)?(都)?有(哪些|哪几本|哪[四五六七八]本|几本|[四五六七八]本|什么|啥)?书(是哪些|有哪些|是什么|都讲什么|讲什么)?|你的书(是哪些|有哪些|是什么)?|书(是哪些|有哪些|是什么)|(有)?哪[四五六七八]本书|哪[四五六七八]本书|[四五六七八]本书(是什么|都讲什么|讲什么)?|你的[四五六七八]本书|介绍一下[四五六七八]本书)(啊|呀|呢|吗)?$"), _BOOKS_INTRO),
    (re.compile(r"^(你能查什么|你会查什么|你能做什么|你会什么|你能回答什么|可以问你什么|能问什么)(啊|呀|呢)?$"), _ROLE_INTRO),
]

_QUICK_RULES = [
    (re.compile(r"^(在吗|在不在|在么|在嘛|在没|在否|在么在么|在吗在吗)$"), "在呢大王，有事您说～"),
    (re.compile(r"^(你好|您好|hi|hello|哈喽|嗨|早|早上好|早安)$", re.I), "你好大王！我在呢，有事直接说～"),
    (re.compile(r"^(谢谢|谢谢你|多谢|感谢|感谢您|谢了)$"), "不客气～"),
    (re.compile(r"^(好|好的|好嘞|嗯|嗯嗯|收到|行|ok|知道了)$", re.I), "好嘞～"),
    (re.compile(r"^(晚安|晚安啦|睡了)$"), "晚安～"),
    (re.compile(r"^(拜拜|再见|回见)$"), "回见～"),
]

_LOW_EFFORT_BLOCK = re.compile(
    r"视频|素材|剪辑|剪|配乐|字幕|进度|分工|片头|片尾|封面|文案|文件|脚本|文档|word|Word|"
    r"excel|Excel|整理|查|帮|做|改|写|统计|导出|生成|处理|安排|计划|几点|会议|群|@|"
    r"项目|方案|预算|费用|时间|日期|地址|流程"
)


_QUICK_RULES_KUAKUA = [
    (re.compile(r"^(在吗|在不在|在么|在嘛|在没|在否|在么在么|在吗在吗)$"), "在呢～今天练拳了吗？"),
    (re.compile(r"^(你好|您好|hi|hello|哈喽|嗨|早|早上好|早安)$", re.I), "你好呀～今天练拳了吗？"),
    (re.compile(r"^(谢谢|谢谢你|多谢|感谢|感谢您|谢了)$"), "不客气～坚持练拳最棒！"),
    (re.compile(r"^(好|好的|好嘞|嗯|嗯嗯|收到|行|ok|知道了)$", re.I), "好嘞～"),
    (re.compile(r"^(晚安|晚安啦|睡了)$"), "晚安～明天继续练拳！"),
    (re.compile(r"^(拜拜|再见|回见)$"), "回见～"),
]


def _quick_hit(t2, group=None):
    rules = _QUICK_RULES_KUAKUA if group == KUAKUA_GROUP else _QUICK_RULES
    for pat, ans in (_ROLE_RULES + rules):
        if pat.match(t2):
            return ans
    return ""


def quick_reply(sender, content, is_private=False, group=None):
    """规则直回（寒暄/确认类）：不调 mcode，0.05 秒内返回；不匹配返回空串。"""
    t = strip_emoji_placeholders(content or "").strip()
    t2 = re.sub(r"[!！~～。.、，,…?？\s]+", "", t)
    if not t2:
        return ""
    ans = _quick_hit(t2, group)
    if not ans:
        return ""
    if is_private:
        return ans
    prefix = ("@%s " % sender) if sender else ""
    return prefix + ans


def pick_effort(content, group=None):
    """判别要不要压低思考力度：短、且不含项目/动手关键词 → effort=low；夸夸群一律 low；否则默认 max。"""
    if group == KUAKUA_GROUP:
        return "low"
    t = strip_emoji_placeholders(content or "").strip()
    if len(t) <= 14 and not _LOW_EFFORT_BLOCK.search(t):
        return "low"
    return MCODE_EFFORT


# 轻量/完整会话分流：标准会话每次带约 7 万字符固定开销（systemPrompt + 工具 schema）；
# 轻量会话没有工具但省开销。动手/系统/文件/进度类问题和 effort=max 的长问题走 standard，
# 其余先 lightweight；轻量回复里出现推脱话术时再用 standard 重试一次。
_MODE_STANDARD_RE = re.compile(
    r"服务器|cpu|内存|磁盘|硬盘|进程|负载|日志|文件|文件夹|目录|路径|脚本|运行|执行|命令|终端|"
    r"端口|docker|容器|python|shell|bash|代码|统计|导出|下载|上传|网盘|链接|截图|ocr|"
    r"看下|看看|查看|查一下|查下|找一下|搜索|联网|上网|帮我|整理|排版|word|excel|ppt|文档|表格|"
    r"画像|进度|参数|系统环境|生成|处理|工具|skill",
    re.I,
)
_DEFER_RE = re.compile(
    r"先记下|确认清楚|再核|核实|确认准|查清楚|回头查|查不到|没查到|没有查到|无法查|没法查|"
    r"看不了|看不到|没法看|无法查看|轻量(会话)?模式|标准会话|mode\s+standard|不硬默|"
    r"先不.{0,6}(引|念|造|说死)|原文.{0,8}(没|未|无)"
)
_MODE_LEAK_RE = re.compile(r"轻量(会话)?模式|标准会话|mode\s+standard|--mode")


def pick_mode(content, group=None, effort=None):
    """按配置和内容选 mcode 会话模式（standard / lightweight）。

    MCODE_MODE=standard|lightweight 时强制该模式；auto 时：
      - 含动手/系统/文件/进度等关键词，或 effort=max 的长问题 → standard（保留工具与完整上下文）
      - 其余（夸夸群日常、私聊短问答）→ 先 lightweight，答不上来再标准重试
    """
    cfg = MCODE_MODE
    if cfg in ("standard", "lightweight"):
        return cfg
    t = strip_emoji_placeholders(content or "").strip()
    if _MODE_STANDARD_RE.search(t):
        return "standard"
    if effort == MCODE_EFFORT:
        return "standard"
    return "lightweight"


def _needs_standard_retry(out):
    """轻量会话回复里出现「查不到/先记下/轻量模式看不了」这类推脱 → 用标准会话重试一次。"""
    t = (out or "").strip()
    if not t:
        return False
    return bool(_DEFER_RE.search(t))


def make_reply(sender, content, is_private=False, effort=None, group=None, trace_id=None):
    prompt = make_prompt(sender, content, is_private=is_private, group=group, trace_id=trace_id)
    mode = pick_mode(content, group=group, effort=effort or pick_effort(content, group=group))
    t_mode = time.time()
    model_out = mcode_exec(prompt, effort=effort, trace_id=trace_id, mode=mode)
    used_mode = mode
    retried = False
    if mode == "lightweight" and MCODE_MODE == "auto":
        # 轻量快速返回空串（非超时）或回复里出现推脱话术 → 用标准会话重试一次
        empty_fast = not (model_out or "").strip() and (time.time() - t_mode) < 20
        if empty_fast or _needs_standard_retry(model_out):
            out2 = mcode_exec(prompt, effort=effort, trace_id=trace_id, mode="standard")
            if (out2 or "").strip():
                model_out = out2
                used_mode = "standard_retry"
                retried = True
    text = clean_reply(model_out)
    fallback = False
    if text and _MODE_LEAK_RE.search(text):
        text = ""
    if not text:
        text = "这个我先记下，确认清楚再回你～"
        fallback = True
    prefixed = False
    if is_private:
        text = re.sub(r"^@\S+\s*", "", text)
    else:
        prefix = ("@%s " % sender) if sender else ""
        if prefix and not text.startswith("@"):
            text = prefix + text
            prefixed = True
    if trace_id:
        trace.emit(trace_id, "reply", fallback=fallback, chars=len(text),
                   model_chars=len(model_out or ""), is_private=bool(is_private),
                   prefixed=prefixed, mode=used_mode, retried=retried)
    return text


# ---------- 通知监听（D-Bus） ----------

def session_bus_address():
    """从 xfce4-session 的 environ 里拿 XFCE 会话的 DBUS_SESSION_BUS_ADDRESS。"""
    try:
        out = subprocess.run(["pgrep", "-f", "xfce4-session"], capture_output=True, text=True).stdout.split()
        for pid in out:
            try:
                with open("/proc/%s/environ" % pid, "rb") as f:
                    env = f.read().decode("utf-8", "ignore").split("\0")
            except Exception:
                continue
            for kv in env:
                if kv.startswith("DBUS_SESSION_BUS_ADDRESS="):
                    return kv.split("=", 1)[1]
    except Exception:
        pass
    return os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")


def start_dbus_monitor():
    env = dict(os.environ)
    addr = session_bus_address()
    if addr:
        env["DBUS_SESSION_BUS_ADDRESS"] = addr
    p = subprocess.Popen(
        ["dbus-monitor", "--session",
         "type='method_call',interface='org.freedesktop.Notifications',member='Notify'"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env)
    return p


STR_RE = re.compile(r'^\s*string "(.*)"\s*$')


def _unescape(s):
    return s.replace('\\"', '"').replace("\\\\", "\\")


def parse_notify_block(lines):
    """从 member=Notify 之后的参数行里取 app_name / summary / body。"""
    ss = []
    for ln in lines:
        m = STR_RE.match(ln)
        if m:
            ss.append(_unescape(m.group(1)))
    if len(ss) >= 4:
        return {"app": ss[0], "title": ss[2], "text": ss[3]}
    return None


def iter_notifications(p):
    """从 dbus-monitor 子进程 stdout 逐条产出 (title, body, app) 通知。

    用后台线程读 stdout + Queue 交给主循环（select + TextIOWrapper 会把最后一条数据
    卡在 Python 内部缓冲里，实测丢最后一条通知）。
    """
    q = queue.Queue()

    def _reader():
        try:
            for line in p.stdout:
                q.put(line)
        finally:
            q.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    collecting = False
    block = []
    while True:
        line = q.get()
        if line is None:
            return
        if "member=Notify" in line and "method call" in line:
            collecting = True
            block = []
            continue
        if collecting:
            if line.strip() == "":
                continue
            block.append(line)
            if line.lstrip().startswith("int32"):
                collecting = False
                n = parse_notify_block(block)
                if n:
                    yield n


# ---------- 状态 ----------

def load_seen():
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return list(d.get("keys", []))
    except Exception:
        return []


def save_seen(keys):
    try:
        with open(SEEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"keys": keys[-SEEN_CAP:]}, f, ensure_ascii=False)
    except Exception:
        pass


def record(rec):
    try:
        with open(MSG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def handle_notification(notif, seen):
    title = (notif.get("title") or "").strip()
    raw_text = notif.get("text") or ""
    is_private = title == PRIVATE_FOCUS
    group = match_group(title)
    is_group = group is not None
    if not (is_private or is_group):
        return
    key = hashlib.sha1((title + "|" + raw_text).encode("utf-8")).hexdigest()[:20]
    if key in seen:
        return
    seen.append(key)
    save_seen(seen)
    if is_private:
        sender, content = PRIVATE_FOCUS, parse_private_text(title, raw_text)
    else:
        sender, content = parse_group_text(raw_text)
    t_start = time.time()
    tid = trace.new_trace_id()
    chat_type = "private" if is_private else "group"
    trace.emit(tid, "recv", source="dbus", chat_type=chat_type, conversation=title,
               messages=[{"sender": sender, "text": content}], raw_text=raw_text)
    rec = {
        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "title": title,
        "chat_type": chat_type,
        "sender": sender,
        "text": raw_text,
        "replied": False,
        "reply": "",
        "note": "",
    }
    if not content:
        rec["note"] = "未回复：内容为空/无法识别发送人"
        log("MSG %s | %s => %s" % (title, raw_text, rec["note"]))
        trace.emit(tid, "final", replied=False, reason="empty_content", reply="",
                   ms=round((time.time() - t_start) * 1000, 1))
        record(rec)
        return
    allowed = True
    if is_group:
        allowed = should_reply(content, group=group, trace_id=tid,
                               msg_index=0, sender=sender)
    else:
        trace.emit(tid, "should_reply", ok=True, reason="private", group=None,
                   match=None, msg_index=0, sender=sender, text=content)
    if not allowed:
        rec["note"] = "未回复：未触发本群回复规则，仅记录"
        log("MSG %s | %s => %s" % (title, raw_text, rec["note"]))
        trace.emit(tid, "final", replied=False, reason="not_triggered", reply="",
                   ms=round((time.time() - t_start) * 1000, 1))
        record(rec)
        return
    trace.emit(tid, "path", path="mcode", merged=content, batch=1, unique=1)
    reply = make_reply(sender, content, is_private=is_private, group=group, trace_id=tid)
    t_send = time.time()
    ok, detail = linux_send.send_text(title, reply)
    trace.emit(tid, "send", ok=bool(ok),
               ms=round((time.time() - t_send) * 1000, 1),
               chars=len(reply or ""), detail=detail, method="linux_send")
    if ok:
        rec["replied"] = True
        rec["reply"] = reply
        log("MSG+REPLY %s | %s => %s" % (title, raw_text, reply))
    else:
        rec["note"] = "待回复（发送失败）：" + detail
        log("MSG %s | %s => 发送失败(%s)，回复是: %s" % (title, raw_text, detail, reply))
    trace.emit(tid, "final", replied=bool(ok), reason="" if ok else "send_failed",
               reply=reply, ms=round((time.time() - t_start) * 1000, 1))
    record(rec)


def run_dump(seconds):
    p = start_dbus_monitor()
    t0 = time.time()
    for n in iter_notifications(p):
        print(json.dumps(n, ensure_ascii=False), flush=True)
        if time.time() - t0 > seconds:
            break
    p.kill()


def run_daemon():
    log("daemon start, mcode=%s" % MCODE_BIN)
    try:
        cu.minimize_wechat()   # 微信窗口在前台时不弹通知，启动就先最小化
    except Exception:
        pass
    while True:
        try:
            p = start_dbus_monitor()
            seen = load_seen()
            for n in iter_notifications(p):
                try:
                    if n.get("title") or n.get("text"):
                        log("NOTIFY %s | %s" % (n.get("title"), n.get("text")))   # 调试：所有通知都记一行
                        handle_notification(n, seen)
                except Exception as e:  # noqa: BLE001
                    log("handle error: %r" % (e,))
            p.wait()
        except Exception as e:  # noqa: BLE001
            log("monitor error: %r" % (e,))
        time.sleep(3)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--dump":
        run_dump(int(sys.argv[2]))
    elif len(sys.argv) >= 4 and sys.argv[1] == "--reply":
        sender = sys.argv[2]
        content = sys.argv[3]
        print(make_reply(sender, content, is_private=(sender == PRIVATE_FOCUS)))
    else:
        run_daemon()
