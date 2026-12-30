# -*- coding: utf-8 -*-
"""梅花拳典籍 RAG：对本地《中国梅花桩》系列知识库做 TF-IDF 检索。

只在问到梅花拳的拳理/术语/口诀/招式/历史/书上怎么说时检索；
日常打卡、寒暄不触发，避免往对话里塞无关段落。
知识库文件不随仓库分发（版权原因），缺失时 RAG 自动静默跳过。
"""
import os
import re
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

KB_DIR = os.path.join(BASE_DIR, "knowledge", "梅花桩文武大法")

_KB = None
_KB_FAILED = False
_KB_ERR = ""

STRONG_RE = re.compile(
    r"梅花拳|梅花桩|梅拳|文武大法|拳理|拳谱|秘谱|口诀|心法|术语|五势|大势|小势|顺势|拗势|败势|"
    r"桩步|桩功|站桩|架子|成拳|拧拳|行步|浑元|聚气|无字真经|以武治心|气沉|内气|"
    r"聚气论|点气论|中气论|浑元论|阴阳入扶|渊源论|皇极宝卷|性命圭旨|习武序|杨炳|"
    r"玄化|玄牝|玄关|灵关|祖窍|真意|真念|真息|真形|元神|识神|元气|中气|"
    r"身化|气化|神化|炼精化气|炼气化神|三关九窍|三宝|精气神|"
    r"文场|武场|器械|碑文|祖师|"
    r"训练大法|成拳大法|器械大法|器械的练法|单刀|花枪|宝剑|齐眉棍|双匕首|双刀|护手钩|双拐|方便铲|大枪|三节棍|雁翅镗|断门枪|十三剑|夜叉棍|五虎锛|兵器|"
    r"燕老师|燕子杰|书里|书上|原文|出处|来历|由来|含义|意思|区别|原理|要领"
)
SOCIAL_RE = re.compile(
    r"^(在吗|在么|在嘛|在没|在不在|在干啥|在干什么|你好|您好|hi|hello|哈喽|嗨|早|早安|"
    r"谢谢|好的|好嘞|收到|行|ok|嗯|嗯嗯|晚安|拜拜|再见|回见)[!！~～。.，,?？\s]*$",
    re.I,
)
# 私聊放开查询时，视频项目事务这类消息不查书（除非明确说查/书上/知识库）
PROJECT_RE = re.compile(r"视频|素材|剪辑|进度|分工|片头|片尾|字幕|配乐|文案|会议|安排|计划|项目|元旦|图片|照片")
LOOKUP_RE = re.compile(r"查|搜|书上|书里|知识库|原文|出处|解释|讲讲|说说|介绍")
PRIVATE_Q_RE = re.compile(
    r"[?？]|什么|啥|怎么|怎样|如何|为什么|为啥|哪个|哪种|哪些|哪|谁|几|多少|"
    r"是不是|有没有|能不能|可不可以|含义|意思|区别|原理|吗|嘛|么|呢"
)
PRACTICE_RE = re.compile(r"练|打拳|桩|拳|气|神|势|功")
# 注意：这里故意不含单独的语气词"吗/嘛/么/呢"——"今天练拳了吗"是打卡寒暄，不该查书
QUESTION_RE = re.compile(
    r"[?？]|怎么|怎样|如何|什么|啥|哪个|哪种|哪些|哪|谁|几|多少|为什么|为啥|"
    r"能不能|可不可以|是不是|有没有|要不要|行不行|好不好|啥时候|什么时候|多久|"
    r"请问|求助|咋|解释|讲讲|说说|介绍"
)


_AT_ALIAS_RE = re.compile(r"@(?:洛河大王八|洛书|大王八|河图|大王)")


