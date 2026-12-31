# -*- coding: utf-8 -*-
"""传记知识图谱召回（纯 Python 标准库，不依赖第三方包）。

图谱数据与 corpus.jsonl 同目录：bio_graph.json（实体/边/查询侧别名）+
bio_graph_stamp.json（corpus sha256、行数、书 id 区间）。运行时只做：
查询侧别名链接 → 规则意图 → 1–2 跳 → 候选 chunk_id / 高置信线索；
不改动原文，不回写任何文件。实体名与别名表全部在数据文件里，代码不含真实姓名。
"""
import hashlib
import json
import os
import re
import time

OFF_VALUES = ("0", "off", "false", "no", "disable", "disabled")
EVENT_REL = "事件"
SPOUSE_REL = "配偶"
MASTER_REL = "师父"

# 关系词 → (规范谓词, 同义说法)。规范谓词与图谱 edges[].r 对齐。
_WANT_DEFS = [
    ("妻子", ["妻子", "夫人", "老婆", "太太"]),
    ("丈夫", ["丈夫", "老公"]),
    ("师父", ["师父", "师傅", "老师"]),
    ("弟子", ["弟子", "徒弟", "学生", "门下"]),
    ("女儿", ["女儿", "闺女"]),
    ("儿子", ["儿子"]),
    ("父亲", ["父亲", "爸爸"]),
    ("母亲", ["母亲", "妈妈"]),
    ("祖父", ["祖父", "爷爷"]),
    ("孙", ["孙", "孙子", "孙女"]),
    ("作传", ["作传"]),
]
_DISPLAY_KW = {
    "夫人": "妻子", "老婆": "妻子", "太太": "妻子", "老公": "丈夫",
    "师傅": "师父", "老师": "师父", "徒弟": "弟子", "学生": "弟子",
    "门下": "弟子", "闺女": "女儿", "爸爸": "父亲", "妈妈": "母亲",
    "爷爷": "祖父",
}
_DEFAULT_WORD = {
    "配偶": "妻子", "师父": "师父", "女儿": "女儿", "儿子": "儿子",
    "父亲": "父亲", "母亲": "母亲", "祖父": "祖父", "孙": "孙", "作传": "作传",
}

# 常见姓氏：裸称谓紧跟姓氏（如「冯老师」「王师傅」）时不启用默认映射，标 unresolved
_COMMON_SURNAMES = set(
    "王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗郑梁宋唐许韩冯邓曹彭曾萧田董袁潘于蒋蔡余杜叶"
    "程苏魏吕丁任沈姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱江尹薛闫段雷侯龙史陶黎贺顾毛"
    "郝龚邵万钱严覃武戴莫孔汤"
)
# 称谓前两字若是这些常见词，前一字不按姓氏处理（如「关于老师」「谢谢老师」「历史老师」）
_SURNAME_PREFIX_WORDS = {
    "关于", "对于", "由于", "至于", "明白", "对方", "习武", "练武", "谢谢", "感谢",
    "担任", "其余", "课程", "历史", "请问", "请教", "告诉", "询问", "致敬", "别的",
    "这是", "那是", "我的", "你的", "他的", "她的", "一位", "哪位", "这位", "那位",
}

# 单实体泛问（人物关系/家庭/介绍/生平）走总览意图
_OVERVIEW_RE = re.compile(r"(人物关系|关系网|关系图|家庭|家人|亲人|亲属|家属|家世)")
# 总览时关系类型的展示优先级（身份关系在前，作传在后）
_REL_PRIORITY = {"配偶": 0, "师父": 1, "弟子": 2, "父亲": 3, "母亲": 4, "女儿": 5, "儿子": 6,
                 "子女": 6, "祖父": 7, "孙": 8, "作传": 9}

