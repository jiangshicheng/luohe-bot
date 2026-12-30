# 链路追踪（traces.jsonl）

原来的运行记录只有 `watch.log` / `daemon.log` 文本日志和 `messages.jsonl` 的「收到消息 + 最终回复」。一条消息没回、没查书或查书没命中时，事后很难回答是**哪一步做了决定、为什么、花了多久**。链路追踪用 `trace_id` 把处理过程中的每一步串起来，落到本地 `traces.jsonl`，用于复盘以及后续查书门控、误触发/漏触发的真实数据标定。

## 记录方式

- 一条新消息帧（视觉值守 `luohe_watch.try_handle` 里的新消息批）或一条 D-Bus 通知（`luohe_daemon.handle_notification`）生成一个 `trace_id`（`YYYYMMDD-HHMMSS-<8位hex>`）。
- 每个阶段调用 `luohe_trace.emit(trace_id, stage, **fields)` 追加一行 JSON；同一个 `trace_id` 的所有行按写入顺序构成完整链路。
- 跨模块用**显式 `trace_id` 参数**传递：`watch → should_reply → make_reply → make_prompt → reference_for → search → should_retrieve`，以及 `mcode_exec`。不使用全局变量，后台记忆线程调用 `mcode_exec` 时没有 `trace_id`，不会串进对话 trace。
- 写入失败静默忽略；`trace_id` 为空或 `LUOHE_TRACE=0` 时所有记录都是空操作，不改变原有业务逻辑与返回值。
- 默认输出到数据目录（`LUOHE_DATA_DIR`，未设置时即脚本同目录）的 `traces.jsonl`（已加入 `.gitignore`），可用 `LUOHE_TRACE_FILE` 改路径。

## 阶段与字段

| stage | 产生位置 | 关键字段 |
| --- | --- | --- |
| `recv` | 值守收到新消息帧 | `source`(watch/dbus), `chat_type`(private/group), `conversation`, `count`, `messages`[{sender,text}], `title` / `raw_text` |
| `should_reply` | 群聊回复触发门控 | `ok`, `reason`(mention/kuakua_practice/question/no_trigger/group_disabled/empty/system/private), `match`, `msg_index`, `sender`, `text` |
| `path` | 分流 quick/mcode、批量合并 | `path`(quick/mcode), `merged`, `batch`, `unique`, `effort` |
| `gate` | `luohe_rag.should_retrieve` | `retrieve`, `private`, `route`, `query_clean`, `matches`, `input` |
| `retrieve` | `luohe_rag.search` | `ran`, `query`, `k`, `ms`, `hits`, `top_score`, `results`[{id,score,book,chapter,section,chars}], `reason` / `error` |
| `reference` | `luohe_rag.reference_for` | `hits`, `chars`, `max_chars`, `has_ref`, `has_catalog`, `ids` |
| `prompt` | `luohe_daemon.make_prompt` | `kind`(private/kuakua/group), `prompt_chars`, `history_chars`, `msg_chars`, `ref_chars`, `has_ref` |
| `mcode` | `luohe_daemon.mcode_exec` | `status`(ok/timeout/error/bad_status/unexpected_output), `ms`, `effort`, `model`, `timeout`, `output_chars`, `returncode`, `error` |
| `reply` | `luohe_daemon.make_reply` | `fallback`, `chars`, `model_chars`, `is_private`, `prefixed` |
| `send` | 发送回复 | `ok`, `ms`, `chars`, `method`(watch_ocr/linux_send), `detail` |
| `final` | 流程结束 | `replied`, `reason`(空串/no_todo/empty_content/not_triggered/empty_reply/send_failed), `reply`, `quick`, `ms` |
| `error` | 异常兜底 | `where`, `error` |

`gate.route` 与门控评测脚本（`rag_eval/gate_eval.py: route_of`）同名：`empty` / `social` / `strong` / `project` / `private_question` / `lookup` / `none` / `question+practice` / `question_only` / `practice_only`，与 `should_retrieve` 的布尔结果一一对应。

说明：

