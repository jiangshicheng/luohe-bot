# -*- coding: utf-8 -*-
"""在《中国梅花桩文武大法》知识库上做检索，供写会议纪要时核对拳理、术语与引文。

设计目标：**能直接嵌进生成脚本里调用**，也能当命令行工具单独用。

    from kb_search import KnowledgeBase
    kb = KnowledgeBase()                       # 懒加载，秒开
    hits = kb.search('以武治心 摒除杂念', k=5)
    for h in hits:
        print(h['chapter'], h['section'], '|', h['score'])
        print(h['text'][:200])

命令行：
    python3 kb_search.py "以武治心"
    python3 kb_search.py "真意泓浓" -k 3 --full
    python3 kb_search.py --chapters      # 列出章节目录
"""

import argparse
import io
import json
import math
import os
import re

import numpy as np

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("LUOHE_DATA_DIR") or _BASE_DIR
KB_DIR = os.path.join(DATA_DIR, 'knowledge', '梅花桩文武大法')


def tokenize(text):
    """与 build_knowledge.py 保持一致——分词器不一致会让索引错位。"""
    import jieba
    try:
        jieba.setLogLevel(60)      # 静默启动日志，避免污染 watch.err
    except Exception:
        pass
    toks = []
    for w in jieba.cut(text):
        w = w.strip()
        if not w:
            continue
        if len(w) == 1 and not ('一' <= w <= '鿿'):
            continue
        toks.append(w)
    return toks


_TITLE_PUNCT = re.compile(r'[\s【】《》〈〉「」『』（）()：:·,，。.、\-—…!?！？\[\]]+')
_CHAPTER_PREFIX = re.compile(r'^第[一二三四五六七八九十百\d]+[章节篇]')


def _norm_title(s):
    """标题归一化：去标点空白、去「第X章/节」前缀，方便与问句做子串匹配。"""
    s = _TITLE_PUNCT.sub('', s or '')
    return _CHAPTER_PREFIX.sub('', s)