_STOP_RE = re.compile(
    "(是谁|什么|怎么样|怎么|怎样|请问|一下|介绍|讲讲|说说|关于|哪个|哪些|哪一年|"
    "在哪里|哪里|哪儿|多少年|多少岁|多少|几个|几位|几次|多久|多长时间|什么时候|"
    "何时|哪年|找下|吗|呢|啊|呀|吧|的|了|是|和|与|跟|及|在|有|谁|哪|请|问)"
)
_NUM_YEAR_Q = re.compile(r"(多少年|几年|多少岁|多长时间|多久)")
_COUNT_Q = re.compile(r"(几个|几位|几次|多少个|多少回)")
_YEAR_Q = re.compile(r"(哪一年|哪年|什么时候|何时|几几年)")
_HAS_YEAR = re.compile(r"([0-9０-９]+\s*年|[一二三四五六七八九十百零〇]+年|民国|光绪|宣统|乾隆|嘉庆|道光|咸丰|同治)")
_HAS_NUM = re.compile(r"[0-9０-９]+|[一二三四五六七八九十百千万亿两]+|[四人]个")


def is_enabled(env=None):
    v = env if env is not None else os.environ.get("BIO_GRAPH", "on")
    return str(v).strip().lower() not in OFF_VALUES


def load_graph(kb_dir):
    """加载并校验图谱。返回 (BioGraph, None) 或 (None, 原因)。"""
    gp = os.path.join(kb_dir, "bio_graph.json")
    sp = os.path.join(kb_dir, "bio_graph_stamp.json")
    cp = os.path.join(kb_dir, "corpus.jsonl")
    if not os.path.exists(gp):
        return None, "missing_graph"
    if not os.path.exists(sp):
        return None, "missing_stamp"
    try:
        stamp = json.load(open(sp, encoding="utf-8"))
        data = json.load(open(gp, encoding="utf-8"))
    except Exception:
        return None, "bad_json"
    try:
        h = hashlib.sha256()
        with open(cp, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        sha = h.hexdigest()
    except Exception:
        return None, "missing_corpus"
    if stamp.get("corpus_sha256") != sha:
        return None, "stamp_sha_mismatch"
    try:
        lines = 0
        ids = {}
        with open(cp, encoding="utf-8") as f:
            for line in f:
                lines += 1
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                b = r.get("book")
                if b:
                    ids.setdefault(b, []).append(int(r.get("id", lines - 1)))
    except Exception:
        return None, "missing_corpus"
    if int(stamp.get("corpus_lines", -1)) != lines:
        return None, "stamp_lines_mismatch"
    try:
        for b, rng in (stamp.get("books") or {}).items():
            got = ids.get(b) or []
            if not got:
                return None, "stamp_books_mismatch"
            if int(rng.get("count", len(got))) != len(got):
                return None, "stamp_books_mismatch"
            if "min" in rng and int(rng["min"]) != min(got):
                return None, "stamp_books_mismatch"
            if "max" in rng and int(rng["max"]) != max(got):
                return None, "stamp_books_mismatch"
    except Exception:
        return None, "stamp_books_mismatch"
    try:
        return BioGraph(data), None
    except Exception:
        return None, "bad_graph"


def _qgrams(text):
    t = _STOP_RE.sub(" ", text or "")
    grams = set()
    for seg in re.split(r"\s+", t):
        seg = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", seg)
        if len(seg) >= 2:
            for i in range(len(seg) - 1):
                grams.add(seg[i:i + 2])
    return grams


def _edge_text(e):
    return " ".join([e.get("o") or "", e.get("evidence") or "",
                     e.get("chapter") or "", e.get("section") or ""])


def _match_wanted(e, eset, wanted):
    """返回 (显示词, 左侧实体, 右侧实体) 或 None。"""
    r = e.get("r")
    for w in wanted:
        word = w["word"]
        if word in ("妻子", "丈夫"):
            if r == SPOUSE_REL and (e["s"] in eset or e["o"] in eset):
                ent = e["s"] if e["s"] in eset else e["o"]
                other = e["o"] if ent == e["s"] else e["s"]
                return word, ent, other
        elif word == "师父":
            if r == MASTER_REL and e["s"] in eset:
                return word, e["s"], e["o"]
        elif word == "弟子":
            if r == MASTER_REL and e["o"] in eset:
                return word, e["o"], e["s"]
        elif word in ("女儿", "儿子"):
            if r == word and e["s"] in eset:
                return word, e["s"], e["o"]
        elif word in ("父亲", "母亲"):
            if r == word and e["s"] in eset:
                return word, e["s"], e["o"]
            if r in ("女儿", "儿子") and e["o"] in eset:
                return word, e["o"], e["s"]
        elif word == "祖父":
            if r == "祖父" and e["s"] in eset:
                return word, e["s"], e["o"]
        elif word in ("孙", "孙子", "孙女"):
            if r == "祖父" and e["o"] in eset:
                return word, e["o"], e["s"]
            if r == "孙" and e["s"] in eset:
                return word, e["s"], e["o"]
        elif word == "作传":
            if r == "作传" and (e["s"] in eset or e["o"] in eset):
                ent = e["s"] if e["s"] in eset else e["o"]
                other = e["o"] if ent == e["s"] else e["s"]
                return word, ent, other
    return None


class BioGraph:
    def __init__(self, data):
        self.data = data or {}
        self.edges = []
        for e in self.data.get("edges") or []:
            if not isinstance(e, dict):
                continue
            if not e.get("s") or not e.get("o") or e.get("chunk_id") is None:
                continue
            self.edges.append(e)
        self.aliases = [a for a in (self.data.get("query_aliases") or []) if a.get("alias")]
        self.specific = sorted([a for a in self.aliases if not a.get("default")],
                               key=lambda a: -len(a["alias"]))
        self.defaults = sorted([a for a in self.aliases if a.get("default")],
                               key=lambda a: -len(a["alias"]))
        self.adj = {}
        self._egrams = []
        self._groups = {}
        # 已知性别线索：某人是某人的母亲/父亲（用于过滤反推时的性别冲突）
        self._mothers = {e["o"] for e in self.edges if e.get("r") == "母亲"}
        self._fathers = {e["o"] for e in self.edges if e.get("r") == "父亲"}
        for idx, e in enumerate(self.edges):
            self.adj.setdefault(e["s"], []).append((idx, 1))
            if e.get("r") != EVENT_REL and e["o"] != e["s"]:
                self.adj.setdefault(e["o"], []).append((idx, -1))
            self._egrams.append(_qgrams(_edge_text(e)))
            key = (e["s"], e.get("r"), e["o"])
            g = self._groups.setdefault(key, {"chunk_ids": [], "conf": "low"})
            try:
                cid = int(e["chunk_id"])
            except Exception:
                continue
            if cid not in g["chunk_ids"]:
                g["chunk_ids"].append(cid)
            if e.get("conf") == "high":
                g["conf"] = "high"

    # ------------------------------------------------------------ 链接
    def link(self, query):
        q = query or ""
        n = len(q)
        taken = [False] * n
        ents = []
        ent_set = set()
        spans = []

        def add_ent(target):
            if target not in ent_set:
                ent_set.add(target)
                ents.append(target)

        for a in self.specific:
            al = a["alias"]
            L = len(al)
            start = 0
            while True:
                i = q.find(al, start)
                if i < 0:
                    break
                j = i + L
                if any(taken[i:j]):
                    start = i + 1
                    continue
                for k in range(i, j):
                    taken[k] = True
                spans.append((i, j, a))
                add_ent(a["target"])
                start = j
        default_titles = []
        unresolved = []
        has_specific = bool(ents)
        for a in self.defaults:
            al = a["alias"]
            L = len(al)
            start = 0
            while True:
                i = q.find(al, start)
                if i < 0:
                    break
                j = i + L
                if any(taken[i:j]):
                    start = i + 1
                    continue
                prev = q[i - 1] if i > 0 else ""
                prev2 = q[i - 2:i] if i >= 2 else ""
                for k in range(i, j):
                    taken[k] = True
                if (prev == "的" or has_specific or
                        (prev in _COMMON_SURNAMES and prev2 not in _SURNAME_PREFIX_WORDS)):
                    unresolved.append(al)
                else:
                    default_titles.append({"alias": al, "target": a["target"]})
                    add_ent(a["target"])
                spans.append((i, j, a))
                start = j
        return {"entities": ents, "spans": spans, "default_titles": default_titles,
                "unresolved_titles": unresolved, "taken": taken}

    def _detect_wanted(self, residual):
        t = residual or ""
        used = [False] * len(t)
        hits = []
        cands = []
        for word, kws in _WANT_DEFS:
            for kw in kws:
                cands.append((kw, word))
        cands.sort(key=lambda x: -len(x[0]))
        for kw, word in cands:
            start = 0
            while True:
                i = t.find(kw, start)
                if i < 0:
                    break
                j = i + len(kw)
                if any(used[i:j]):
                    start = i + 1
                    continue
                for k in range(i, j):
                    used[k] = True
                hits.append({"kpos": i, "word": _DISPLAY_KW.get(kw, word)})
                start = j
        hits.sort(key=lambda h: h["kpos"])
        return hits

    # ------------------------------------------------------------ 打分
    def _num_boost(self, query, etext):
        b = 0.0
        if _NUM_YEAR_Q.search(query) and _HAS_YEAR.search(etext):
            b += 1.5
        if _YEAR_Q.search(query) and _HAS_YEAR.search(etext):
            b += 1.0
        if _COUNT_Q.search(query) and _HAS_NUM.search(etext):
            b += 0.8
        return b

    def _conf_rank(self, idx):
        return 1 if self.edges[idx].get("conf") == "high" else 0

    # ------------------------------------------------------------ 召回
    def recall(self, query):
        t0 = time.time()
        q = query or ""
        lk = self.link(q)
        ents = lk["entities"]
        out = {"entities": ents, "default_titles": lk["default_titles"],
               "unresolved_titles": lk["unresolved_titles"], "intent": "none",
               "wanted": [], "chunk_ids": [], "clues": [], "ms": 0.0}
        if not ents:
            out["ms"] = round((time.time() - t0) * 1000, 2)
            return out
        taken = lk["taken"]
        residual = "".join(" " if taken[i] else ch for i, ch in enumerate(q))
        wanted = self._detect_wanted(residual)
        for t in lk["unresolved_titles"]:
            if t in ("老师", "师父", "师傅"):
                w = {"word": "师父"}
                if w not in wanted:
                    wanted.append(w)
            elif t == "师爷":
                w = {"word": "师爷"}
                if w not in wanted:
                    wanted.append(w)
        out["wanted"] = [w["word"] for w in wanted]
        qgrams = _qgrams(residual)
        out["qgrams"] = sorted(qgrams)
        eset = set(ents)

        incident = []
        seen = set()
        for ent in ents:
            for idx, side in self.adj.get(ent, []):
                if idx not in seen:
                    seen.add(idx)
                    incident.append(idx)

        def score_idx(idx, bonus=0.0):
            ov = len(qgrams & self._egrams[idx])
            sc = bonus + min(ov, 6) * 1.0 + (0.5 if self._conf_rank(idx) else 0.0)
            sc += self._num_boost(q, _edge_text(self.edges[idx]))
            return sc

        def sort_items(items):
            items.sort(key=lambda it: (-it.get("score", 0.0), -self._conf_rank(it["idx"]),
                                       int(self.edges[it["idx"]]["chunk_id"])))
            return items

        # 1) 明确问「X 的 妻子/师父/弟子/...」
        if wanted:
            matched = []
            for idx in incident:
                m = _match_wanted(self.edges[idx], eset, wanted)
                if m:
                    word, left, right = m
                    # 反推父母时用已知性别过滤（如已知某人是母亲，不当作父亲）
                    if word in ("父亲", "母亲") and (self.edges[idx].get("r") in ("女儿", "儿子")):
                        if word == "父亲" and right in self._mothers:
                            continue
                        if word == "母亲" and right in self._fathers:
                            continue
                    matched.append({"idx": idx, "word": word, "left": left, "right": right,
                                    "score": score_idx(idx, 5.0)})
            if matched:
                out["intent"] = "relation"
                self._fill(out, sort_items(matched))
                out["ms"] = round((time.time() - t0) * 1000, 2)
                return out
            if any(w["word"] == "师爷" for w in wanted):
                chains = self._master_chain(ents)
                if chains:
                    out["intent"] = "relation"
                    cids = []
                    for ch in chains:
                        for c in ch["chunk_ids"]:
                            if c not in cids:
                                cids.append(c)
                    out["chunk_ids"] = cids[:6]
                    out["ms"] = round((time.time() - t0) * 1000, 2)
                    return out

        # 2) 两个实体之间的关系
        if len(ents) >= 2:
            cross = []
            for idx in incident:
                e = self.edges[idx]
                if e.get("r") != EVENT_REL and e["s"] in eset and e["o"] in eset:
                    cross.append({"idx": idx, "score": score_idx(idx, 8.0)})
                elif e.get("r") == EVENT_REL and e["s"] in eset:
                    others = [x for x in ents if x != e["s"]]
                    blob = (e.get("o") or "") + " " + (e.get("evidence") or "")
                    if any(x and x in blob for x in others):
                        cross.append({"idx": idx, "score": score_idx(idx, 6.0)})
            if cross:
                out["intent"] = "relation"
                self._fill(out, sort_items(cross))
                out["ms"] = round((time.time() - t0) * 1000, 2)
                return out
            paths = self._two_hop(ents)
            if paths:
                out["intent"] = "relation"
                out["chunk_ids"] = paths[:6]
                out["ms"] = round((time.time() - t0) * 1000, 2)
                return out

        # 2.5) 单实体泛问人物关系（如「XX的人物关系」「介绍一下XX」）：
        # 汇总该实体全部非事件关系组，按关系类型轮转取块；高置信组出线索，低置信只扩召回
        if not wanted and _OVERVIEW_RE.search(residual):
            best = {}
            gchunk = {}
            gfull = {}
            for idx in incident:
                e = self.edges[idx]
                if e.get("r") == EVENT_REL:
                    continue
                key = (e["s"], e.get("r"), e["o"])
                sc = 2.0 if e.get("conf") == "high" else 1.0
                ov = len(qgrams & self._egrams[idx])
                sc += 0.2 * min(ov, 3)
                cur = best.get(key)
                if cur is None or sc > cur["score"]:
                    best[key] = {"idx": idx, "score": sc}
                try:
                    cid = int(e["chunk_id"])
                except Exception:  # noqa: BLE001
                    continue
                cc = gchunk.setdefault(key, {})
                cc[cid] = max(cc.get(cid, 0), ov)
                o_name = e.get("o") or ""
                if o_name and o_name in (e.get("evidence") or ""):
                    gfull.setdefault(key, set()).add(cid)
            if best:
                def _oref(key):
                    s, r, o = key
                    if r == MASTER_REL:
                        return "师父" if s in eset else "弟子"
                    if r == SPOUSE_REL:
                        return "配偶"
                    if s in eset:
                        return r
                    return {"父亲": "子女", "母亲": "子女", "女儿": "子女", "儿子": "子女",
                            "祖父": "孙", "孙": "祖父"}.get(r, r)

                items = list(best.values())
                for it in items:
                    e = self.edges[it["idx"]]
                    it["_key"] = (e["s"], e.get("r"), e["o"])
                items.sort(key=lambda it: (
                    _REL_PRIORITY.get(_oref(it["_key"]), 10),
                    0 if self.edges[it["idx"]].get("conf") == "high" else 1,
                    -it["score"],
                    int(self.edges[it["idx"]]["chunk_id"])))
                cids = []

                def _add(c):
                    try:
                        c = int(c)
                    except Exception:  # noqa: BLE001
                        return
                    if c not in cids:
                        cids.append(c)

                def _gchunks(key):
                    d = gchunk.get(key) or {}
                    named = gfull.get(key) or ()
                    return sorted(d.keys(), key=lambda c: (0 if c in named else 1, -d.get(c, 0), c))

                # 第一轮：每种关系类型取 1 组 1 块；第二轮补其余组；第三轮补高置信组第二块
                taken_types = set()
                used_groups = set()
                for it in items:
                    if len(cids) >= 6:
                        break
                    dr = _oref(it["_key"])
                    if dr in taken_types:
                        continue
                    chs = _gchunks(it["_key"])
                    if not chs:
                        continue
                    taken_types.add(dr)
                    used_groups.add(it["_key"])
                    _add(chs[0])
                for it in items:
                    if len(cids) >= 6:
                        break
                    if it["_key"] in used_groups:
                        continue
                    chs = _gchunks(it["_key"])
                    if not chs:
                        continue
                    used_groups.add(it["_key"])
                    _add(chs[0])
                for it in items:
                    if len(cids) >= 6:
                        break
                    if self.edges[it["idx"]].get("conf") != "high":
                        continue
                    for c in _gchunks(it["_key"])[1:]:
                        if len(cids) >= 6:
                            break
                        _add(c)
                cids = cids[:6]
                out["intent"] = "overview"
                out["chunk_ids"] = cids
                cset = set(cids)
                # 每个入选块附一条关系证据锚点，供参考块按锚点截取更贴题的片段
                anchors = {}
                anchor_rank = {}
                for idx in incident:
                    e = self.edges[idx]
                    if e.get("r") == EVENT_REL:
                        continue
                    try:
                        cid = int(e["chunk_id"])
                    except Exception:  # noqa: BLE001
                        continue
                    ev = (e.get("evidence") or "").strip()
                    if cid not in cset or not ev:
                        continue
                    # 优先用「查询实体作主语、且是关系边」的证据做锚点
                    rk = 0 if (e.get("s") in eset and e.get("r") in _DEFAULT_WORD) else 1
                    if cid not in anchors or rk < anchor_rank.get(cid, 9):
                        anchors[cid] = ev
                        anchor_rank[cid] = rk
                if anchors:
                    out["anchors"] = anchors
                clues = []
                total = 0
                for g0 in self._clue_groups(items):
                    gc = [c for c in sorted(g0["chunk_ids"]) if c in cset]
                    if not gc:
                        continue
                    if len(clues) >= 3 or total + len(g0["text"]) > 160:
                        break
                    clues.append({"text": g0["text"], "chunk_ids": gc})
                    total += len(g0["text"])
                out["clues"] = clues
                out["ms"] = round((time.time() - t0) * 1000, 2)
                return out

        # 3) 关键词重叠（事件/通用）
        scored = []
        for idx in incident:
            if len(qgrams & self._egrams[idx]) > 0:
                scored.append({"idx": idx, "score": score_idx(idx)})
        if scored:
            sort_items(scored)
            top_rel = [self.edges[x["idx"]].get("r") for x in scored[:3]]
            out["intent"] = "event" if any(r == EVENT_REL for r in top_rel) else "general"
            self._fill(out, scored, clues_enabled=False)
            out["ms"] = round((time.time() - t0) * 1000, 2)
            return out

        # 4) 兜底：只取非事件关系边（避免只因名字撞上就被塞入无关传记事件块）
        fb = []
        for idx in incident:
            e = self.edges[idx]
            if e.get("r") == EVENT_REL:
                continue
            base = 1.0 if e.get("conf") == "high" else 0.2
            fb.append({"idx": idx, "score": base + 0.5})
        sort_items(fb)
        out["intent"] = "general"
        self._fill(out, fb[:3])
        out["ms"] = round((time.time() - t0) * 1000, 2)
        return out

    def _master_chain(self, ents):
        chains = []
        eset = set(ents)
        for ent in ents:
            for idx1, _side in self.adj.get(ent, []):
                e1 = self.edges[idx1]
                if e1.get("r") != MASTER_REL or e1.get("s") != ent:
                    continue
                mid = e1["o"]
                for idx2, _s2 in self.adj.get(mid, []):
                    e2 = self.edges[idx2]
                    if e2.get("r") == MASTER_REL and e2.get("s") == mid:
                        cids = [int(e1["chunk_id"]), int(e2["chunk_id"])]
                        chains.append({"chunk_ids": cids})
        # 优先高置信边组合
        chains.sort(key=lambda c: (-sum(1 for e in self.edges if e.get("chunk_id") in c["chunk_ids"] and e.get("conf") == "high"), c["chunk_ids"]))
        return chains

    def _two_hop(self, ents):
        maps = []
        for ent in ents:
            m = {}
            for idx, _side in self.adj.get(ent, []):
                e = self.edges[idx]
                if e.get("r") == EVENT_REL:
                    continue
                other = e["o"] if e["s"] == ent else e["s"]
                m.setdefault(other, []).append(idx)
            maps.append(m)
        if len(maps) < 2:
            return []
        cids = []
        for mid in (set(maps[0]) & set(maps[1])):
            for i1 in maps[0][mid]:
                for i2 in maps[1][mid]:
                    for c in (self.edges[i1]["chunk_id"], self.edges[i2]["chunk_id"]):
                        try:
                            c = int(c)
                        except Exception:
                            continue
                        if c not in cids:
                            cids.append(c)
        return cids

    def _clue_groups(self, items):
        """把匹配到的非事件边汇总成线索组；同文本线索（含正反两种问法）合并块列表。"""
        groups = []
        by_text = {}
        seen = set()
        for it in items:
            e = self.edges[it["idx"]]
            if e.get("r") == EVENT_REL:
                continue
            key = (e["s"], e.get("r"), e["o"])
            g = self._groups.get(key)
            if not g or g["conf"] != "high" or key in seen:
                continue
            seen.add(key)
            if it.get("word") and it.get("left") and it.get("right"):
                text = "%s —%s→ %s" % (it["left"], it["word"], it["right"])
            else:
                word = _DEFAULT_WORD.get(e.get("r"), e.get("r") or "")
                text = "%s —%s→ %s" % (e["s"], word, e["o"])
            cid = e.get("chunk_id")
            try:
                cid = int(cid)
            except Exception:
                cid = None
            try:
                sc = float(it.get("score") or 0.0)
            except Exception:
                sc = 0.0
            if text in by_text:
                g0 = by_text[text]
                for c in g["chunk_ids"]:
                    if c not in g0["chunk_ids"]:
                        g0["chunk_ids"].append(c)
                if cid is not None:
                    g0["chunk_scores"][cid] = max(g0["chunk_scores"].get(cid, -1e9), sc)
                continue
            cs = {}
            if cid is not None:
                cs[cid] = sc
            entry = {"key": key, "text": text, "chunk_ids": list(g["chunk_ids"]),
                     "chunk_scores": cs}
            by_text[text] = entry
            groups.append(entry)
        return groups

    def _fill(self, out, items, clues_enabled=True):
        groups = self._clue_groups(items) if clues_enabled else []
        cids = []

        def add(c):
            try:
                c = int(c)
            except Exception:
                return
            if c not in cids:
                cids.append(c)

        # 线索组优先占块：每组取与查询最相关的 2 个证据块（分数相同按 chunk_id 靠前），
        # 避免同一关系支持块很多时把预算吃光、挤掉其他候选
        for g in groups:
            cs = g.get("chunk_scores") or {}
            ordered = sorted(g["chunk_ids"], key=lambda c: (-cs.get(int(c), -1e9), int(c)))
            for c in ordered[:2]:
                add(c)
        for it in items:
            add(self.edges[it["idx"]]["chunk_id"])
            for c in it.get("extra_cids") or []:
                add(c)
        cids = cids[:6]
        clues = []
        for g in groups:
            gc = [c for c in sorted(g["chunk_ids"]) if c in cids]
            if not gc:
                continue
            clues.append({"text": g["text"], "chunk_ids": gc})
        # 线索最多 3 条、文字总长 ≤160
        kept = []
        total = 0
        for c in clues:
            if len(kept) >= 3:
                break
            if total + len(c["text"]) > 160:
                break
            kept.append(c)
            total += len(c["text"])
        out["chunk_ids"] = cids
        out["clues"] = kept
        return out
