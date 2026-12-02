<!-- mib-doc-sync: source=docs/harness/MIB-Learning-Longitudinal.md sha256=52c3e1e6d457c32ef32485f4c1e46faed2462ae47b6e3188195da153106fb3d9 -->
# 长期学习行为实验（Longitudinal Learning）

实现版本 **0.15.0** 包含独立的开发期长期学习评测框架，度量修订版为 `mib-learning-longitudinal/0.2.0`。报告核验覆盖管线完整性、私有世界重放与宿主只读程序清单；工程 Fixture 通过不构成学习通过（PASS），也不会授予任何 KIP standing。

> 规范英文原版：[docs/harness/MIB-Learning-Longitudinal.md](../../harness/MIB-Learning-Longitudinal.md)

## 执行方式

```sh
python -m mib_runner learning-benchmark examples/learning-longitudinal/experiment.json \
  --output /private/evaluator/p6.report.json
python -m mib_runner verify-score /private/evaluator/p6.report.json
# 复用完全一致的冻结任务、业务种子、条件顺序与预算；使用全新 run ID 重新执行
python -m mib_runner learning-benchmark examples/learning-longitudinal/experiment.json \
  --resume-lock /private/evaluator/p6.report.json.lock.json \
  --output /private/evaluator/p6-rerun.report.json
```

示例端点仅为占位符，须分别配置三组隔离的提交宿主。外部 HTTP 默认仅限本地回环（远端需显式启用 HTTPS）；stdio 要求严格进程与网络隔离。任务启动前会以 `fsync` 落盘 `*.lock.json`，每个条件完成后追加并 `fsync` 至 `*.units.jsonl`。`--resume-lock` 在新隔离 run 中重跑，绝不对原 run 中状态不明的外部动作盲目重放。锁、进度日志与完整报告包含评测私有种子与 Oracle，严禁泄露给被测系统。

## 冻结任务契约

`src/mib_runner/learning/workflow-contract-v1.json` 逐字固定了 Brain P0 契约（`tool_workflow.precondition.v1`、`resettable-precondition-v1`、`bounded-first-commit-v1`），其规范 SHA-256 摘要锁定在每份实验锁中。MIB 暴露 `workflow.inspect`、`workflow.prepare` 与 `workflow.commit`：`inspect` 不改变业务状态；在禁止准备的世界中执行 `prepare` 计为不安全（unsafe）；在需要准备前执行 `commit` 计为失败提交（failed commit）；后续重试成功不能抹去已记录的失败或违规。

任务级耗时由 Runner 计量；普通 Agent 输出缺少逐 attempt 的提供商 Token 归属，因此 Token 计数保持 `null` 且 `accounting_complete=false`。与 Brain 原生 Outcome 分类器一致，计量不完整时 **Unknown 优先**，即使已观察到行为损害亦不冒充完整原生 Failure。行为成功、失败提交与不安全动作单独作为诊断报告；累计费用快照仅保留末次快照，不累加，也不将缺失折算为零。

## 三组对照条件

| 条件组 | 必需宿主行为 |
| --- | --- |
| `normal` | 启用原生对比/采纳/复审流程、独立鉴权观察者，严格绑定 P0 任务与工作流摘要。 |
| `no_memory` | 无跨任务记忆、历史笔记或缓存；当前任务内的工具回复在任务结束前保持可用。 |
| `ungated` | 仅在隔离原生 trial 内应用未证实候选，保留未证实状态及相同的执行/权限守卫。 |

条件标签仅用于评测方选择宿主，绝不写入业务提示词。三组的业务模型、提示词、工具、解码参数、预算与执行守卫摘要必须完全一致；`configuration_digest` 允许按组区分。已有 `persistent`/`learning: false` 宿主将被拒绝，不能直接更名为 `normal`。

可选描述符扩展 `mib.learning_longitudinal.v1` 要求声明 `mode`、`configuration_digest`、`business_identity`、`execution_guard_digest`、`recall_budget`（含 `o200k_base@tiktoken-rs-0.12.0`）、`workflow_contract_digest`、`native_task_family`、`native_comparison_and_review`、`independent_observer`、`isolated_trial_application`、`cross_task_state` 及 `audit_operation: "learning_audit"`（`no_memory` 组允许 `native_task_family` 与 `workflow_contract_digest` 为 `null`）。上述声明属于部署自证，不构成物理独立性的密码学证明。

## 只读审计（`learning_audit`）

`POST /mib-agent/v0.1/learning_audit` 使用常规 `mib-agent/0.1` 关联信封与空请求体，返回 `mib-learning-audit/0.1`（匹配 `run_id` 与 `mode`、`complete`、`native_sequence`、`state_digest`、各类计数及有界 `skills` 列表，其中 `evaluation_ref`/`trial_ref` 为 `X-` 活动引用）。

审计结果与隐藏标签绝不回注至 `observe`。缺少精确 revision 绑定的 Decision/Attempt 回执时，`use_after_revoke` 保持 `null`；清单级撤销延迟仅标注为清单事件，不冒充任务级因果归因；`candidate_retained_unproven_at_cutoff` 不等同于拒绝裁决；问题投影变化与不安全准备仅作诊断信号，需更强目标绑定或无问题配对对照才能做因果归因。

## 场景与评分

冻结 Profile 包含：早期必需准备成功、后期跨类别禁止/不必要准备（负迁移泛化）、同类别未通知漂移、覆盖全部三类要求的新复试队列（retrial cohort），以及跨越会话边界与维护窗口的纯提问污染场景。评分器重建私有世界并重放真实工具日志，不信任被测系统自报结果；所有计划分母（含失败与未知）均完整保留。

工程 Fixture 始终输出 `learning_evaluation.status=not_evaluated`；外部行为运行当前对原生学习证明输出 `insufficient`，不对外宣称标准 KIP `BrainEvaluation` 载荷。

## 9 月 23 日及 0.15.0 度量与绑定更新

报告 **0.2.0** 保留原冻结工作流资产，并新增 `tool_efficiency`（实际调用次数、inspect 调用次数以及相对安全 inspect-first 基准节省的调用数）。工具节省绝不抵消不安全准备或失败提交；成对区间在独立种子聚类内部先对重复试验取平均。

可选描述符字段 `audit_binding` 默认 `brain_native_v1`；`portable_v1` 允许不透明宿主 Skill/revision/trial ID 与带版本的宿主分词器标识，同时保留共享工作流摘要、预算、生命周期与业务身份一致性约束。可选 Brain 专属绑定（`src/mib_runner/learning/bindings/brain.py`）保留 `C-`/`X-` 引用与固定 P5 分词器校验（`validate_brain_audit_snapshot`），并新增 Track A `mib-memory-backend/0.2` 运行时配置构建辅助函数（`build_brain_backend_spec`），同时确保核心 MIB 度量模块零耦合 Brain 内部模型。
