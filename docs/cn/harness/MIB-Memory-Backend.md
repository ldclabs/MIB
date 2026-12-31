<!-- mib-doc-sync: source=docs/harness/MIB-Memory-Backend.md sha256=da50cd12f8c84261417b1177cb89033e915899ca8d380325b7dbaee21ea6684d -->
# 运行时记忆后端与多臂 Track A 评测契约

[ [English](../../harness/MIB-Memory-Backend.md) | 简体中文 ]

**实现版本：** 0.16.1 | **度量修订版：** 0.6.1 | **后端报告版本：** 0.3.1 | **题库报告版本：** 0.7.1\
**机器可读传输层 Schema：** [`schemas/wire/mib-memory-backend-wire.schema.json`](../../../schemas/wire/mib-memory-backend-wire.schema.json)

实现版本 **0.16.1** 在 Track A 运行时记忆接缝上同时通过 **HTTP 与沙箱化 stdio JSONL** 提供 `mib-memory-backend/0.2`（并向后兼容 `0.1`）。它复用评测方持有的 `SameModelAgent`、`EpisodeRunner`、世界模拟器、确定性评估器与内核级哈希核验的分数聚合管线。参赛者的集成 Bot 即便额外暴露该纯记忆端点，其整体系统仍归属于 Track B。

## 成功门控与报告版本

- **题库报告（`MIBReport`）：** 版本升级至 **0.7.1**，在保留 `runner_source_digest` 包级溯源摘要的同时绑定 `measurement_kernel_digest`（仅哈希世界模型、生成器、运行器、评估器、计分、依赖推断与分词器等核心度量模块）。历史 `0.1.0`–`0.6.0` 报告仍按各自版本规则完整可验；`0.7.0` 报告需使用生成它们的 0.16.0 源码包进行核验。
- **记忆后端报告（`MIBMemoryBackendReport`）：** 版本升级至 **0.3.1**（`schemas/mib-memory-backend-report.schema.json`），并完整保留对 `0.1.0`、`0.2.0`、`0.2.1` 与 `0.3.0` 历史报告的向后验证。

每次运行均以 `describe` 开始，必需能力须显式声明为 `true`。执行期间 `reset`、`observe`、已声明的 `maintain`、`session_boundary` 及 `restore` 必须返回 `accepted: true` 且无错误；任何生命周期或检索预算契约违约均会使该轮运行失效（`status: "invalid"`），所有计划探针保留原权重并转为 `execution_failure`（得分 `0.0`）。

## 传输层与协议能力（`0.1` 与 `0.2`）

所有请求与响应信封均遵循 `schemas/wire/mib-memory-backend-wire.schema.json`。

- **HTTP 传输（`HttpMemoryBackend`）：**
  - 路由前缀：`GET /mib-memory/v0.2/describe` 与 `POST /mib-memory/v0.2/<op>`（或 `/mib-memory/v0.1/...`）；`protocol_version: "auto"` 默认探测 `v0.2/describe`，遇到 HTTP `404` 自动回退至 `v0.1/describe`。
  - 支持配置字段：`base_url`、`timeout_seconds`、`api_key_env`、`allow_remote_http`、`protocol_version`、`transport_retries`。
- **Stdio JSONL 传输（`StdioMemoryBackend`）：**
  - 配置 `"memory_backend": {"transport": "stdio", "command": ["python3", "my_backend.py"], "protocol_version": "auto"}` 即可通过标准输入输出 JSONL 驱动本地 Python/Node/Rust 记忆引擎，无需监听任何 TCP 端口，兼容禁网沙箱。
  - 支持配置字段：`command`、`env`、`stage`、`timeout_seconds`、`protocol_version`、`transport_retries`。可通过 `stage: [{"source": "...", "dest": "..."}]` 将本地脚本或依赖目录复制到沙箱工作目录（相对 `source` 路径相对实验配置文件所在目录解析）。超时覆盖写入请求与读取完整响应行的全过程；发生超时会终止子进程且绝不触发协议降级回退。
- **只读操作有界传输重试与写操作幂等：** 只读操作（`describe`、`retrieve`、`attention`、`expand`、`export_state`、`export_artifacts`）在瞬态连接中断时以相同 `request_id` 重试一次；变更操作依托服务端 `MemoryBackendHost` 的 `(operation, request_id)` 幂等缓存与单 `run_id` 串行锁。