class KnowledgeBase:
    def __init__(self, kb_dir=KB_DIR):
        self.dir = kb_dir
        self._X = None
        self._vocab = None
        self._chunks = None
        self._idf = None
        self._blobs = None
        self._char_sets = None
        self._titles = None

    # ------------------------------------------------------------ 加载
    def load(self):
        if self._chunks is not None:
            return self
        corpus = os.path.join(self.dir, 'corpus.jsonl')
        index = os.path.join(self.dir, 'index.npz')
        if not os.path.exists(corpus) or not os.path.exists(index):
            raise FileNotFoundError(
                f'知识库未构建：{self.dir}\n先运行 scripts/build_knowledge.py')

        self._chunks = [json.loads(l) for l in io.open(corpus, encoding='utf-8')]
        # 检索用「标题 + 正文」；引文/片段仍只用 text
        self._blobs = []
        for c in self._chunks:
            head = ' '.join(x for x in (c.get('book', ''), c.get('chapter', ''),
                                        c.get('section', ''), c.get('part', '')) if x)
            self._blobs.append(head + '\n' + (c.get('text') or ''))
        self._char_sets = [set(b) for b in self._blobs]
        self._titles = [(_norm_title(c.get('section') or ''), _norm_title(c.get('chapter') or ''))
                        for c in self._chunks]

        z = np.load(index, allow_pickle=True)
        from scipy.sparse import csr_matrix
        self._X = csr_matrix((z['data'], z['indices'], z['indptr']),
                             shape=tuple(z['shape']))
        self._vocab = list(z['vocab'])
        self._pos = {w: i for i, w in enumerate(self._vocab)}
        return self

    @property
    def chunks(self):
        self.load()
        return self._chunks

    # ------------------------------------------------------------ 检索
    def search(self, query, k=5, chapter=None, snippet=False):
        """TF-IDF 余弦检索。中文检索用词袋 + 未登录词回退（子串命中）。

        chapter: 只在该章内检索（模糊匹配章标题，如 '第八章'）。
        snippet: True 时截取命中词附近片段，否则返回整块。
        """
        self.load()
        q_tokens = tokenize(query)

        # —— 词表内 token 组成查询向量
        from scipy.sparse import csr_matrix
        from sklearn.preprocessing import normalize

        cols, vals = {}, {}
        for t in q_tokens:
            i = self._pos.get(t)
            if i is not None:
                cols[i] = cols.get(i, 0) + 1
        if cols:
            idx = np.array(sorted(cols))
            w = np.array([cols[i] for i in idx], dtype=float)
            q = csr_matrix((w, idx, np.array([0, len(idx)])),
                           shape=(1, len(self._vocab)))
            q = normalize(q)
            scores = np.asarray((self._X @ q.T).todense()).ravel()
        else:
            scores = np.zeros(self._X.shape[0])

        # —— 未登录词回退：整串或二元片段做子串匹配加权
        # 例如查「真意泓浓」，jieba 可能切成不成词的组合，直接子串更可靠。
        # 权重按词的稀有度定：只在 1-2 块里出现的词（多为专名、口诀）给满分，
        # 到处都有的泛词（「梅花拳」）几乎不加分，否则会盖过真正的 TF-IDF 命中。
        # 长词若整串查不到（口诀常被转写改动），退而用它的 3-4 字片段。
        raw_terms = [t for t in re.split(r'[\s，。、；：？！,.;:?!]+', query) if len(t) >= 2]
        expanded = []
        for term in raw_terms:
            if term in self._pos:
                continue
            if any(term in b for b in self._blobs):
                expanded.append(term)
            elif len(term) >= 5:
                # 长口诀取滑窗片段，命中任一即算部分匹配（权重相应下调）
                for i in range(0, len(term) - 3):
                    expanded.append(term[i:i + 4])
        seen_t = set()
        raw_terms = [t for t in expanded if not (t in seen_t or seen_t.add(t))]
        n = len(self._chunks)
        for term in raw_terms:
            if term in self._pos:
                continue
            hits_at = [i for i, b in enumerate(self._blobs) if term in b]
            if not hits_at:
                continue
            weight = min(1.6, 0.42 * math.log((n + 1) / (len(hits_at) + 1)))
            if len(term) < 5:
                weight *= 0.55      # 片段匹配，置信度打折
            for i in hits_at:
                scores[i] += weight * min(self._blobs[i].count(term), 3)

        if chapter:
            mask = np.array([chapter in (c['chapter'] + c.get('part', ''))
                             for c in self._chunks])
            scores = scores * mask

        # —— 重排：按「查询字符覆盖率」二次打分
        # 中文检索里 TF-IDF 常把长口诀拆成常见词素而失准。这里直接看
        # 块里出现了查询中多少个不同的字（只算实词字），覆盖得越全越相关。
        # 这一步能把「势峥嵘气泓浓」精确顶到含该句的那一块上。
        content_chars = {ch for ch in query if '一' <= ch <= '鿿'}
        if content_chars:
            cover = np.array([
                len(content_chars & cs) / len(content_chars)
                for cs in self._char_sets
            ])
            # 覆盖率高但得分低的（恰好同句）要提上来，故用乘法合成而非加法
            scores = scores * (0.35 + 1.65 * cover ** 2)

        # —— 标题命中加权：问句里点名了某章/某节（如「浑元论」「练拳须知」「根源经」），
        # 该章/该节的块优先，避免被别处正文里顺带提到同名词的块挤下去。
        qn = _norm_title(query)
        if len(qn) >= 2:
            boost = np.ones(len(self._chunks))
            for i, (sec_n, chap_n) in enumerate(self._titles):
                if sec_n and len(sec_n) >= 2 and (sec_n in qn or (len(qn) >= 2 and qn in sec_n)):
                    boost[i] = 1.8
                elif chap_n and len(chap_n) >= 2 and (chap_n in qn or qn in chap_n):
                    boost[i] = 1.4
            scores = scores * boost

        order = np.argsort(-scores)
        out = []
        for i in order:
            if scores[i] <= 0:
                break
            if len(out) >= k:
                break
            c = self._chunks[i]
            text = c['text']
            if snippet:
                text = self._snippet(text, q_tokens + raw_terms)
            out.append({
                'score': round(float(scores[i]), 4),
                'id': c.get('id'),
                'book': c.get('book') or '中国梅花桩文武大法',
                'chapter': c.get('chapter') or c.get('part', ''),
                'section': c['section'],
                'chars': c['chars'],
                'text': text,
            })
        return out

    @staticmethod
    def _snippet(text, terms, width=260):
        """取命中词最密集的一段，前后各留 width 字符。"""
        best, best_pos = 0, 0
        for t in terms:
            p = text.find(t)
            if p >= 0:
                # 计数附近命中密度
                lo = max(0, p - width // 2)
                win = text[lo:lo + width]
                score = sum(win.count(x) for x in terms)
                if score > best:
                    best, best_pos = score, p
        if not best:
            return text[:width * 2] + ('…' if len(text) > width * 2 else '')
        lo = max(0, best_pos - width // 3)
        hi = min(len(text), lo + width * 2)
        s = text[lo:hi]
        return ('…' if lo else '') + s + ('…' if hi < len(text) else '')

    # ------------------------------------------------------------ 目录
    def chapters(self):
        seen = []
        for c in self.chunks:
            key = (c.get('chapter') or c.get('part', ''), c['section'])
            if key not in seen:
                seen.append(key)
        return seen

    def listing(self):
        """按章分组的节标题清单，供写作时定位。"""
        out, cur = [], None
        for ch, sec in self.chapters():
            if ch != cur:
                out.append(ch)
                cur = ch
            if sec:
                out.append('    ' + sec)
        return out


def main():
    ap = argparse.ArgumentParser(description='梅花桩文武大法知识库检索')
    ap.add_argument('query', nargs='*', help='检索词')
    ap.add_argument('-k', type=int, default=5, help='返回条数')
    ap.add_argument('--chapter', help='限定章节，如 第八章')
    ap.add_argument('--full', action='store_true', help='返回整块而非片段')
    ap.add_argument('--chapters', action='store_true', help='列出章节目录')
    args = ap.parse_args()

    kb = KnowledgeBase()

    if args.chapters:
        for line in kb.listing():
            print(line)
        return

    if not args.query:
        ap.error('需要检索词，或使用 --chapters')

    q = ' '.join(args.query)
    hits = kb.search(q, k=args.k, chapter=args.chapter, snippet=not args.full)
    if not hits:
        print(f'（无命中：{q}）')
        return
    for n, h in enumerate(hits, 1):
        loc = f"{h['chapter']} · {h['section']}" if h['section'] else h['chapter']
        print(f"\n[{n}] score={h['score']}  {loc}")
        print(h['text'] if args.full else h['text'])


if __name__ == '__main__':
    main()
