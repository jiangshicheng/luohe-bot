# -*- coding: utf-8 -*-
"""梅花拳典籍 RAG：对本地《中国梅花桩》系列知识库做 TF-IDF 检索。

只在问到梅花拳的拳理/术语/口诀/招式/历史/书上怎么说时检索；
日常打卡、寒暄不触发，避免往对话里塞无关段落。
知识库文件不随仓库分发（版权原因），缺失时 RAG 自动静默跳过。
"""
import os
import re
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
DATA_DIR = os.environ.get("LUOHE_DATA_DIR") or BASE_DIR

import luohe_trace as trace  # noqa: E402

KB_DIR = os.path.join(DATA_DIR, "knowledge", "梅花桩文武大法")

_KB = None
_KB_FAILED = False
_KB_ERR = ""

# 传记知识图谱召回（可选组件：bio_graph.py + 数据文件缺失/校验失败/关闭时静默回退）
_BIO_GRAPH = None
_BIO_GRAPH_TRIED = False
_BIO_GRAPH_ERR = ""
BIO_TOTAL_CHARS = 2000
BIO_MAX_CHUNKS = 5
BIO_CLUE_MAX_CHARS = 200
BIO_CLUE_HEADER = "〔图谱线索（非原文，可直接作为依据，引用标片段 #id；与原文冲突以原文为准）〕"
BIO_OVERVIEW_NOTE = "〔人物关系均按自传原文记载分列：回答请写明“据自传原文”并标片段号；不同原文记载勿合并推断〕"
# 关系疑问词的同义说法：用于合并重排时给相关块加权（不改线索文本）
BIO_WANT_EXTRA = {
    "妻子": ("夫人", "老婆", "嫁"), "丈夫": ("丈夫", "老公"),
    "师父": ("老师", "拜师", "恩师", "教拳", "传授"),
    "弟子": ("徒弟", "弟子", "拜师", "门下"),
    "女儿": ("女儿", "闺女"), "儿子": ("儿子",),
    "父亲": ("父亲", "爸爸"), "母亲": ("母亲", "妈妈"),
    "祖父": ("祖父", "爷爷"), "孙": ("孙子", "孙女"),
}