def _clean_query(text):
    # OCR 常把「@昵称」和正文连在一起（如「@洛书成拳13首包含哪些」），
    # 直接 \@\S+ 会把整句吃掉，所以先剥掉已知的本机昵称。
    t = _AT_ALIAS_RE.sub(" ", text or "")
    t = re.sub(r"@\S+", " ", t)
    t = re.sub(r"\[[^\]]{1,10}\]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


_Q_WORDS = re.compile(
    r"(请问|问一下|问下|谁知道|有没有人知道|有人知道|"
    r"是什么意思|什么意思|什么是|什么叫|是什么|是啥|啥意思|怎么回事|怎么办|怎么练|怎么做|"
    r"包含哪些|包括哪些|都有哪些|都有什么|有哪些|有什么|包含|包括|"
    r"怎么理解|如何理解|怎么|如何|为什么|为啥|吗|呢|啊|呀|吧|[?？])"
)

# 语音输入常见同音字纠正（「成拳13首」→书上原文「成拳13手」）
_QUERY_FIXES = (
    ("成拳13首", "成拳13手"),
    ("成拳十三首", "成拳十三手"),
    ("成全13首", "成拳13手"),
    ("成全十三首", "成拳十三手"),
    ("成全13手", "成拳13手"),
    ("成全十三手", "成拳十三手"),
)


def _query_for_search(text):
    """去掉问句里的语气/疑问词，检索用更实的关键词（"无字真经是什么"→"无字真经"）。"""
    t = _clean_query(text)
    t = _Q_WORDS.sub(" ", t)
    for a, b in _QUERY_FIXES:
        t = t.replace(a, b)
    t = re.sub(r"\s+", " ", t).strip()
    return t or _clean_query(text)


def should_retrieve(text, private=False):
    t = _clean_query(text)
    if not t:
        return False
    if SOCIAL_RE.match(t):
        return False
    if STRONG_RE.search(t):
        return True
    if not private:
        if QUESTION_RE.search(t) and PRACTICE_RE.search(t):
            return True
        return False
    # 私聊：知识类提问 / 明确查书请求都检索；视频项目事务不查
    if PROJECT_RE.search(t) and not LOOKUP_RE.search(t):
        return False
    if PRIVATE_Q_RE.search(t) or LOOKUP_RE.search(t):
        return True
    return False


def _kb():
    global _KB, _KB_FAILED, _KB_ERR
    if _KB is not None:
        return _KB
    if _KB_FAILED:
        return None
    try:
        from kb_search import KnowledgeBase
        _KB = KnowledgeBase(KB_DIR).load()
    except Exception as e:  # noqa: BLE001
        _KB_FAILED = True
        _KB_ERR = repr(e)
        try:
            import luohe_daemon as dm
            dm.log("rag init error: %r" % (e,))
        except Exception:
            pass
        return None
    return _KB


def search(query, k=3, private=False):
    if not should_retrieve(query, private=private):
        return []
    kb = _kb()
    if kb is None:
        return []
    try:
        hits = kb.search(_query_for_search(query), k=k, snippet=True)
    except Exception as e:  # noqa: BLE001
        try:
            import luohe_daemon as dm
            dm.log("rag search error: %r" % (e,))
        except Exception:
            pass
        return []
    return [h for h in hits if (h.get("score") or 0) > 0]


def reference_for(query, k=3, max_chars=520, private=False):
    """返回给 LLM 的检索参考文本；无命中/不该查时返回空串。"""
    hits = search(query, k=k, private=private)
    if not hits:
        return ""
    lines = []
    for h in hits:
        book = (h.get("book") or "中国梅花桩文武大法").strip()
        loc = " · ".join(x for x in (h.get("chapter"), h.get("section")) if x) or "正文"
        cid = h.get("id")
        src = "《%s》%s" % (book, loc)
        if cid is not None:
            try:
                src += "（片段 #%s，knowledge/梅花桩文武大法/corpus.jsonl 第 %d 行）" % (cid, int(cid) + 1)
            except Exception:  # noqa: BLE001
                src += "（片段 #%s）" % (cid,)
        text = re.sub(r"\s+", " ", h.get("text") or "").strip()
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        lines.append("〔来源：%s〕%s" % (src, text))
    # 附上命中章节的全节目录（帮「有哪些/包含哪些」类问题把名录列全）
    try:
        kb = _kb()
        top = hits[0]
        tbook = (top.get("book") or "中国梅花桩文武大法").strip()
        tchap = (top.get("chapter") or "").strip()
        if kb is not None and tchap:
            secs = []
            for c in kb.chunks:
                if (c.get("book") or "中国梅花桩文武大法").strip() != tbook:
                    continue
                if (c.get("chapter") or "").strip() != tchap:
                    continue
                s = (c.get("section") or "").strip()
                if s and s not in secs:
                    secs.append(s)
            if len(secs) >= 2:
                lines.append("〔同章节目录：《%s》%s：%s〕" % (tbook, tchap, "；".join(secs)))
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(lines)