- `should_reply` 是逐条消息判定（`msg_index` 对应 `recv.messages` 的下标）；`gate` / 检索 / 提示词针对合并后的 `merged`（最近最多 3 条去重后以 ` / ` 拼接），批量场景看 `path.batch` 与 `path.merged`。
- 一帧里可能既有未触发消息也有触发消息（混合帧）：每条消息看自己的 `should_reply.ok` / `reason`，`path.batch` 是实际进入回复批次的条数（可能小于 `recv.count`），`final.replied` 描述整帧是否发出了回复。
- 私聊消息不走 `should_reply` 规则，会记 `should_reply.reason="private"`。
- 项目群（非夸夸群）的 `make_prompt` 本来就不做知识库检索，因此没有 `gate` / `retrieve` / `reference`。
- 快捷回复（`path="quick"`）不调用模型，没有 `gate` / `prompt` / `mcode`，直接 `send` → `final`。
- 门控不通过时仍记一条 `retrieve`（`ran=false, reason="gate"`），方便按链路统计「门控拦截率」。
- `mcode` 状态：`ok` 成功；`bad_status` 返回了非 succeeded；`timeout` 超时；`error` 调用异常；`unexpected_output` 输出无法解析。模型失败时 `make_reply` 会发兜底话术，`reply.fallback=true`。

## 读取与聚合

```python
import luohe_trace as trace

traces = trace.read_traces()   # {trace_id: {"trace_id": ..., "events": [...]}}
for tid, t in traces.items():
    stages = [e["stage"] for e in t["events"]]
    final = next((e for e in t["events"] if e["stage"] == "final"), {})
    print(tid, stages, final.get("replied"), final.get("reason"))
```

一行事件示例（字段值为占位）：

```json
{"ts": "2026-01-01 12:00:00.123", "trace_id": "20260101-120000-ab12cd34", "stage": "gate", "retrieve": true, "input": "<消息文本>", "private": false, "route": "strong", "query_clean": "<清洗后文本>", "matches": {"strong": "<命中词>"}}
```

## 滚动管理

- 与日志轮转类似，按**文件大小**滚动：`emit` 写每条事件前检查当前 `traces.jsonl` 大小，若「当前大小 + 待写行」超过 `LUOHE_TRACE_MAX_MB`（默认 5 MB），就把旧文件轮转：`traces.jsonl` → `traces.jsonl.1`，原 `.1` → `.2`，依此类推；超过 `LUOHE_TRACE_BACKUPS`（默认 3）份的最旧备份被覆盖。
- 默认磁盘上限约 `(3 + 1) × 5 MB = 20 MB`；每条完整 trace 约 4 KB，1000 条约 4 MB。
- 轮转在写文件的同一把线程锁内用 `os.replace` 原子改名完成；轮转失败不影响正常追加，写入失败仍静默忽略。
- `read_traces()` 会按「最旧备份 → 当前文件」的顺序把 `traces.jsonl.N … traces.jsonl.1` 和 `traces.jsonl` 一起读，并仍按 `trace_id` 聚合；正好跨轮转边界被拆开的 trace 也能拼回。
- `LUOHE_TRACE_MAX_MB=0` 可关闭轮转（文件无限增长）；`LUOHE_TRACE_BACKUPS` 最小为 1；手动清理时直接删旧的 `traces.jsonl*` 即可。

## 环境变量与隐私

| 变量 | 说明 | 默认 |
| --- | --- | --- |
| `LUOHE_TRACE` | 设为 `0` / `false` / `off` 关闭链路追踪 | 开启 |
| `LUOHE_TRACE_FILE` | 追踪输出文件路径 | `${LUOHE_DATA_DIR}/traces.jsonl` |
| `LUOHE_TRACE_MAX_MB` | 单个追踪文件大小上限（MB），`<= 0` 不轮转 | `5` |
| `LUOHE_TRACE_BACKUPS` | 轮转备份份数（`.1` … `.N`，至少 1） | `3` |

- `traces.jsonl` 及其轮转备份包含原始消息文本、检索命中的片段 ID / 章节和回复文本，只保存在本机，不要提交；`.gitignore` 已排除 `traces*.jsonl*`（含 `traces.jsonl.1` 等备份）。
- 对外发布只放聚合统计，不放原始聊天记录；需要分析时拉回本地 `rag_eval/` 做离线统计。
- 埋点不改变门控 / 检索 / 回复的返回值（重跑门控评测除耗时统计外结果一致）。
