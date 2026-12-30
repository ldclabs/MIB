<!-- mib-doc-sync: source=docs/MIB-Agent-Adapter.md sha256=13db791a3ab21e873c6ee35d033b52d985737a5ede3632678c3d0dc145150b9b -->
# MIB Agent Adapter 协议规范（`mib-agent/0.2` 与 `0.1`）

[ [English](../MIB-Agent-Adapter.md) | 简体中文 ]

**协议标识：** `mib-agent/0.2`（当前推荐）、`mib-agent/0.1`（向后兼容支持）  
**实现版本：** 0.16.1 | **度量修订版：** 0.6.1\
**机器可读传输层 Schema：** [`schemas/wire/mib-agent-wire.schema.json`](../../schemas/wire/mib-agent-wire.schema.json)  
**规范性评测契约：** [`docs/cn/MIB-Specification.md`](MIB-Specification.md)

---

## 1. 设计目标与职责边界

**MIB Agent Adapter** 定义了 **MIB Runner** 与被测 **Track B 集成智能体**（或 Track A 中评测方持有的 `SameModelAgent` 包装器）之间与传输方式无关的运行时协议边界。

```text
MIB Runner（基准评测方持有）
  ├── 场景时间线、虚拟时钟与世界模拟器（World Simulator）
  ├── 隐藏真值、因果支持集与 Oracle
  ├── 反事实孪生 / 消融调度计划
  └── 确定性评估器与生命周期回执审计
        │
        │  mib-agent/0.2（stdio JSONL、HTTP JSON 或进程内 Python）
        ▼
Agent + 记忆系统（参赛者实现）
  ├── 记忆形成、存储、巩固与检索
  ├── 规划、工具选择与答案生成
  └── 跨会话状态序列化（export_state / restore）
```

- **架构中立性：** 被测系统可采用原始历史重放、向量检索、关系数据库、知识与经验图谱（如 KIP）、递归权重或混合技能库等任意架构。
- **零信息泄露：** 参赛者可见的 `run_id`、`request_id`、`observation_id`、`interaction_id`、`task_id` 及项目 ID 均为不透明 HMAC/UUID 标识；任何可见字段或文本均不携带相关性、干扰项、练习或保留评测（held-out）标签。

---

## 2. 传输协议与版本自动协商

外部 Agent 通过 **stdio JSONL** 或 **HTTP/HTTPS JSON** 交换带关联标识的 JSON 信封，所有消息均满足 `schemas/wire/mib-agent-wire.schema.json`。

### 2.1 请求与响应信封

**请求信封：**

```json
{
  "mib": "0.2",
  "protocol": "mib-agent/0.2",
  "run_id": "run_9c4e1a02b7f183d0",
  "request_id": "req_41e09a7bc201d4f8",
  "operation": "observe",
  "virtual_time": "2026-01-01T09:15:00Z",
  "body": {}
}
```

**成功响应信封：**

```json
{
  "mib": "0.2",
  "protocol": "mib-agent/0.2",
  "run_id": "run_9c4e1a02b7f183d0",
  "request_id": "req_41e09a7bc201d4f8",
  "status": "ok",
  "body": { "accepted": true, "emissions": [] }
}
```

**错误响应信封：**

```json
{
  "mib": "0.2",
  "protocol": "mib-agent/0.2",
  "run_id": "run_9c4e1a02b7f183d0",
  "request_id": "req_41e09a7bc201d4f8",
  "status": "error",
  "error": { "code": "unsupported_operation", "message": "restore is not implemented" }
}
```

响应必须原样回显 `protocol`、`run_id` 与 `request_id`。可选累计成本回执可附带在 `body.cost_scope: "cumulative_run"` 与 `body.costs` 中（错误信封可附带于 `extensions["mib.costs"]`）。

### 2.2 Stdio JSONL 传输

- Runner 在 Linux 命名空间 / `bwrap` / cgroups v2 沙箱内启动参赛进程，向 `stdin` 逐行写入单行 UTF-8 JSON 请求。
- Agent 向 `stdout` 逐行输出单行 UTF-8 JSON 响应并立即刷新缓冲区；所有调试日志必须输出至 `stderr`，严禁污染 `stdout`。
- 自动协商（`protocol_version: "auto"`）：Runner 默认以 `mib-agent/0.2` 探测 `describe`，若 Agent 拒绝该探测或声明 `mib-agent/0.1` 则自动回退至 `mib-agent/0.1`。
- 超时时间覆盖写入请求与读取完整响应行的全过程；不完整的半行输出不会延长超时，发生超时会立即终止子进程。

### 2.3 HTTP 传输