| 操作 / 字段 | 能力标识 | 用途 |
| --- | --- | --- |
| `describe`, `reset`, `observe`, `retrieve`, `maintain`, `session_boundary`, `close` | 基础必需能力 | 记忆形成、有界检索（`{items:[{id,content}], truncated}`）、巩固维护、瞬态清理与累计运行成本回执。 |
| `retrieve` / `expand` 携带 `limit_tokens`, `tokenizer` | `token_budget` | 统一的 `o200k_base` 参考分词预算，消除 JSON 图谱、中文与英文文本的字符/Token 压缩比偏差。 |
| `observe` 返回 `attention_candidates` / `POST /attention` | `attention` | 开启 `agent.attention_gated_observe: true` 时实现零业务模型开销的前瞻触发预筛。 |
| `POST /expand` | `expand` | 支持 `agent.memory_tools_max_hops`（1–2）多跳只读展开。**单次决策 `1.0x` 累计预算封顶：** Hop 0 预留约 35% 预算余量，同一决策的所有跳共享单一累计唯一记忆预算（`<= max_memory_chars` 且 `<= max_memory_tokens`），彻底封堵 `(max_hops + 1) * B` 跨轮拼凑漏洞。 |
| `POST /export_state` 与 `POST /restore` | `persisted_state` | 支持 `session_isolation: "persisted_state"` 跨会话重建及 `max_persisted_bytes` / `max_persisted_tokens` 存储预算硬约束。 |
| `POST /export_artifacts` 与 `POST /inject_artifacts` | `artifact_introspection` | 将 Track A 记忆后端直接桥接至 2×2 迁移诊断矩阵（解锁 `AO` 单元：Oracle 路由下的自动形成能力评估，直接测量 Formation Efficiency）。 |

## 统一多臂 Track A 对照引擎（`0.3.x`）

`mib-memory-backend-benchmark` 支持在完全一致的业务 LLM、提示词、工具集、解码参数、配对种子与字符/Token 记忆预算下，将外部 `candidate` 后端同时与 `B0`（`NullMemoryBackend`）以及内置同模型参考臂 **`B1`（有界近期历史）、`B2`（词法 Top-K）、`B3`（显著性 + 词法启发式）** 进行同台配对比较：

- 通过 `execution.baseline_arms` 配置基线集合（默认 `["B0"]`，最高可配 `["B0", "B1", "B2", "B3"]`）。
- **调度与公平性：** `stratified_latin_rotation_v2` 在每个 `(Program, rung)` 单元内部轮转各记忆臂，避免任何记忆臂固定占据特定距离档位的特定执行次序。`0.3.0` 及更早报告按其各自声明的轮转方式核验。`fairness_audit` 核验 A–B–A 无状态预检摘要、模型/提示词/解码指纹、条件标签隐藏、零终态错误、跨臂重试率均衡（`retry_rate_balanced`）以及配对实例与种子一致性。
- **记忆压力与配对比较：** 报告内置 `memory_pressure`（当 `execution.purpose` 为 `"pilot"` 或 `"full"` 时强制执行记忆压力预检）、`paired_comparisons`（`candidate` 相对各基线臂的总分与分维度增益及可选配对 Bootstrap 置信区间，无法计算时在 `paired_ci_unavailable` 中披露原因）以及可选 `transfer_diagnostics`（`execution.transfer_diagnostics.enabled: true`）。迁移诊断单独报告其运行次数与业务模型开销，不支持从后端报告离线重放。
- **存储预算：** Profile 的持久化存储上限对所有记忆臂与迁移诊断单元一视同仁。超限状态会被直接丢弃（该会话跳过 `restore`），并在运行记录中标记 `restored: false`。
- **检索 Token 预算：** `o200k_base` 同时承认精确 `tiktoken` 与 SDK 参考估计器两种计量器；满足任一计量器预算的检索返回均视为合规，最终注入业务模型提示词时仍按评测方自身计量器裁剪。

## 命令与官方 SDK

```bash
mib-memory-backend-benchmark experiment.json \
  --output-json backend-report.json \
  --report-schema schemas/mib-memory-backend-report.schema.json \
  --max-concurrency 4 \
  --checkpoint /tmp/backend-run
mib verify backend-report.json
```

开箱即用的 `mib-memory-backend/0.2` 宿主（`MemoryBackendHost`，同时支持 HTTP 与 stdio、按 `run_id` 并发加锁、在途请求防 TTL 驱逐、`(operation, request_id)` 幂等缓存及 `o200k_base` 预算自动裁剪）已随 Python（`mib_runner.sdk`：`MIBMemoryBackendBase`、`serve_memory_backend_http`、`serve_memory_backend_stdio`）与 TypeScript（`sdk/typescript`：`serveMemoryBackendHttp`、`serveMemoryBackendStdio`、`countTokens`、`clipItemsToBudget`）同步提供。