STRONG_RE = re.compile(
    r"梅花拳|梅花桩|梅拳|文武大法|拳理|拳谱|秘谱|口诀|心法|术语|五势|大势|小势|顺势|拗势|败势|"
    r"桩步|桩功|站桩|架子|成拳|拧拳|行步|浑元|聚气|无字真经|以武治心|气沉|内气|"
    r"聚气论|点气论|中气论|浑元论|阴阳入扶|渊源论|皇极宝卷|性命圭旨|习武序|杨炳|"
    r"玄化|玄牝|玄关|灵关|祖窍|真意|真念|真息|真形|元神|识神|元气|中气|"
    r"身化|气化|神化|炼精化气|炼气化神|三关九窍|三宝|精气神|"
    r"文场|武场|器械|碑文|祖师|"
    r"训练大法|成拳大法|器械大法|器械的练法|单刀|花枪|宝剑|齐眉棍|双匕首|双刀|护手钩|双拐|方便铲|大枪|三节棍|雁翅镗|断门枪|十三剑|夜叉棍|五虎锛|兵器|"
    r"燕老师|燕子杰|书里|书上|原文|出处|来历|由来|含义|意思|区别|原理|要领|"
    r"韩其昌|韩师爷|铁臂侠|铁臂沱南侠|沱南侠|玉昆子|健族国术社|国术社|大刀队|二十九军|29军|杭州擂台赛|上海擂台赛|戳脚|形意拳"
    r"|梅花拳典籍|梅拳秘谱|师训|门规|练拳须知|梅拳概论|习武规矩|根源经|面壁歌|一百辈|字谱|校勘记|燕子杰评注|五势变化|六合说|三节九段|八方论|易筋经|二十四气|一贯之道|立教条目|收元老祖|东都护法|或问|问答篇|妙诀|咏太极诗|赘后诗文|阅注"
    r"|我的传奇人生|昆仑山上的燕子|昆仑山上空|珠穆朗玛|珠峰|登山队|气象组|气象预报|拉萨|西藏|野豹|打豹子|察隅|昌都|波密|日喀则|聂拉木|布达拉宫"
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


def gate_decision(text, private=False):
    """门控判定与归因：返回 (retrieve, detail)。

    detail["route"] 与门控评测脚本（rag_eval/gate_eval.py: route_of）同名：
      empty / social / strong / project / private_question / lookup / none /
      question+practice / question_only / practice_only
    """
    detail = {"private": bool(private), "route": "empty"}
    t = _clean_query(text)
    if not t:
        return False, detail
    detail["query_clean"] = t
    matches = {}
    if SOCIAL_RE.match(t):
        detail["route"] = "social"
        return False, detail
    m = STRONG_RE.search(t)
    if m:
        detail["route"] = "strong"
        matches["strong"] = m.group(0)
        detail["matches"] = matches
        return True, detail
    if private:
        # 私聊：知识类提问 / 明确查书请求都检索；视频项目事务不查
        pm = PROJECT_RE.search(t)
        lm = LOOKUP_RE.search(t)
        if pm and not lm:
            detail["route"] = "project"
            matches["project"] = pm.group(0)
            detail["matches"] = matches
            return False, detail
        qm = PRIVATE_Q_RE.search(t)
        if qm:
            detail["route"] = "private_question"
            matches["private_question"] = qm.group(0)
            if lm:
                matches["lookup"] = lm.group(0)
            detail["matches"] = matches
            return True, detail
        if lm:
            detail["route"] = "lookup"
            matches["lookup"] = lm.group(0)
            detail["matches"] = matches
            return True, detail
        detail["route"] = "none"
        return False, detail
    qm = QUESTION_RE.search(t)
    pm = PRACTICE_RE.search(t)
    if qm:
        matches["question"] = qm.group(0)
    if pm:
        matches["practice"] = pm.group(0)
    if qm and pm:
        detail["route"] = "question+practice"
        detail["matches"] = matches
        return True, detail
    if qm:
        detail["route"] = "question_only"
    elif pm:
        detail["route"] = "practice_only"
    else:
        detail["route"] = "none"
    if matches:
        detail["matches"] = matches
    return False, detail


def should_retrieve(text, private=False, trace_id=None):
    ok, detail = gate_decision(text, private=private)
    if trace_id:
        trace.emit(trace_id, "gate", retrieve=ok, input=text, **detail)
    return ok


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


def search(query, k=3, private=False, trace_id=None):
    if not should_retrieve(query, private=private, trace_id=trace_id):
        trace.emit(trace_id, "retrieve", ran=False, k=k, private=bool(private), reason="gate")
        return []
    kb = _kb()
    if kb is None:
        trace.emit(trace_id, "retrieve", ran=False, k=k, private=bool(private),
                   error="kb_unavailable", kb_error=(_KB_ERR or "")[:200])
        return []
    t0 = time.time()
    q = ""
    try:
        q = _query_for_search(query)
        hits = kb.search(q, k=k, snippet=True)
    except Exception as e:  # noqa: BLE001
        try:
            import luohe_daemon as dm
            dm.log("rag search error: %r" % (e,))
        except Exception:
            pass
        trace.emit(trace_id, "retrieve", ran=True, query=q, k=k, private=bool(private),
                   ms=round((time.time() - t0) * 1000, 2), error=repr(e))
        return []
    out = [h for h in hits if (h.get("score") or 0) > 0]
    trace.emit(
        trace_id, "retrieve", ran=True, query=q, k=k, private=bool(private),
        ms=round((time.time() - t0) * 1000, 2), hits=len(out),
        top_score=(out[0].get("score") if out else None),
        results=[{"id": h.get("id"), "score": h.get("score"), "book": h.get("book"),
                  "chapter": h.get("chapter"), "section": h.get("section"),
                  "chars": h.get("chars")} for h in out],
    )
    return out



def _bio_graph_module():
    try:
        import bio_graph
        return bio_graph
    except Exception:  # noqa: BLE001
        return None


def _graph_recall(query, private=False, trace_id=None):
    """门控通过且图谱开关打开时做图谱召回；返回 recall dict 或 None。

    BIO_GRAPH=off / 门控不过 / 图谱未加载 / 图谱无命中 都返回 None，
    调用方继续走原 TF-IDF 路径（关闭时 trace 事件与改动前一致）。
    """
    mod = _bio_graph_module()
    if mod is None or not mod.is_enabled():
        return None
    ok, _detail = gate_decision(query, private=private)
    if not ok:
        return None
    kb = _kb()
    if kb is None:
        return None
    global _BIO_GRAPH, _BIO_GRAPH_TRIED, _BIO_GRAPH_ERR
    if not _BIO_GRAPH_TRIED:
        _BIO_GRAPH_TRIED = True
        try:
            _BIO_GRAPH, _BIO_GRAPH_ERR = mod.load_graph(getattr(kb, "dir", KB_DIR))
        except Exception as e:  # noqa: BLE001
            _BIO_GRAPH = None
            _BIO_GRAPH_ERR = repr(e)
    if _BIO_GRAPH is None:
        if trace_id:
            trace.emit(trace_id, "graph", ran=False, disabled=True,
                       reason=_BIO_GRAPH_ERR or "unavailable")
        return None
    try:
        return _BIO_GRAPH.recall(query)
    except Exception as e:  # noqa: BLE001
        if trace_id:
            trace.emit(trace_id, "graph", ran=False, disabled=True,
                       reason="recall_error:%r" % (e,))
        return None


def _format_source_chunk(c, max_chars):
    """按现行来源格式渲染一个参考块（与原 reference_for 里的格式逐字一致）。"""
    book = (c.get("book") or "中国梅花桩文武大法").strip()
    loc = " · ".join(x for x in (c.get("chapter"), c.get("section")) if x) or "正文"
    cid = c.get("id")
    src = "《%s》%s" % (book, loc)
    if cid is not None:
        try:
            src += "（片段 #%s，knowledge/梅花桩文武大法/corpus.jsonl 第 %d 行）" % (cid, int(cid) + 1)
        except Exception:  # noqa: BLE001
            src += "（片段 #%s）" % (cid,)
    text = re.sub(r"\s+", " ", c.get("text") or "").strip()
    if len(text) > max_chars:
        text = text[:max_chars] + "…"
    return "〔来源：%s〕%s" % (src, text)


# 参考块敏感内容守卫：用户没问到时跳过高敏感原文块，避免上游内容审核把整条请求拦掉
_REF_SENS_RE = re.compile(r"文化大革命|文革|红卫兵|大字报|批斗|走资派|保皇派|造反派|牛鬼蛇神|武斗|反右|右派")


def _ref_chunk_blocked(chunk, query):
    if _REF_SENS_RE.search(query or ""):
        return False
    return bool(_REF_SENS_RE.search((chunk or {}).get("text") or ""))


def _bigrams(text):
    t = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", " ", text or "")
    out = set()
    for seg in t.split():
        if len(seg) >= 2:
            for i in range(len(seg) - 1):
                out.add(seg[i:i + 2])
    return out


def _format_overview_chunk(c, cap, anchor):
    """总览意图的块摘录：有证据锚点时优先展示锚点附近的 cap 字窗口。"""
    line = _format_source_chunk(c, cap)
    if not anchor:
        return line
    body = re.sub(r"\s+", " ", c.get("text") or "").strip()
    if anchor in body[:min(cap, len(body))]:
        return line
    pos = body.find(anchor)
    if pos < 0:
        return line
    start = max(0, pos - 30)
    snip = ("…" if start > 0 else "") + body[start:start + cap]
    if start + cap < len(body):
        snip += "…"
    prefix = line.split("〕", 1)[0] + "〕"
    return prefix + snip


def _build_graph_reference(kb, hits, gr, max_chars, query=""):
    """把图谱候选 chunk 与 TF-IDF hits 按 id 去重合并，套硬预算。返回 (text, meta) 或 None。"""
    id_map = {}
    for c in kb.chunks:
        if isinstance(c, dict) and c.get("id") is not None:
            try:
                id_map[int(c["id"])] = c
            except Exception:  # noqa: BLE001
                continue
    graph_chunks = []
    seen = set()
    for cid in gr.get("chunk_ids") or []:
        try:
            ci = int(cid)
        except Exception:  # noqa: BLE001
            continue
        c = id_map.get(ci)
        if c is not None and ci not in seen:
            if _ref_chunk_blocked(c, query):
                continue
            seen.add(ci)
            graph_chunks.append(c)
    if not graph_chunks:
        return None
    # 图谱候选与 TF-IDF 命中联合重排：图谱位置分 + TF-IDF 位置分 + 查询实词 bigram 与块全文重叠
    qgrams = set(gr.get("qgrams") or [])
    for w in gr.get("wanted") or []:
        for kw in BIO_WANT_EXTRA.get(w, ()):
            for i in range(len(kw) - 1):
                qgrams.add(kw[i:i + 2])
    g_bonus = (2.5, 2.0, 1.5, 1.0, 0.5, 0.25)
    if gr.get("intent") == "overview":
        # 总览意图以图谱的关系块为主，TF-IDF 命中只作补充
        g_bonus = tuple(x + 1.5 for x in g_bonus)
    h_bonus = (1.5, 1.0, 0.7, 0.4, 0.2, 0.1)
    cands = {}
    for i, c in enumerate(graph_chunks):
        try:
            cid = int(c["id"])
        except Exception:  # noqa: BLE001
            continue
        cands[cid] = {"chunk": c, "base": g_bonus[i] if i < len(g_bonus) else 0.1, "gidx": i, "hidx": 99}
    for i, h in enumerate(hits or []):
        hid = h.get("id")
        try:
            hik = int(hid)
        except Exception:  # noqa: BLE001
            hik = hid
        if hik in seen:
            continue
        hchunk = id_map.get(hik, h) if isinstance(hik, int) else h
        if _ref_chunk_blocked(hchunk, query):
            continue
        base = h_bonus[i] if i < len(h_bonus) else 0.05
        if hik in cands:
            cands[hik]["base"] += base
            cands[hik]["hidx"] = min(cands[hik]["hidx"], i)
        else:
            cands[hik] = {"chunk": hchunk, "base": base, "gidx": 99, "hidx": i}
    ordered = []
    for cid, info in cands.items():
        try:
            txt = info["chunk"].get("text") or ""
            ov = len(qgrams & _bigrams(txt))
            sc = info["base"] + min(ov, 6)
        except Exception:  # noqa: BLE001
            sc = info["base"]
        try:
            ck = int(cid)
        except Exception:  # noqa: BLE001
            ck = 10 ** 9
        ordered.append((-sc, -info["base"], info["gidx"], info["hidx"], ck, info["chunk"]))
    ordered.sort(key=lambda x: x[:5])
    merged = [x[5] for x in ordered]

    titles = gr.get("default_titles") or []
    map_line = ""
    if titles:
        pairs = ["%s＝%s" % (d.get("alias"), d.get("target"))
                 for d in titles if d.get("alias") and d.get("target")]
        if pairs:
            map_line = "〔本问称谓：%s〕" % "；".join(pairs)

    clues = gr.get("clues") or []

    def build_clue(selected=None):
        lines = []
        total = len(BIO_CLUE_HEADER)
        for c in clues:
            cids = []
            for x in c.get("chunk_ids") or []:
                try:
                    xi = int(x)
                except Exception:  # noqa: BLE001
                    continue
                if selected is not None and xi not in selected:
                    continue
                cids.append(xi)
            if not cids:
                continue
            line = "• %s（片段 %s）" % (c.get("text") or "", "、".join("#%d" % x for x in cids))
            if total + 1 + len(line) > BIO_CLUE_MAX_CHARS:
                break
            lines.append(line)
            total += 1 + len(line)
        if not lines:
            return ""
        return BIO_CLUE_HEADER + "\n" + "\n".join(lines)

    # 线索区固定按上限（200 字）预留，保证原文块 ≤ BIO_TOTAL_CHARS - 200（即 ≤1800 字）
    is_overview = gr.get("intent") == "overview"
    ov_note = BIO_OVERVIEW_NOTE if is_overview else ""
    reserved = (len(map_line) + (1 if map_line else 0) + (len(ov_note) + 1 if ov_note else 0) +
                BIO_CLUE_MAX_CHARS + 1)
    remaining = max(0, BIO_TOTAL_CHARS - reserved)
    chunk_lines = []
    selected_ids = []
    anchors = gr.get("anchors") or {}
    per_cap = min(max_chars, 240) if is_overview else max_chars
    for c in merged[:BIO_MAX_CHUNKS]:
        if is_overview:
            cid = c.get("id")
            try:
                anc = anchors.get(int(cid)) or anchors.get(cid) or ""
            except Exception:  # noqa: BLE001
                anc = ""
            anc = re.sub(r"\s+", " ", anc).strip()
            line = _format_overview_chunk(c, per_cap, anc)
            if len(line) + 1 > remaining:
                prefix = line.split("〕", 1)[0] + "〕"
                room = remaining - len(prefix) - 2
                if room < 30:
                    break
                body = re.sub(r"\s+", " ", c.get("text") or "").strip()
                if anc and anc not in body[:room]:
                    pos = body.find(anc)
                    if pos > 0:
                        body = "…" + body[max(0, pos - 30):]
                line = prefix + body[:room] + "…"
        else:
            line = _format_source_chunk(c, max_chars)
            if len(line) + 1 > remaining:
                prefix = line.split("〕", 1)[0] + "〕"
                room = remaining - len(prefix) - 2
                if room < 30:
                    break
                body = re.sub(r"\s+", " ", c.get("text") or "").strip()
                line = prefix + body[:room] + "…"
        chunk_lines.append(line)
        remaining -= len(line) + 1
        try:
            selected_ids.append(int(c.get("id")))
        except Exception:  # noqa: BLE001
            selected_ids.append(c.get("id"))
    if not chunk_lines:
        return None
    selected_set = set(selected_ids)
    clue_final = build_clue(selected_set)

    # 同章节目录：仅当预算还有余量时附加
    catalog_line = ""
    try:
        top = merged[0]
        tbook = (top.get("book") or "中国梅花桩文武大法").strip()
        tchap = (top.get("chapter") or "").strip()
        if tchap:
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
                cand = "〔同章节目录：《%s》%s：%s〕" % (tbook, tchap, "；".join(secs))
                used = len("\n".join([x for x in [map_line, ov_note, clue_final] + chunk_lines if x]))
                if used + 1 + len(cand) <= BIO_TOTAL_CHARS:
                    catalog_line = cand
    except Exception:  # noqa: BLE001
        catalog_line = ""
    lines = [x for x in ([map_line, ov_note] + ([clue_final] if clue_final else []) + chunk_lines +
                         ([catalog_line] if catalog_line else [])) if x]
    ref_text = "\n".join(lines)
    meta = {
        "graph_ids": [int(c["id"]) for c in graph_chunks if int(c["id"]) in selected_set],
        "merged_ids": selected_ids,
        "clue_chars": len(clue_final),
        "title_default_used": [d.get("alias") for d in titles if d.get("alias")],
        "has_catalog": bool(catalog_line),
        "overview_note": bool(ov_note),
    }
    return ref_text, meta

def reference_for(query, k=3, max_chars=520, private=False, trace_id=None):
    """返回给 LLM 的检索参考文本；无命中/不该查时返回空串。"""
    hits = search(query, k=k, private=private, trace_id=trace_id)
    gr = _graph_recall(query, private=private, trace_id=trace_id)
    if gr and gr.get("chunk_ids"):
        kb = _kb()
        if kb is not None:
            built = _build_graph_reference(kb, hits, gr, max_chars, query=query)
            if built is not None:
                ref_text, meta = built
                if trace_id:
                    trace.emit(trace_id, "graph", ran=True,
                               entities=gr.get("entities") or [],
                               default_titles=gr.get("default_titles") or [],
                               unresolved_titles=gr.get("unresolved_titles") or [],
                               intent=gr.get("intent") or "none",
                               wanted=gr.get("wanted") or [],
                               candidate_ids=gr.get("chunk_ids") or [],
                               clues=len(gr.get("clues") or []),
                               ms=gr.get("ms"))
                    trace.emit(trace_id, "reference", hits=len(hits), chars=len(ref_text),
                               max_chars=max_chars, has_ref=bool(ref_text),
                               has_catalog=meta.get("has_catalog", False),
                               ids=[h.get("id") for h in hits],
                               graph_used=True,
                               graph_ids=meta.get("graph_ids", []),
                               merged_ids=meta.get("merged_ids", []),
                               total_chars=len(ref_text),
                               clue_chars=meta.get("clue_chars", 0),
                               title_default_used=meta.get("title_default_used", []))
                return ref_text
    if not hits:
        trace.emit(trace_id, "reference", hits=0, chars=0, max_chars=max_chars,
                   has_ref=False, ids=[])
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
    catalog_added = False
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
                catalog_added = True
    except Exception:  # noqa: BLE001
        pass
    ref_text = "\n".join(lines)
    trace.emit(trace_id, "reference", hits=len(hits), chars=len(ref_text),
               max_chars=max_chars, has_ref=bool(ref_text),
               has_catalog=catalog_added, ids=[h.get("id") for h in hits])
    return ref_text
