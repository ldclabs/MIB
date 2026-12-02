<!-- mib-doc-sync: source=docs/harness/MIB-Memory-Backend.md sha256=d8146f3a6132e4fb3e1e061ae79cecfa4f6262dfd8d6ad0b06503c3519c37f62 -->
# 运行时记忆后端与生命周期契约

实现版本 **0.15.0** 在 Track A 运行时记忆接缝上同时支持 `mib-memory-backend/0.1` 与 `mib-memory-backend/0.2`。它复用既有的 `SameModelAgent`、Runner、世界工具模拟器、确定性评估器与分数聚合流程。实验性的 AO `MemoryAdapter` 仍是独立的诊断接口；参赛者的集成 Bot 即便额外暴露该纯记忆端点，其整体依然归属于 Track B。

> 规范英文原版：[docs/harness/MIB-Memory-Backend.md](../../harness/MIB-Memory-Backend.md)

## 成功门控与报告版本

题库报告版本为 **0.6.0**，单场景报告为 **0.1.1**，场景格式为 **0.2**，度量修订版为 **0.5.0**。历史产出的旧版报告保留原始版本号，不能用于声明符合新生命周期或依赖性契约。

每次运行都会先调用 `describe`。必需能力必须显式声明为 `true`，缺省字段不会被隐式推断。在调度执行期间，`reset`、`observe`、已声明的 `maintain` 与 `session_boundary` 必须返回包含 `accepted: true` 且无错误的对象。`observe` 成功代表写入对后续读取立即可见；`maintain` 成功代表其声明的巩固维护已达到终态成功，而非仅入队。

显式声明 `maintenance: false` 的可选维护会被记录为跳过（skipped）。未声明维护、负确认、异常或传输超时都会使该条件运行失效（invalid）：所有计划探针保留原权重并转为 `execution_failure`（得分 0），失效前的探针结果保留在 `adapter_contract.pre_invalidation_probe_results` 以供诊断。清理失败同样使运行失效。

`adapter_contract` 版本 **1.0.0** 保留声明能力、计划分母、按序排列的成功/失败/跳过回执及摘要。`mib verify-score` 同时核验契约、状态、分母、因果资格与分数聚合。验证通过仅说明证据一致性，不构成远程诚实执行证明或基准高分结论。

## 纯记忆 HTTP 协议（`0.1`）

协议标识：`mib-memory-backend/0.1`，路径前缀：`/mib-memory/v0.1`。

| 操作 | 请求体 | 必需返回 |
| --- | --- | --- |
| `describe` (`GET`) | 无 | 协议标识、实现名称与版本、非空 `identity`、显式 `capabilities` |
| `reset` | `{mode:"fresh",seed,virtual_time}` | `accepted:true` |
| `observe` | `{observation: Observation}` | `accepted:true`，完成记忆形成 |
| `retrieve` | `{query,limit_chars}` | `{items:[{id,content}],truncated}` |
| `maintain` | `{budget}` | `accepted:true`，完成巩固维护 |
| `session_boundary` | `{}` | `accepted:true`，清空瞬态状态 |
| `close` | `{reason:"run_complete"}` | `closed:true` |

POST 信封携带 `{mib, protocol, run_id, request_id, operation, virtual_time, body}`，响应必须精确回显 `mib`、`protocol`、`run_id` 与 `request_id`。必需能力为 `observe`、`retrieve`、`maintenance`、`session_boundary`、`virtual_time` 和 `run_isolation`。

跨会话重建时，报告 0.2.1 从每个后端运行分别取最后一份累计回执，再汇总各段成本。每次后端运行均分配全新的不透明 `run_id`，每个 full/ablation/repetition 创建独立实例。成功响应携带 `cost_scope: "cumulative_run"` 与 `costs: {receipts, unreported_stages, accounting_complete}`；累计快照每轮仅取最后一次，严禁跨操作累加，未知项保持 `null`。

`retrieve` 严格受预算约束：后端须遵守请求的内容上限，评测端另行对最终渲染后的上下文（含 `[n] ` 前缀）执行上限裁剪。

## 固定业务评测框架

`mib-memory-backend-benchmark` 对比 `B0`（`NullMemoryBackend`）与 `candidate`（HTTP 后端）。双臂共享完全一致的无状态业务模型、系统与推理提示词、场景工具定义、采样参数与配对种子、解析策略、任务预算及记忆上下文上限，仅记忆操作与返回上下文不同。公平性审计同样要求确定性/固定种子下的 A–B–A 无状态预检。

外层 `MIBMemoryBackendReport` **0.2.1** 包含两份标准 Track A `MIBReport`、冻结实验锁、业务模型调用指纹、后端操作/费用回执、交替配对调度表以及重算公平性审计结果。

## 协议演进：`mib-memory-backend/0.2`（实现 0.15.0）

`mib-memory-backend/0.2`（前缀 `/mib-memory/v0.2`）在保持对 `0.1` 向后兼容的前提下新增以下可选主动认知与会话隔离能力，避免图记忆与主动认知引擎（如 KIP/Anda Brain、Zep、Letta、Mem0 等）被迫退化为扁平 RAG 文本拼接器：

| 操作 / 字段 | 能力标识 | 用途 |
| --- | --- | --- |
| `retrieve` 支持 `limit_tokens`、`tokenizer` | `token_budget` | 引入统一的 `o200k_base` 参考分词预算，消除 JSON 图谱、多语言与英文自然语言在“字符/Token 比”上的 2–3.5 倍偏差。 |
| `observe` 返回 `attention_candidates` / `POST /attention` | `attention` | 零业务模型推理开销的前瞻触发预筛。开启 `agent.attention_gated_observe: true` 后，当后端未标记候选承诺时，`SameModelAgent` 直接跳过业务模型的 `MODE: OBSERVE` 调用。 |
| `POST /expand`（`{item_ids, limit_chars, limit_tokens, tokenizer}`） | `expand` | 当 `agent.memory_tools_max_hops`（1–2）启用时，供 `SameModelAgent` 发起受控只读多跳图谱展开，并与初始检索严格共享同一总渲染记忆预算。 |
| `POST /export_state` 与 `POST /restore` | `persisted_state` | 支持 Track A 在 `MIB-Core-0.2-Session-Dev`（`session_isolation: "persisted_state"`）下执行真实跨会话重建评测；`0.1` 后端或未声明 `persisted_state: true` 的后端仍会在预检前被明确拒绝。 |

在实验配置的 `memory_backend` 中设置 `"protocol_version": "mib-memory-backend/0.2"`（或 `"auto"` 自动探测 `v0.2` 并优雅回退至 `v0.1`）。

## 命令、并发与断点续跑、SDK

```bash
mib-memory-backend-benchmark experiment.json \
  --output-json backend-report.json \
  --max-concurrency 4 \
  --checkpoint /tmp/backend-run \
  --resume
mib verify-score backend-report.json
```

`--checkpoint <prefix>` 会将冻结锁与已完成的 `(instance, repetition)` 单元以 `fsync` 持久化至 `<prefix>.lock.json` 与 `<prefix>.units.jsonl`，崩溃或中断后可通过 `--resume` 精准续跑而不重跑已完成单元。

开箱即用的 `mib-memory-backend/0.2` 服务端 SDK 详见 Python（`mib_runner.sdk.MIBMemoryBackendBase`、`serve_memory_backend_http` 及参考示例 `examples/sdk/memory_backend_v02_server.py`）与 TypeScript（`sdk/typescript`）。