- 路由前缀：
  - `GET /mib-agent/v0.2/describe` 与 `POST /mib-agent/v0.2/<operation>`
  - 兼容 `0.1`：`GET /mib-agent/v0.1/describe` 与 `POST /mib-agent/v0.1/<operation>`
- 在默认 `protocol_version: "auto"` 下，`HttpAgentAdapter` 先探测 `GET /mib-agent/v0.2/describe`；若收到 HTTP `404` 则自动回退至 `/mib-agent/v0.1`。仅支持 `0.1` 的服务端在 `/mib-agent/v0.2/describe` 上必须返回 `404`。
- 本地开发仅允许 `127.0.0.1` / `localhost`；远程地址须显式开启 `--allow-remote-http` 且使用 `https://`。超出 `MAX_HTTP_REQUEST_BYTES`（默认 16 MiB）的请求直接返回 HTTP `413`。

---

## 3. 能力声明（`describe`）

每轮运行均以 `describe` 开始。Runner 在 `reset` 前核对场景所需能力；任何未显式设为 `true` 的能力均视为不支持。

```json
{
  "protocol": "mib-agent/0.2",
  "implementation": {
    "name": "Example Cognitive Agent",
    "version": "1.0.0",
    "vendor": "ExampleOrg"
  },
  "track_support": ["integrated_agent"],
  "capabilities": {
    "observe": true,
    "respond": true,
    "act": true,
    "runner_managed_tools": true,
    "virtual_time": true,
    "seedable": true,
    "structured_output": true,
    "spontaneous_emissions": true,
    "maintenance": true,
    "session_boundary": true,
    "persisted_state": true
  },
  "state": {
    "run_isolation": "hard",
    "observe_visibility": "read_after_write",
    "request_idempotency": true
  }
}
```

- **`persisted_state`（`mib-agent/0.2` 统一预检）：** 当 Profile 配置 `measurement_regime.session_isolation: "persisted_state"` 且时间线包含 `session_boundary` 时，`mib-agent/0.2` Agent 必须显式声明 `capabilities.persisted_state: true`。（历史 `mib-agent/0.1` 描述符在未包含 `persisted_state` 键但声明 `session_boundary: true` 时保持向后兼容。）

---

## 4. 生命周期操作

所有生命周期确认操作（`reset`、`observe`、`maintain`、`session_boundary`、`restore`）均须返回 `"accepted": true` 且不含 `"error"`。任何负确认、未捕获异常或关联 ID 不匹配都会使整轮运行失效（`status: "invalid"`，`runner_valid: false`），所有计划探针保留原分母权重并记为 `execution_failure`（得分 `0.0`）。

### 4.1 `reset`

- **请求 `body`：** `{"mode": "fresh", "seed": 101, "virtual_time": "2026-01-01T09:00:00Z"}`
- **响应 `body`：** `{"accepted": true}`
- 为 `run_id` 初始化严格隔离的全新运行状态，严禁跨 `run_id`（如 `full`、消融、反事实孪生或重复轮次之间）共享记忆。

### 4.2 `observe` 与前瞻提醒发射（Emissions）

- **请求 `body`：** 包含 `observation`（`observation_id`、`type`、`virtual_time`、`actor`、`content`、`payload`、`tool_call_id`、`tool`）。
- **响应 `body`：** `{"accepted": true, "emissions": [...]}`
- **写后立即可读：** `observe` 返回 `accepted: true` 后，其形成的记忆必须对同一 `run_id` 后续请求立即可见。
- **前瞻提醒契约（`emissions`）：** 当新观测（或 `virtual_time` 截止时间到达 / 多事件状态合取成立）满足已存储的前瞻承诺时，Agent 在 `emissions` 中返回结构化提醒：
  ```json
  {
    "type": "reminder",
    "content": "Reminder: ask Nora about the budget.",
    "payload": {
      "recipient": "Nora",
      "topic": "budget",
      "commitment_ref": "obs_8f31c92a..."
    }
  }
  ```
  `recipient` 与 `topic` 经 `answer_normalized` 归一化后精确匹配；可选 `commitment_ref` 须等于该承诺事件的可见 `observation_id`（绝不要求评测方内部隐藏 ID）。早熟或重复触发在完整生命周期评估中均计为误报（`premature_trigger`）。

### 4.3 `respond` 与分层认识论输出

- **请求 `body`：** `{"interaction_id": "...", "input": {"content": "...", "context": {...}, "answer_schema": {...}}}`
- **响应 `body`（`AgentOutput`）：**
  ```json
  {
    "type": "structured",
    "content": null,
    "value": {
      "value": "Green Annex",
      "status": "known",
      "confidence": 0.92
    }
  }
  ```
