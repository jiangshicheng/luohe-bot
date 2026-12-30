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
  （默认脚本同目录 traces.jsonl，已加入 .gitignore，不会提交）。
"""
import datetime
import json
import os
import threading
import uuid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_TRACE_FILE = os.path.join(BASE_DIR, "traces.jsonl")
_lock = threading.Lock()

_OFF_VALUES = ("0", "false", "False", "FALSE", "off", "OFF", "no", "NO")


def enabled():
    return os.environ.get("LUOHE_TRACE", "1") not in _OFF_VALUES


def trace_file():
    return os.environ.get("LUOHE_TRACE_FILE") or DEFAULT_TRACE_FILE


def new_trace_id():
    """生成按时间可排序的 trace_id：YYYYMMDD-HHMMSS-<8位随机hex>。"""
    return "%s-%s" % (datetime.datetime.now().strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:8])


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
        line = json.dumps(rec, ensure_ascii=False, default=str)
        with _lock:
            with open(trace_file(), "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass


def read_traces(path=None):
    """按 trace_id 汇总 traces.jsonl，返回 {trace_id: {"trace_id": ..., "events": [...]}}。"""
    out = {}
    try:
        with open(path or trace_file(), "r", encoding="utf-8") as f:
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
    except FileNotFoundError:
        pass
    return out
