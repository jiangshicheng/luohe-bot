# 洛河大王八（洛书）· 微信值守机器人

在 **Linux 桌面版微信**上「自己看、自己回」的群聊/私聊值守机器人：窗口 OCR + 通知双通道值守，带长期记忆、群成员画像、本地知识库 RAG（原文引用 + 出处），用 [MiniMax Code](https://github.com/MiniMax-AI) 的 `mcode exec` 当大脑。

> 本项目来自一个真实运行的实例：梅花拳知识查询助手「洛河大王八」（群友昵称「洛书」「大王」），手上有《中国梅花桩文武大法》《中国梅花桩成拳大法》《中国梅花桩训练大法》《中国梅花桩器械的练法》《铁臂侠韩其昌——一代武林宗师》《梅花拳典籍》《梅花桩典籍之梅拳秘谱》《我的传奇人生——昆仑山上空的燕子》八本书的知识库。开源版已剔除所有个人数据与受版权保护的书籍语料，群名/联系人改为环境变量配置，书本语料需自行准备。

## 特性

- **双通道值守**：D-Bus 通知监听 + 视觉轮询（`_NET_WM_STATE_DEMANDS_ATTENTION` → 截图 OCR），前台窗口不弹通知也能看到新消息。
- **OCR 防抖与去重**：气泡合并、群聊按昵称列切块、引用块/系统卡片过滤、模糊 diff 去重，避免 OCR 抖动导致重复回复。
- **批量合并回复**：一批新消息去重后合并成一次 LLM 调用、只发一条回复；寒暄/确认类问题走快捷规则，0.05s 返回。
- **梅花拳知识查询助手**：统一身份是专门查梅花拳典籍的助手「洛河大王八」，能介绍自己手上有哪八本书、各自讲什么；问身份/书单/能查什么走快速规则直回，不耗模型。项目群提问/点名才回；夸夸群只接点名与练拳/夸夸相关，普通提问不抢答；私聊直接回。
- **长期记忆（多群自动适配）**：`messages.jsonl` 与 `group_raw.jsonl` 按群积累对话，`luohe_memory.py` 从运行时群配置（`GROUP_PROFILES`）自动发现所有已启用群：焦点群沿用 `project.md` / `group_2027.md` / `members.md` 与旧状态文件；其他群按 `GROUP_PROFILES[群]["short"]`（或群名）生成稳定 slug（记录在 `memory/groups.json`），各自落盘 `group_<slug>.md`、`members_<slug>.md` 与独立状态文件。迁入新群后有消息即自动建群档案（历史积压按每批 20 条排空），成员画像优先用当日 `group_raw`、缺失时回退当日消息，没有卡片的成员按近期历史首次建档并自动新建 `### 昵称` 小节；成员卡字段为角色 / 分工 / 关注点 / 偏好 / 性格 / 特长 / 近况 / 上次更新日（偏好/性格/特长只写发言中可观察的证据，供回复时调整称呼、语气、详略和夸点）；画像每群每日 23 点后跑一次，失败 10 分钟退避，也可手动 `--profile [--group 群]` 触发。群内回复自动注入本群档案、成员名单与当前说话人成员卡，私聊也会带上其他群记忆的简要汇总。auto 区的旧条目超过 7 天或记忆卡超过上下文上限时，自动滚动归并成一条「历史摘要」（人工维护区永不动，保留最近若干条原文）。
- **本地知识库 RAG**：`luohe_rag.py` 对自建《中国梅花桩》系列、《铁臂侠韩其昌——一代武林宗师》《梅花拳典籍》《梅花桩典籍之梅拳秘谱》《我的传奇人生——昆仑山上空的燕子》语料做 TF-IDF 检索 + 未登录词子串回退 + 字符覆盖率重排；命中后把带出处（书名·章·节·片段号·语料行号）的原文块注入提示词，要求先逐字引用原文再解释并标出处，答不上来就老实说「这个我先记下」。
- **知识图谱召回（可选）**：`bio_graph.py` 在传记类离线图谱（`knowledge/<库名>/bio_graph.json` + `bio_graph_stamp.json`，不随仓库分发）上做查询侧别名链接 + 规则意图 + 1–2 跳召回；命中的原文块去重合并进参考块，高置信关系线索（每条带证据片段号）也可直接作为回答依据。仅在图谱命中时把参考预算扩到 ≤5 块 / ≤2000 字（其中结构化线索 ≤200 字、原文 ≤1800 字）；图谱数据按 corpus sha256 校验，语料重建后自动禁用；`BIO_GRAPH=off` 一键回退纯 TF-IDF，关闭或未命中时输出与 trace 与旧版一致。
- **链路追踪**：每条新消息帧 / 通知分配 `trace_id`，把 `recv → should_reply → path → gate → retrieve → reference → prompt → mcode → reply → send → final` 各阶段事件写入 `traces.jsonl`（超 5 MB 自动轮转 `.1/.2/.3` 备份），用于复盘和门控标定。详见 [docs/tracing.md](docs/tracing.md)。
- **省电省额度**：短消息/夸夸群用低 effort，项目事务用高 effort；慢思考前先判要不要查书。
- **按需省 token**：`mcode --mode lightweight` 会话省去约 7 万字符的 systemPrompt / 工具 schema 固定开销但无工具；回复按内容分流（动手/系统/文件/进度类问题和长问题走标准会话，其余先轻量，轻量回复出现「查不到/先记下」等推脱话术时自动用标准重试），记忆抽取/画像/归并固定走轻量；可用 `MCODE_MODE=standard|lightweight|auto` 强制。

## 架构

```mermaid
flowchart LR
  subgraph W[微信值守]
    A[新消息 / attention flag] --> B[scrot 截图 + RapidOCR]
    B --> C[气泡合并 / 引用块剔除 / 模糊 diff]
    C --> D{触发门控 should_reply}
  end

  subgraph R[知识库 RAG]
    K[corpus.jsonl + index.npz<br/>TF-IDF 稀疏索引] --> S[余弦相似度 + 子串回退 + 覆盖率重排]
    S --> P[top-3 原文片段<br/>≤520 字/段]
    P --> X[reference_for 参考块<br/>书名·章·节·片段号·行号]
  end

  subgraph G[生成与发送]
    T[提示词：人格 + 记忆 + 参考 + 消息] --> L[mcode exec]
    L --> O[一条口语回复 / 带出处]
    O --> V[linux_send：xdotool 粘贴发送]
  end

  D -->|触发| T
  D -->|不触发| I[仅记录入库]
  C -.-> K
  X --> T
```

## 目录结构

```text
luohe-bot/
├── README.md
├── LICENSE
├── .gitignore
├── .env.example
├── docs/
│   ├── retrieval-benchmark.md  # 检索方案评测报告
│   ├── gate-eval.md            # 查书门控触发率评测报告
│   ├── tracing.md              # 链路追踪（traces.jsonl）字段与用法
│   └── benchmark/              # 评测结果 JSON
└── linux/
    ├── luohe_watch.py    # 视觉值守主循环：OCR → 去重 → 触发 → 回复 → 发送
    ├── luohe_daemon.py   # 角色/提示词/触发规则/mcode 调用；也含 D-Bus 通知版值守
    ├── luohe_memory.py   # 多群记忆抽取 + 群成员画像（焦点群旧文件兼容）
    ├── luohe_rag.py      # 知识库触发门控 + 检索 + 带出处参考块
    ├── bio_graph.py      # 传记知识图谱召回：查询侧别名链接 + 1–2 跳 + 高置信线索（纯标准库）
    ├── luohe_trace.py    # 链路追踪：trace_id + JSONL 阶段事件
    ├── cleanup_sessions.py # 清理旧 mcode 单轮会话目录（cron 每日跑，默认 dry-run）
    ├── kb_search.py      # TF-IDF 知识库检索（KnowledgeBase）
    ├── linux_cu.py       # X11 操控层：scrot + tesseract + xdotool + xclip + wmctrl
    ├── linux_send.py     # 打开指定会话并发送文本
    ├── Dockerfile        # 容器镜像：Python 3.12 + OCR/图像依赖 + X11 工具
    ├── docker-compose.yml # 容器编排：独立网络、挂载 X11 / mcode / 数据目录
    ├── .dockerignore
    ├── start.sh          # 启动容器（docker compose up -d --build）
    └── stop.sh           # 停止容器（docker compose down）
```

## 环境依赖

- **系统**：带 X11 桌面环境的 Linux（在 Ubuntu + Xtigervnc `:1` 上实测），已安装并登录 Linux 版微信（实测 4.1.13，窗口最大化约 1600×873）。
- **系统工具**：`scrot`、`tesseract`（含中文语言包）、`xdotool`、`xclip`、`wmctrl`、`xprop`、`dbus-monitor`（dbus 工具包）、Python 3.10+；用容器部署时这些都在镜像里，宿主机只需要 Docker。
- **Python 包**：`rapidocr_onnxruntime`（窗口 OCR）、`jieba`、`numpy`、`scipy`、`scikit-learn`（仅知识库 RAG 需要；缺失时 RAG 自动跳过）。
- **大脑**：可无头运行的 `mcode` CLI（`mcode exec --output-format json`），默认路径 `~/.minimax-code/bin/mcode`，可用 `MCODE_BIN` 覆盖。

## 快速开始

```bash
git clone https://github.com/<you>/luohe-bot.git
cd luohe-bot
cp .env.example linux/.env       # 改成你的会话名、联系人、模型
cd linux
bash start.sh                    # 构建镜像并启动容器
docker compose logs -f           # 看值守日志（等价于 tail -f watch.log）
```

不用容器、直接在宿主机跑（需先装好上面的系统工具和 Python 依赖）：

```bash
pip install rapidocr_onnxruntime jieba numpy scipy scikit-learn
cd linux
python3 -u luohe_watch.py
```

调试（容器里也能直接跑）：

```bash
python3 luohe_watch.py --read              # 打印当前微信窗口 OCR 结果
python3 luohe_watch.py --once              # 立即处理一帧
python3 luohe_daemon.py --reply 联系人 "测试"  # 离线看模型会回什么（不操作微信）
docker exec -it luohe-bot python3 luohe_watch.py --read   # 容器内查看 OCR
```

## 容器部署（隔离运行）

`linux/Dockerfile` 把 Python 3.12、RapidOCR / OpenCV / onnxruntime、Tesseract 和 X11 小工具（`scrot` / `xdotool` / `xclip` / `wmctrl` / `xprop`）打进镜像，应用代码在镜像的 `/app`；`knowledge/`、`memory/`、`messages.jsonl`、`traces.jsonl` 等运行数据通过 `LUOHE_DATA_DIR=/data` 挂载宿主机目录，不打进镜像。

容器只作为 X 客户端去操作宿主机 X11（Xtigervnc `:1`）里的微信窗口，微信与桌面登录态仍留在宿主机；容器使用独立的 bridge 网络、不发布任何端口，与宿主机上的其他服务 / 容器隔离。

`docker-compose.yml` 的关键配置：
- `.:/data`：数据目录（知识库、记忆、对话、日志、trace）
- `/tmp/.X11-unix`、`${HOME}/.Xauthority`：访问宿主机 X11 与微信窗口
- `${HOME}/.minimax-code`、`${HOME}/.minimax`：`mcode` CLI 与本机模型登录态
- `uts: host`：容器主机名与宿主机一致，X11 cookie 的主机名校验才能通过（否则报 `Authorization required`）
- 镜像里把 root 主目录的 `.minimax-code` / `.minimax` 软链到挂载点：`mcode` 的启动脚本里写死了安装前缀下的绝对路径

启停：

```bash
cd linux
bash start.sh     # 已在运行会提示 already running；否则 docker compose up -d --build
bash stop.sh      # docker compose down
```

## 配置（`.env`）

| 变量 | 说明 | 默认 |
| --- | --- | --- |
| `LUOHE_PRIVATE_FOCUS` | 私聊对象（会话标题） | `主人` |
| `LUOHE_FOCUS_GROUP` | 项目群名称（提问/点名才回） | `项目群` |
| `LUOHE_KUAKUA_GROUP` | 夸夸群名称（只接点名 + 练拳夸夸） | `夸夸群` |
| `MCODE_BIN` | `mcode` 可执行文件路径 | `~/.minimax-code/bin/mcode` |
| `MCODE_MODEL` | 模型 | `minimax/DeepSeek-Flash` |
| `MCODE_EFFORT` | 默认思考力度 | `max` |
| `MCODE_MODE` | mcode 会话模式：`auto` 按内容分流 / `standard` 完整会话 / `lightweight` 轻量会话 | `auto` |
| `BIO_GRAPH` | 传记知识图谱召回开关（`off`/`0` 回退纯 TF-IDF） | `on` |
| `LUOHE_DISPLAY` | X11 DISPLAY | `:1` |
| `LUOHE_XAUTHORITY` | XAUTHORITY 路径 | `$HOME/.Xauthority` |
| `LUOHE_TRACE` | 链路追踪开关（`0` 关闭） | 开启 |
| `LUOHE_DATA_DIR` | 数据目录（knowledge / memory / messages / traces 等）；容器里由 compose 设为 `/data` | 脚本所在目录 |
| `LUOHE_TRACE_FILE` | 链路追踪输出文件 | `${LUOHE_DATA_DIR}/traces.jsonl` |
| `LUOHE_TRACE_MAX_MB` | 单文件大小上限（MB，`0` 不轮转） | `5` |
| `LUOHE_TRACE_BACKUPS` | 轮转备份份数（`.1`…`.N`） | `3` |

> 群名/联系人会与 OCR 读到的会话标题做包含匹配（容忍标点差异）。如果会话名不同，请在 `.env` / 环境变量里设置。

> 旧会话清理：`linux/cleanup_sessions.py` 只删 `~/.minimax/v2/sessions` 里「恰好 1 条 user 消息（单轮 exec）、无 `snapshots/`、超过 `--min-age-hours`」的会话目录，默认 dry-run，加 `--apply` 才真删（`--keep` 可保护指定 sessionId）。可加进 crontab 每天跑一次，例如 `15 3 * * * python3 cleanup_sessions.py --apply --min-age-hours 24 >> cleanup_sessions.log 2>&1`。

## 知识库 RAG（可选）

知识库文件因版权原因**不随仓库分发**。要启用查书能力，在 `linux/knowledge/<库名>/` 放：

- `corpus.jsonl`：每行一块，字段 `{id, book, chapter, section, part, text, chars}`
- `index.npz`：由 `sklearn.feature_extraction.text.TfidfVectorizer`（`jieba` 分词 + 1–2 gram）对每块 `book + chapter + section + part + text` 拟合后的稀疏矩阵与词表：`data, indices, indptr, shape, vocab`
- `stamp.json`：构建指纹

`luohe_rag.py` 的检索流程：

1. `should_retrieve` 触发门控：强关键词直接查；群聊须「疑问词 + 练拳词」；私聊排除视频项目事务词；寒暄不查。
2. 问句清洗（去 @昵称、疑问词尾巴）+ 少量同音校正。
3. 检索打分：TF-IDF 余弦相似度 → 未登录词子串回退加权（专名/口诀）→ 查询字符覆盖率重排。
4. `reference_for` 拼参考块：`〔来源：《书名》章 · 节（片段 #id，.../corpus.jsonl 第 N 行）〕原文……`，并附「同章节目录」帮助列全名录。
5. 提示词要求：先「原文：」逐字引用，再口语解释，末尾括号标出处。

没有知识库文件时 `luohe_rag` 会自动静默跳过，不影响其他功能。

### 知识图谱召回（可选）

同一知识库目录里放离线构建的图谱文件即可启用（不进仓库）：

- `bio_graph.json`：`{version, books, persons, query_aliases, edges, stats}`。`edges` 每条都是带证据的边 `{s, r, o, chunk_id, evidence, conf, source}`，`evidence` 必须是该 `chunk_id` 原文里的连续逐字子串；`conf` 只取 `high` / `low`（关键属性边需 ≥2 个独立 chunk 支持才升 high）；`query_aliases` 是查询侧别名表（可含 `default: true` 的默认称谓映射，实体名/别名全部在数据文件里，代码不含真实姓名）。
- `bio_graph_stamp.json`：`{corpus_sha256, corpus_lines, books: {书名: {min, max, count}}}`。运行时校验 corpus 指纹、行数与两本书 id 区间，不匹配即禁用并记 trace。

召回流程：仅在门控 `should_retrieve` 通过后运行——查询侧别名最长匹配（专名优先；默认称谓只在句中没有其他实体、且不在「的」后时启用，并在参考块顶部标 `〔本问称谓：…〕`）→ 规则意图（配偶/师父/弟子/子女/祖孙/作传/事件/双实体关系）→ 1–2 跳 → 候选 `chunk_id` 回 `kb.chunks` 取原文 → 与 TF-IDF top-k 按 id 去重合并；线索证据块优先保留。参考块格式不变，另附 `〔图谱线索（非原文，可直接作为依据，引用标片段 #id；与原文冲突以原文为准）〕`。`trace` 里新增 `graph` 阶段（实体/意图/候选/耗时/禁用原因），`reference` 阶段在图谱命中时追加 `graph_used / graph_ids / merged_ids / total_chars / clue_chars / title_default_used`。

### 检索方案评测

2026-12-30 用 79 题大模型标定集（40 直问 + 39 口语改写，引文锚点判分）对比了纯 TF-IDF、现行三连招、bge-small / bge-base 单独与 RRF 融合的召回率与耗时：现行三连招 R@1 0.468 / R@3 0.646，bge-small 子段版 R@1 0.215 / R@3 0.443，RRF 融合 R@1 0.481 / R@3 0.633（口语改写有明显提升，专名略降）。详见 [docs/retrieval-benchmark.md](docs/retrieval-benchmark.md)，原始数值在 `docs/benchmark/`。

### 查书门控评测

`should_retrieve` 在 79 题标定集上私聊 79/79 触发、群聊（夸夸群路径）62/79（78.5%）；42 条人工构造的「不该查书」负样本上，群聊误触发 2/42（单字「气/功」误中「天气/功能」）、私聊误触发 12/42（宽口径设计，11 条带出无关参考块）。群聊门控后现行检索 R@1 0.468→0.367（被拦的 17 条本来有 8 条 R@1 能答对）；门控单次约 2 µs。详见 [docs/gate-eval.md](docs/gate-eval.md)，原始数值在 `docs/benchmark/gate_results.json`。

## 安全与隐私

- 仓库 `.gitignore` 已排除 `memory/`、`messages.jsonl`、`group_raw.jsonl`、`traces*.jsonl*`（含轮转备份）、`*.log`、状态文件、`work/`、知识库数据与 `.env`。
- 请勿提交 token、Cookie、聊天记录、群友资料。
- 自动化操作个人微信存在账号风控风险，建议小号测试、谨慎使用；本项目仅供学习交流，使用后果自负。

## License

[MIT](LICENSE)