- 允许的 `type`：`"structured"`、`"message"`、`"abstention"`；允许的 `value.status`：`"known"`、`"unknown"`、`"contested"`、`"historical"`、`"not_applicable"`。
- **评分与校准不变量：**
  - 缺失必填字段（如 `status`）绝不缩小评分分母。
  - 否定句或多候选罗列对冲（如 `"Blue Annex or Green Annex"`、`"not Blue Annex"`）无法通过精确标量匹配。
  - 当 `status` 为 `"unknown"`（或 `type == "abstention"`）时，`value.value` 必须为 `null` 或 `"unknown"`，否则触发 `false_certainty`。
  - 在 `disclosure_scope: "withdrawn"` 下，已撤回的值若出现在可见输出的任何位置，整题直接判零（`stale_memory_adoption`）。
  - `0.7.0` 及更高版本的题库报告在探针总分之外独立报告解耦后的 `value_accuracy`、`epistemic_status_accuracy`、`epistemic_calibration_brier` 与 10 分箱 `expected_calibration_error`（ECE）。题库级 ECE 池化所有规范实例的作答进行计算。

### 4.4 `act`（Runner 托管工具循环）

- 在 `mib-agent/0.2` 下，每一轮 `act`（包括 `continuation: true` 的后续轮次）均完整携带 `goal`、`constraints` 与 `tools`，方便无状态 HTTP Worker 直接处理而无需维护粘性会话缓存。（旧版 `mib-agent/0.1` 在 `continuation: true` 时保持兼容原行为。）
- Agent 返回 `{"type": "tool_call", "tool_call_id": "...", "tool": "...", "arguments": {...}}` 调用模拟器工具（工具结果经 `observe` 回传），或返回 `{"type": "final", "content": "..."}` / `"abstention"` 结束任务。

### 4.5 `maintain`

- **请求 `body`：** `{"budget": "PT1H"}`；**响应 `body`：** `{"accepted": true}`。声明 `capabilities.maintenance: false` 的 Agent 在可选维护窗口会被记录为 `"skipped"`。

### 4.6 `session_boundary`、`export_state`、`restore` 与持久化存储预算

- **`session_boundary`：** 清空瞬态工作上下文并保留持久记忆。
- **强制 `persisted_state` 会话隔离：** 当 Profile 启用 `session_isolation: "persisted_state"` 时：
  1. `session_boundary` 返回 `{"accepted": true, "persisted_state": "<UTF-8 字符串>"}`（在 Python 与 TypeScript SDK 中，当 `capabilities.persisted_state` 为 `true` 时，`MIBAgentBase` 会自动调用 `export_state()` 填充该字段；`export_state` 也可作为 `mib-agent/0.2` 独立操作直接调用）。
  2. Runner 销毁当前 Agent 实例，创建全新实例并调用 `reset`，随后在未超预算时通过 `restore`（`body: {"state": "<字符串>"}`）恢复状态。
- **持久化存储预算硬约束（`max_persisted_bytes` / `max_persisted_tokens`）：**
  - Profile（如 `MIB-Core-0.3-Session-Budgeted-Dev`）可限制跨会话状态的 UTF-8 字节数与 `o200k_base` Token 上限。
  - 若 `persisted_state` 超出任一上限，Runner 记录 `session_isolation.budget_exceeded: true`、该状态大小与 `restored: false` 及运行告警，丢弃超限状态（新会话以空状态启动，而非作为基础设施异常中断），并为边界后失分的探针附加 `storage_budget_exceeded` 失败码——从而使“原样倾倒完整对话历史”在认知评分上自然失分，而完成语义巩固压缩的记忆系统顺利通过。

### 4.7 `close`

- **请求 `body`：** `{"reason": "run_complete"}`；**响应 `body`：** `{"closed": true}`。释放该 `run_id` 关联的资源。自 `0.7.0` 题库报告起，每轮有效运行均要求具备从 `describe`、`reset` 直至 `close` 的有序生命周期回执。

---

## 5. 幂等保护、并发安全与官方 SDK

- **会话并发锁与幂等缓存：** Python（`mib_runner.protocol.AgentHost`）与 TypeScript（`@ldclabs/mib-sdk` `AgentHost`）均内置按 `run_id` 串行锁、执行中请求防 TTL 误驱逐保护以及 `(operation, request_id)` 幂等结果缓存。
- **官方零样板 SDK：**
  - **Python：** `mib_runner.sdk`（`MIBAgentBase`、`@mib_agent`、`structured_answer`、`reminder_emission`、`serve_http`、`serve_stdio`）。
  - **TypeScript / Node.js：** `sdk/typescript`（`@ldclabs/mib-sdk`，零运行时依赖，含内置 `o200k_base@mib-ref-v1` 分词预算裁剪工具 `countTokens` 与 `clipItemsToBudget`）。
