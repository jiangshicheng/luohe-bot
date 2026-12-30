# -*- coding: utf-8 -*-
"""轻量链路追踪：给每条消息/每次回复流程分配 trace_id，按阶段追加事件到 traces.jsonl。

链路：recv（值守收到）→ should_reply（是否触发回复）→ path（quick/mcode 分流）
      → gate（查书门控）→ retrieve（知识库检索）→ reference（参考块组装）
      → prompt（提示词拼装）→ mcode（模型调用）→ reply（回复后处理）
      → send（发送）→ final（本次流程结果）。

约定：
- 事件是一行一个 JSON 对象，含 ts / trace_id / stage 与阶段字段；
  同一个 trace_id 的所有行按写入顺序拼起来就是一条完整链路。
- 用显式 trace_id 参数跨函数传递（不用全局变量），线程 / 后台记忆任务互不串味；
  trace_id 为空时所有记录都是空操作（评测脚本、离线调用不会产生 trace）。
- 写 trace 失败静默忽略，不影响机器人原有逻辑。
- 环境变量：LUOHE_TRACE=0 关闭（默认开启）；LUOHE_TRACE_FILE 覆盖输出路径
  （默认脚本同目录 traces.jsonl，已加入 .gitignore，不会提交）；
  LUOHE_TRACE_MAX_MB（默认 5）单文件大小上限、LUOHE_TRACE_BACKUPS（默认 3）
  保留的备份份数，超限自动轮转为 traces.jsonl.1/.2/...。
"""
import datetime
import json
import os
import threading
import uuid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("LUOHE_DATA_DIR") or BASE_DIR
DEFAULT_TRACE_FILE = os.path.join(DATA_DIR, "traces.jsonl")
_lock = threading.Lock()

_OFF_VALUES = ("0", "false", "False", "FALSE", "off", "OFF", "no", "NO")


def enabled():
    return os.environ.get("LUOHE_TRACE", "1") not in _OFF_VALUES


def trace_file():
    return os.environ.get("LUOHE_TRACE_FILE") or DEFAULT_TRACE_FILE


def new_trace_id():
    """生成按时间可排序的 trace_id：YYYYMMDD-HHMMSS-<8位随机hex>。"""
    return "%s-%s" % (datetime.datetime.now().strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:8])


DEFAULT_MAX_MB = 5.0
DEFAULT_BACKUPS = 3


def max_bytes():
    """单个 traces.jsonl 的大小上限（字节）；<=0 表示不轮转。"""
    raw = os.environ.get("LUOHE_TRACE_MAX_MB", str(DEFAULT_MAX_MB))
    try:
        mb = float(raw)
    except Exception:
        mb = DEFAULT_MAX_MB
    return int(mb * 1024 * 1024) if mb > 0 else 0


def backup_count():
    """保留的轮转备份份数（至少 1 份）。"""
    raw = os.environ.get("LUOHE_TRACE_BACKUPS", str(DEFAULT_BACKUPS))
    try:
        n = int(raw)
    except Exception:
        n = DEFAULT_BACKUPS
    return max(1, n)


def _rotate(path):
    """轮转：当前文件 -> path.1，旧备份依次后移，超出 backups 的最旧备份被覆盖。

    调用方已持有 _lock；文件替换用 os.replace，失败由调用方兜底。
    """
    n = backup_count()
    for i in range(n - 1, 0, -1):
        src = "%s.%d" % (path, i)
        if os.path.exists(src):
            os.replace(src, "%s.%d" % (path, i + 1))
    if os.path.exists(path):
        os.replace(path, path + ".1")


def emit(trace_id, stage, **fields):
    """追加一条阶段事件；trace_id 为空或追踪关闭时什么也不做。"""
    if not trace_id or not enabled():
        return
    rec = {
        "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "trace_id": trace_id,
        "stage": stage,
    }
    rec.update(fields)
    try:
        line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        data_len = len(line.encode("utf-8"))
        path = trace_file()
        with _lock:
            limit = max_bytes()
            if limit > 0:
                try:
                    size = os.path.getsize(path)
                    if size > 0 and size + data_len > limit:
                        _rotate(path)
                except Exception:
                    pass
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _trace_files(path):
    """按时间从旧到新返回追踪文件列表（轮转备份 .N → ... → .1 → 当前文件）。"""
    backups = []
    try:
        folder = os.path.dirname(path) or "."
        prefix = os.path.basename(path) + "."
        for name in os.listdir(folder):
            if not name.startswith(prefix):
                continue
            suffix = name[len(prefix):]
            if suffix.isdigit():
                backups.append((int(suffix), os.path.join(folder, name)))
    except OSError:
        pass
    backups.sort(key=lambda x: -x[0])
    files = [p for _, p in backups]
    if os.path.exists(path):
        files.append(path)
    return files


def read_traces(path=None):
    """按 trace_id 汇总 traces.jsonl（含轮转备份，按旧 -> 新顺序读取）。

    返回 {trace_id: {"trace_id": ..., "events": [...]}}。
    """
    out = {}
    for fp in _trace_files(path or trace_file()):
        try:
            with open(fp, "r", encoding="utf-8") as f:
                for ln in f:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        ev = json.loads(ln)
                    except Exception:
                        continue
                    tid = ev.get("trace_id")
                    if not tid:
                        continue
                    item = out.setdefault(tid, {"trace_id": tid, "events": []})
                    item["events"].append(ev)
        except Exception:
            continue
    return out
