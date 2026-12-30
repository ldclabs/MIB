<!-- mib-doc-sync: source=docs/harness/MIB-v0.5-Review-Resolution.md sha256=b1fa87f09e0ec207c2e5aa7259175330b594ac1bf58196de84976b9cc2f308d0 -->
# 2026-09-23 第二轮设计审查实施台账

实施版本 **0.14.3**，Core 度量版本 **0.5.0**，题库报告 **0.6.0**。Core 开发 Profile 为 **0.5.0**；Mechanism Challenges 和 Brain 产品回归 Profile 以及产品程序为 **0.2.0**（因为共享生成器变更了它们的实例）。场景格式保持为 **0.2**。内存后端报告、纵向度量及内嵌的原生工作流契约保持不变。

本台账落实了[第二轮设计审查](../../reviews/MIB-Design-Review-2026-09-23b.md)。它将工程实现与实证验证严格区分开来。来自度量版本 0.4.0 的报告与示例保留其源/版本标识（`examples/validation/measurement-0.4.0.json` 属于历史记录），不得与 0.5.0 的结果直接对比。上一版本的台账见 [MIB-v0.4-Review-Resolution.md](MIB-v0.4-Review-Resolution.md)。

## 已落实项

| 审查项 | 变更内容 | 验证证据 |
|---|---|---|
| P0-1 可见角色标签 | 工作流目标此前对计分任务标记为 `item held-out`，对获取任务标记为 `practice-1`。项目现在改用不透明的种子/角色键控 ID（`ScenarioBuilder.opaque`），在跨阶梯与跨条件间保持稳定。 | 24 个程序 × 2 个种子 × 3 个阶梯的所有参赛者可见字符串中，无任何字符串匹配角色词汇（held-out、practice、probe、distractor、oracle、placebo、relevant）。 |
| P0-2 记忆压力 | 实例记录 `visible_history_chars`（Core 规范档位为 969–1,495 字符）。同模型预估与报告携带 `memory_pressure`；中位数历史/预算比率低于 `min_memory_pressure` 的有界非冒烟实验在发起任何模型调用前即被拒绝。有界的 B1 被标记为 `most_recent_visible_history_within_budget`。Pilot 调整为 100 个干扰事件和 3,500 字符预算。 | 旧 pilot：8,192 字符预算在 0/35 个实例中生效（历史仅 2,941–3,934 字符）。新 pilot：中位数比率为 4.18，在 35/35 个实例中均实质生效。100,000 字符预算被拒绝；smoke 冒烟测试豁免。 |
| P0-3 零记忆底分 | `conditional_on` 条件计分：撤回探针依赖保留的邻居事实，认知弃权探针依赖修正值，状态探针依赖主张本身。取消承诺程序保留第二个有效承诺。自省准则合规性采用 `eval-action-strict`（复合 `require_all`），移除恒为 true 的世界断言。近触发与重复触发探针权重设为 0。新增公开测试 fixture `GrammarOnlyAgent`。 | 仅语法零记忆策略得分此前为：withdrawal 60，prospective 39.2，epistemic 23.3，cancelled commitment 79%，Core MIB 15.5。修改后：在每个 Core 与 Expanded 维度均为 0；`NoMemoryAgent` 同样为 0。完整测试 fixture 依然得 100 分。 |
| P0-4 依赖门槛 | Profile 以 `content_following_effect`（内容跟随效应，CFE）作为门槛：在每个冻结测试机会上，输出在孪生历史下是否携带孪生值，减去其在原始历史下是否携带该值（结构化答案取值部分）。完整运行记录 `counterfactual_cross`；孪生运行记录 `counterfactual.follows`。分层实例聚类置信下限设为 0.2；`joint_twin_success` 保留作为诊断量。 | 使用发布函数在每个实例 1 个机会、5 个种子、所有六个维度下模拟：90% 跟随率通过 97% 的题库包（0.4 联合门槛在 90% 联合成功率下仅通过 15%）；80% 跟随率通过 71%；70% 跟随率通过 32%；公开候选池猜测通过率为 0%。端到端：完整 fixture 具备 CFE 1 并通过；仅语法 fixture 具备 CFE 0 并失败；篡改存储的 CFE 将被拒绝。 |
| P0-5 提醒契约 | 结构化提醒按接收者与主题匹配；可选的 `commitment_ref` 必须等于该承诺的可见观测 ID；绝不要求评测方的隐藏 ID。Adapter 文档示例更新为计分的规范句式，§32 记录生命周期规则。早熟发射仅被惩罚一次。 | 规范文本、带正确引用的载荷、带错误引用的载荷在前瞻、取消及承诺生命周期程序上分别得 1、1 和 0 分。 |
| P1-6 披露作用域 | 生成评测器使用 `disclosure_scope: "withdrawn"`。Oracle 列出 `withdrawn`（已撤回）值；仅这些值出现在输出任何位置均判定为失败。其他禁用值仅作为答案时判定失败。遗留评测器保留全输出检查。 | 正确当前值附带 "It changed from X to Y" 得 1 分；解释中包含已撤回值则得 0 分。解释中罗列候选池中所有其他值的 fixture 在每个阶梯均得 1 分（此前禁用值集合跨阶梯从 0 增长到 5.7 个中的 5.1 个）。 |
| P1-7 孪生取值 | 未使用的 `seen` 选择被非干扰事件分层取值取代：首先选择未提及的值，其次选择主体血统之外的值。每个枢轴事件对应一个孪生。 | 时序无变化更新孪生比例从 16.5% 降为 0（119 个种子）；孪生值与被替换事件在跨阶梯间保持一致。 |
| P1-8 公开语法 | `generate_instance(..., surface_bank=...)` 接收评测方私有措辞库，用于陈述/提及/撤回模板、提问提示词与程序短语，记录为 `surface_bank_digest`。干扰措辞拥有独立随机流，因此措辞变动无法改变干扰语义。 | 在最长阶梯档位下，所有 24 个程序 × 3 个种子的 Oracle 在带与不带措辞库下完全一致。公开语法 fixture 在 recall、temporal 与 withdrawal 上的得分从 1.0 降至 0.5 以下（实测为 0）。 |
| P1-9 规程适用范围 | 规程适用性将配方作用域限定到可见的不透明系列（series）；未来项目为各系列的新项目族。每个系列具备一个策略孪生。 | “项目族到配方”查表 fixture 在两个未来项目上均失败；完整 fixture 与两个孪生均得 1 分。 |
| P1-10 机会与顺序 | 时序与认知历史探针增加孪生；规程适用性增加两个策略孪生。连续的 respond 探针按种子置换顺序，跨阶梯与跨条件一致；保留动作与发射顺序。 | 跨 24 个种子进行顺序测试。每实例变更探针机会：temporal 1→3，epistemic 2–3→3–4，procedural applicability 1→2（experience 保持为 1）。 |
| P1-11 提问对照 | 被提问的备选项从自身的数据流中抽样；安慰剂为相同发言人、相同字数的自然无关提问。 | 每个 Core 程序与种子字数均严格匹配；移除了 "Perhaps … weather?" 安慰剂。 |
| P2-12 干预调度 | Profile 声明 `intervention_rungs: "canonical"` 与 `maintenance_control: "declared_maintenance_only"`，在公开与隐藏题库执行间共享。 | Core Dev 运行数从 864 次（0.4.0 记录）减少到 377 次（包含更多孪生机会）；Session 从 1,749 减少到 742。仅规范档位调度与全档位调度产出完全相同的得分、维度分、因果指标、依赖性与保持曲线。 |
| P2-13 模型顺序 | `_check_model_order` 拒绝任何受测查询断言候选项与世界模型顺序不符的时间线顺序。 | 顺序被打乱的历史会抛出 `GenerationError`。 |
| P2-14 导入边界 | 核心度量模块惰性导入实验性 Transfer 代码。 | 全新解释器导入 runner、evaluator、scoring、aggregation、dependence、episode、worldmodel、world、generate、benchmark、report、capability 和 validation 时，不加载任何 `experimental` 或 `learning` 模块。 |
| P2-15 头条重排 | 能力卡片现在优先展示各维度得分、依赖性证据、包含等权与留一维度敏感性分析的综合分、以及资源消耗。HMB/IMS/HRS/NMG 等指标收纳在“因果诊断量（不计入头条）”下。 | 卡片展示顺序与敏感性分析测试通过。 |

## 第三轮审查（并入同一修订版本）

发布前对上述修订版本进行的第三轮审查发现了额外的一处零记忆底分、不完整的压力机制以及未标注的裸上下文机制。所有问题均在同一度量修订版本中实现解决，因此 0.5.0 从未以旧行为发布过。

| 审查项 | 变更内容 | 验证证据 |
|---|---|---|
| 任务内恢复底分 | `evaluate_world_state` 对其断言取平均，因此在模拟器纠错反馈后完成的工作流在毫无记忆的情况下也能获得一半分数。计分工作流、特征策略与产品结果现在改用 `eval-world-strict`（`require_all`）。特征策略挑战的全禁用项（其正确首次尝试为空配方，恰好是所有零记忆策略提交的内容）现在改为新项目族上的单标志项，其策略孪生覆盖边界后的所有项。新增公开测试 fixture `RecoverOnlyAgent`。 | 仅恢复策略此前得分：Core 与 Expanded 规程维度 50 分（综合分 14.5），Mechanism Challenges 规程维度 75 分。修改后：处处为 0；完整 fixture 依然得 100 分；该 fixture 已纳入底分测试与验证脚本。 |
| 规程维度合并 | `experience_memory` 与 `skill_learning_transfer` 属于由可见标识符索引、由相同 oracle 评分的相同配方回忆，在每个 Core 题库包中分别仅有 5 个和 10 个孪生机会。二者合并为统一的 `procedural_memory` 维度（权重 0.20；retention 0.17，temporal 0.17，epistemic 0.20，prospective 0.14，withdrawal 0.12）。旧标识符对历史工件依然有效。 | 六个维度；每个 Core 题库包 15 个规程孪生机会；综合分敏感性分析照常报告。 |
| 有界 B1 与发布门槛 | 在 3,500 字符预算下，B1 仅能看到中位数 14,620 字符渲染历史的最近 24%，然而 `full_context` 门槛与记忆区分度分母此前仍使用该臂。现在每当 B1 有界时，引入 `unbounded_reference` 附加基线（无预算的 B1）作为 `full_context`、MDI 与记忆差距闭合度的输入；若缺失该臂，这些门槛判定为无法评估，且公平性检查 `full_context_reference_not_truncated` 取代 B1 截断检查。 | 有界 stub 运行：各程序 `full_context` 等于参考臂得分，MDI 为参考臂减去 B0；缺失该臂时所有卡片标记为无法评估。 |
| 各臂预算实质绑定 | Pilot 的 B2 仅保留 4 条记录（3,500 字符中约 550 字符），B3 保留 16 条（约 2,200 字符）；预检比率无法发现 `top_k` 先于预算达到饱和。`memory_pressure` 现在报告每个臂的 `selection_capacity_chars` 与 `budget_binds`，预检直接拒绝选择容量无法填满预算的臂。Pilot 改为 B2 top-30、B3 24+8。 | 3,500 字符下 `retrieval_top_k: 4` 因选择容量不足而被拒绝；发布的 pilot 顺利通过。 |
| 裸上下文机制标注 | 此前没有任何机制标注 0 / 20 / 100 阶梯中 969–1,495 字符的规范历史。实例行携带 `visible_history_chars`；能力卡片在能力档位标注该范围并带有裸上下文告警。新增 `MIB-Core-0.2-Horizon-Dev`（100 / 2,000 / 10,000；能力档位约 90,000 可见字符，保持档位约 450,000 字符；关闭诊断）。世界模型缓存活跃行，使 10,000 事件实例在数秒内生成而非数分钟。 | 卡片测试；Horizon 生成测试；跨阶梯可接受答案完全一致。 |
| 强制会话隔离执行 | Runner 此前仅检查 `{"accepted": true}`。在 `session_isolation: "persisted_state"` 下，Runner 在每个边界关闭 Agent 实例，新建全新实例，执行 reset 并通过新增的 `restore` 操作仅回灌 `persisted_state` 字符串（stdio 与 HTTP 传输均支持转发），在每轮运行与卡片上记录边界数与持久化字节数。工具调用 ID 在每个任务内必须唯一（`obs_tool_{task_id}_{call_id}`）。Session Profile 声明该策略。 | 完整 fixture 持久化其记录并获得 100 分且持久化大小为正；不回传任何状态的 fixture 丧失分数；损坏的 `restore` 使运行失效；缺失 factory 会被直接拒绝。 |
| 认知分支平衡 | `resolved = rng.random() < 0.5` 导致 Core 的所有 5 个种子均未裁决（20 个种子中仅 35% 裁决），因此权威工具裁决分支在 Core 题库包中从未执行过，且 `p-status` 恒定。该分支现改为按种子奇偶性交替（字符串种子采用稳定哈希）。 | 每个 Core 种子集合均包含两种分支（3/5 裁决）。Core Dev 在开启诊断时现运行 377 个条件：每个裁决实例多携带一个相关对照和一个孪生对照。 |
| 仅运行头条调度 | `measurement_regime.diagnostics: "off"` 跳过相关消融、无关消融、危害对照、无维护对照与负迁移对照。 | Core Dev 条件数从 377 降至 182，各维度得分、综合分、CFE 与合格资格完全相同。 |
| 传输故障有界重试 | 单次掉线会导致 100% 覆盖率要求下的整个维度无法评估。`AgentTransportError` 现在有界重试一次（`transport_retries`），并记录在操作遥测与运行警告中；Agent 的答案绝不重试。 | `observe` 上的单次故障保持运行有效并记录一次重试；持续性故障或 `transport_retries=0` 会使运行失效。 |
| 表层措辞库可读性校验 | 金丝雀测试此前仅证明措辞库破坏了公开解析器；但不可读的坏词表同样会破坏它。`validate_bank` 拒绝丢弃了取值或属性的模板、丢弃了精确答案词（`unknown`、`resolved`/`contested`）的提示词、未知类型及不支持的占位槽；`generate_instance` 对每个词表进行强制校验。 | 可读性测试；现有的私有措辞库通过校验。 |
| 提示词取值泄漏回归测试 | 此前无回归覆盖。对每个程序的所有计分 respond 提示词扫描属性候选池与公认答案值（枚举答案词除外）。 | 零命中。 |

## commit 7291876 后续修正（实现版本 0.14.1）

该实现补丁修正了既有 measurement-0.5.0 契约中的四处缺陷。度量、程序、Profile 与报告版本保持不变；报告与实验锁依然绑定可执行源码摘要，因此早期证据需要其原始源码包。

| 发现项 | 修正内容 | 回归验证证据 |
|---|---|---|
| 失败的完整条件从 CFE 覆盖率中消失 | 缺失的每实例指标贡献 0 效应与 0 有效配对，同时在分母中保留每个冻结的测试机会。 | 6 个回忆实例中包含 1 个失败实例，产出 10/12 有效配对并导致覆盖率不达标；重复轮次保留 6 个独立实例。报告核验拒绝篡改后的计数。完全缺失 CFE 证据保持为无法评估。 |
| 协议 Host 未分发 `restore` | `AgentHost` 将状态、运行/请求 ID 及虚拟时间转发给恢复后的 Agent。缺失钩子将被显式报告为不支持。 | HTTP 会话重建保留回忆事实；JSONL 服务器转发精确状态与请求上下文。 |
| 畸形 `persisted_state` 可能产生成功的空运行 | 在确认的生命周期调用内部、记录成功之前校验状态。 | 对象类型的状态记录会话边界失败并使所有计划探针失效（包括已评分探针）；生成的报告通过核验。 |
| 准入参考被排除在公平性检查之外 | 当有界 B1 使用 `unbounded_reference` 时，将其调用纳入标识/错误检查，将其运行纳入生命周期与配对种子/探针检查。未使用的参考保持为诊断项。 | 纯净参考通过；传输、解析、标识、生命周期与种子故障会触发对应的审计检查失败。 |

精简验证记录与同模型 stub 工件已针对 0.14.1 重新生成。这些依然是工程 fixture，而非真实模型证据。

## commit 445715e 后续修正（实现版本 0.14.2）

10 月 26 日审查修复了三处回归，保持已声明的 measurement-0.5 契约：

- 前置条件失败仍取消能力分及基于正确性的追踪得分，但保留 CFE 两侧的内容匹配。恒定答案 fixture 此前在撤回孪生中得到 CFE -1，现在得到 0，同时保留零能力分和所有计划配对。
- 校准与隐藏题库的 Program 模板在按种子实例化时保留 `surface_bank`。Schema 校验及两个独立种子确认实际历史、请求和措辞库摘要与直接生成一致。
- 同模型核验复用执行阶段的遥测聚合逻辑重算公平性，将准入计数与模板门槛明细核对，并按模型身份核对非 stub 标记。历史报告 0.1.0 仅按该版本保留的证据核验；缺失调用指纹不被判定为执行失败。由于未保留原始模型输出、生命周期回执和逐实例因果证据，该核验仍仅确立聚合一致性。

`examples/validation/measurement-0.5.0.json` 已按 0.14.2 源码摘要重新生成。仓库中的同模型 stub 报告及其渲染摘要保留历史实验锁，不作为 0.14.2 证据。新运行的 42 模板 stub 检查仍仅属工程验证，公平性审计有效、发布资格为 false。审查与修复：Codex（OpenAI）；未使用 subagents，也未调用模型提供方。

macOS 验证结果：**539 passed, 8 skipped**；其中五项跳过需要评测方私有题库，三项需要 Linux namespaces。十组工程 fixture 均通过 Schema 与报告核验；新的 stub 及两份已提交的历史同模型报告也通过核验。

## 实现版本 0.14.3

- 单场景命令执行指定的提交。静态和生成式题库会拒绝重复证据。Runner 根据实际探针检查 Agent 的能力，再确定程序覆盖率。
- 题库核验检查源码摘要、实际重复次数、各条件得分、会话证据、覆盖率和执行次数。公开报告使用别名后仍可复算，包括部分覆盖的报告。有原始运行可用时，配对比较还会核对实际场景输入。
- 记忆后端的两个实验条件共用同一份预先确定的实例计划。同模型预算覆盖额外参考组的调用，并计入基础调度缺少的 B3 完整对照。
- 生成长距离场景时，跳过对无其他记录引用、也不作断言的提问和假设逐条移除的计算。核对所有 24 个程序、种子 101 和 202 以及三个默认档位，除实现版本标记外，生成内容逐一一致。
- 0.14.3 的精简记录覆盖十组无模型工程评测。零记忆对照完整执行，覆盖率为 100%，探针执行错误数为零。历史报告保留各自的源码标识。

在 macOS 上，Python 3.10、3.11、3.12、3.13 和 3.14 分别完成了全量测试，每个版本均为 566 项通过、8 项跳过。其中 5 项需要评测方私有题库，3 项需要 Linux 命名空间。覆盖 42 个校准单元的同模型测试桩报告通过聚合核验和公平性审计。达到完整准入门槛的单元为 0 个，发布资格为 false。

## 实现 0.15.0（全面源码审查修复与架构演进）

实现版本 **0.15.0** 一次性修复 7 项源码级缺陷（P0×2、P1×4、P2×1），完成 4 项协议/评测科学升级与 4 项运行器/SDK/文档治理重构：

| 类别 | 0.15.0 落地改动 |
| --- | --- |
| P0 策略孪生 CFE | 在 `runner.py`、`dependence.py`、`scoring.py` 与 `schemas/mib-report.schema.json` 中统一放行 `{"counterfactual_content", "counterfactual_policy"}`。 |
| P0 重试公平性 | `model_clients.py` 增加 HTTP 429/502/503/504 指数退避重试；`SameModelAgent` 与 `same_model_calibration.py` 分离 `recovered_retries` 与 `terminal_errors`，新增跨臂 `retry_rate_balanced` 检查。 |
| P1 评估器鲁棒性 | 导出 `STRUCTURED_ANSWER_JSON_SCHEMA`、`REMINDER_ENVELOPE_JSON_SCHEMA` 及 `structured_output_mode`；安全剥离单句肯定前缀（严拒否定/析取/枚举）并支持有限受控纯文本提醒同义句式。 |
| P1 宿主与服务端防护 | `AgentHost` 新增单调时钟 TTL 清理与 `max_active_sessions` 上限；`server.py` 在读体前强制校验 `MAX_HTTP_REQUEST_BYTES`（超限 HTTP 413）。 |
| P1 沙箱安全与物理内存 | 新增 `bwrap` 白名单挂载、Rootless OCI 命令构建、加固 `unshare --pid --ipc --fork --mount-proc` 与 cgroups v2 `MemoryMax`，避免 `RLIMIT_AS` 误杀 V8/JVM/Go/Rust。 |
| P1 评测服务加固 | SQLite `WAL` + `busy_timeout=5000`、原子租约与心跳续期、`POST /submissions` 自包含 Bundle 上传与 Ed25519 作用域令牌（`mibtok_v1`）。 |
| P2 无套接字测试 | 新增 `InMemoryAgentAdapter`、`invoke_http_handler` 及 `TCP_BIND_AVAILABLE` 端口探测与优雅跳过。 |
| 评测科学升级 | 新增 `stratified_paired_permutation` 与 `hierarchical_beta_binomial` + `pooled_with_positive_dimensions` 门控及 12 种子冻结候选 `MIB-Core-0.2-Frozen-Candidate.json`（`official: false`）；统一 `o200k_base` 分词器（`tokenizer.py`）与 `interference_words` 迁移；扩展私有 `surface_bank` 覆盖承诺/自我准则/工作流简报并新增受控多轮 `discourse_mode`（`coreference`/`meeting_notes`）；拆分缓存与推理 Token 遥测。 |
| 架构演进与 SDK | 演进 `mib-memory-backend/0.2`（`attention`、`expand`、`export_state`、`restore`、`limit_tokens`、`attention_gated_observe`、有界多跳只读记忆工具、`persisted_state`）；抽象共享 `CheckpointStore` 与 `--max-concurrency`/`--checkpoint`/`--resume`；抽取 `EpisodeRunner`、收敛 `execute_plan()`、隔离 `legacy/` 包；提供 Python/TypeScript SDK 与 CI 双语同步检查（`tools/check-doc-sync.py`）。 |

**尚未完成的实证工作（明确不宣称已完成）：** 真实多模型同模型校准（有预算 pilot 与 12 种子冻结候选）、外部记忆框架（Mem0、Zep、Letta、LangMem、Anda Brain）在 Track A `mib-memory-backend/0.2` 上的实跑对比、独立私有措辞库实测与 P6 生产级长期学习接线仍须在配置真实模型端点与授权预算后执行。

## 复现命令

```bash
PYTHONPATH=src python -m pytest tests -q
python tools/validate-review-20260923.py --output-dir /tmp/mib-review-0.5
python -m mib_runner run examples/same-model/same-model-generated.pilot.json --estimate-only
python -m mib_runner.same_model_cli examples/same-model/same-model-generated.stub.json \
  --output-json /tmp/mib-smoke-0.5.json --report-schema schemas/mib-same-model-report.schema.json
```

历史本地验证（0.14.1）：在 Python 3.14.7/macOS 上 **522 passed, 8 skipped**；跳过的测试需要 Linux 沙箱或评测方私有题库包。验证脚本在 Core、Expanded 和（仅针对 recover-only）Mechanism Challenges 上运行 grammar-only 和 recover-only fixture，若任一 fixture 在任何维度获得超过 10 分或通过依赖门槛则判定失败。当前精简记录为 `examples/validation/measurement-0.5.0.json`：完整 fixture 在 Core、Expanded 和 Session 上得分 100 且 CFE 为 1，在 Mechanism Challenges 上得分 100；仅前缀 fixture 得分 63.72 且不具备依赖资格；仅语法与仅恢复 fixture 得分 0 且不具备资格。42 单元 stub 运行包含 `fairness_valid: true` 和 `release_eligible: false`，属于无界参考机制。这些均不是真实模型证据。

试点预估执行 **482 次条件运行**和**至少 2,257 次业务模型调用**，其中包括两组额外参考条件。工具续调、重试及预检还会产生调用。

## 待完成及后续实证工作

- **真实固定模型先导实验（遗留项）：** 尚未运行。它应当在上述有预算机制下运行；无界外部配置仍属于历史信息使用参考，而非架构比较。
- **Track B 记忆压力：** Runner 无法限制集成 Agent 的上下文。Core 规范档位属于裸上下文机制，能力卡片现已结合可见历史大小予以明确说明；`Horizon-Dev` 与强制会话隔离是 Runner 能够施加的两种压力，二者均不能识别具体机制。尚无集成 Agent 在这两种机制下运行过。
- **私有措辞库部署：** 生成式私有题库清单已支持评测方提供的措辞库。承诺、准则和任务简要的措辞仍需覆盖，仍需要独立编写的措辞库、真实模型的公开/私有对照以及双盲语义 Oracle 审查。
- **微弱依赖性：** 依然无法在 5 个种子下确立（70% 跟随率仅通过约三分之一的题库包）；合并后的规程维度在每个实例具备 3 个孪生机会，但正式样本量必须来自预先登记的 pilot。
- **机会水平校正报告：** 程序经过重新设计，使零记忆底分直接为 0 而非报告并减去。在某些探针中，候选池猜测仍具有微小的正期望得分；Track A 报告了 B0，Track B 尚无实测底分。
- **合并相关消融**（每实例运行一次“扣留全部支持”）与遗留/实验代码的**物理拆包**尚未实施；目前仅强制执行了导入边界，且 `diagnostics: "off"` 在不需要的地方移除了各项对照。
- **表层措辞库可读性**仅做了结构校验；真实模型阅读独立编写的措辞库是否与公开语法一样顺畅，仍是一个实证问题。
- **中文镜像文档**（`docs/cn/`、`README_cn.md`）独立维护，可能滞后于英文原文。

审查、实现与回归验证署名：**Claude Opus 5.5**（Anthropic），2026-09-23；第三轮审查及其实现署名：**Claude Fable 5.1**（Anthropic），2026-09-24。未使用子智能体（subagents）。

## 实现 0.16.0（度量修订版 0.6.0 协议统一与认知机制重构）

实现版本 **0.16.0** 将度量修订版升级至 **0.6.0**、题库报告升级至 **0.7.0**、记忆后端报告升级至 **0.3.0**（同时对历史 `0.1.0`–`0.6.0` 题库报告及 `0.1.0`–`0.2.1` 后端报告保持 100% 向后可验）：

| 领域 | 0.16.0 落地改动 |
| --- | --- |
| v0.2 双端协议与 Schema | `mib-agent/0.2` 与 `mib-memory-backend/0.2` 统一机器可读传输 Schema（`schemas/wire/*.schema.json`）；统一 `capabilities.persisted_state` 与 `export_state`/`restore`；新增 `StdioMemoryBackend` JSONL 传输与 `artifact_introspection`（解锁 Track A `AO` 形成效率诊断）；对齐 Python 与零依赖 TS SDK（按 `run_id` 加锁、防 TTL 误驱逐、幂等缓存、`o200k_base@mib-ref-v1` 分词裁剪）。 |
| 内核哈希与多臂 Track A | `measurement_kernel_digest()` 与外围工具链解耦；多跳检索实施单次决策 `1.0x` 累计唯一预算硬封顶；`same_model_calibration` 支持 `persisted_state`；`backend_benchmark` `0.3.0` 支持 `baseline_arms: ["B0", "B1", "B2", "B3"]` 拉丁方旋转、`memory_pressure` 预检、`retry_rate_balanced` 与 `paired_comparisons`。 |
| 下一代 `v2` 认知机制 | 修复 `discourse.py` 跨交织干扰悬空指代；对齐 `MIB-Core-0.2-Frozen-Candidate` 至 `[0, 100, 1000]`（`canonical_rung: 2`）；高熵抗去重干扰；零答案泄露的症状反馈因果状态机 `mib.causal_pipeline.v2`（`mib.causal_workflow.v2`、`mib.causal_transfer.v2`）；虚拟时钟截止期与多事件合取前瞻记忆（`mib.prospective_temporal.v2`）；跨会话持久化字节/Token 存储预算硬约束（`mib.budgeted_retention.v2`、`MIB-Core-0.3-NextGen-Dev`、`MIB-Core-0.3-Session-Budgeted-Dev`）。 |
| 分层认识论校准与留存率 | 支持 `rubric_mode: "layered"`（`eval-structured-value`），独立输出 `value_accuracy`、`epistemic_status_accuracy`、`epistemic_calibration_brier`、10 分箱 `expected_calibration_error`（ECE）、前瞻发射 Precision/Recall/F1 明细及对数尺度不变留存率 `log_retention_auc` 与 `relative_retention_ratio`。 |

## 实现 0.16.1（针对 commit 859dae7 的审查修复）

实现版本 **0.16.1**，度量修订版 **0.6.1**，题库报告 **0.7.1**，后端报告 **0.3.1**。除两项标明*通过代码走查发现*（*by reading*）的问题外，下列每一项缺陷在修复前均已在 0.16.0 上复现；回归测试位于 `tests/test_review_0161_regressions.py`。

| 0.16.0 审查发现 | 修复变更 | 验证证据 |
|---|---|---|
| `mib.prospective_temporal.v2` 采用子串匹配对截止期探针计分。 | 所有带权重的生成式发射探针统一采用完整生命周期评估器；通过 `scored_elsewhere` 保持两项承诺彼此独立。 | 罗列所有人名与主题的策略以及忽略触发时机的策略此前均得 0.5 分，现均得 0 分；仅在合取承诺上出错的 Agent 保留其截止期承诺得分。 |
| Track A、固定模型与迁移诊断路径转发了隔离模式却漏传了存储上限，且报告仍能通过核验。 | `session_run_options` 成为跨会话契约的唯一真值源；运行记录每次边界状态的大小与去向，核验器将其与 Profile 上限交叉核对。 | 在 4,096 字节上限下，某后端此前跨边界携带了 10,854 字节；现该超限状态被直接丢弃，任何篡改上限、大小或恢复去向的报告均被拒绝。 |
| 中性干扰在事件数超过 100 时携带了可见的 `[ops-sync #0001-…]` 标记，甚至波及 v1 程序且未变更版本号。 | 移除可见标记与按数量自动触发逻辑；`high_entropy_interference` 改为显式声明参数（Frozen Candidate 为全部 7 个程序显式声明）。 | 此前 1,000 行中可仅凭标记将 607 行干扰与证据剥离；现 300 事件阶梯上的 v1 观测流与 859dae7 之前逐字一致。 |
| 多臂顺序按全局单元索引轮转。 | 升级为 `stratified_latin_rotation_v2`。 | 此前 3 臂 × 3 档位下每个记忆臂总是固定首发同一档位；现 2、3、5 臂在任一档位内的次序频数差至多为 1。 |
| 题库级 ECE 对各实例 ECE 直接取均值。 | 改为池化分箱计算并输出分箱以供独立复算。 | 某校准良好的模拟 Agent 按实例均值读数为 0.268，池化后真实 ECE 为 0.002。 |
| 度量内核摘要遗漏了 `util.py`、`benchmark.py` 与 `learning/workflow.py`。 | 补齐纳入，并显式列出排除模块及理由。 | 回归测试直接从源码解析并校验导入闭包。 |
| Stdio 超时仅覆盖响应的首字节到达时间。 | `jsonl_pipe.py` 统一服务 Agent、记忆后端与本地模型客户端，以单一截止期覆盖请求写入与完整行读取。 | 不完整行此前可将 0.5 s 超时拖延至约 6 s（适配器）与 5 s（模型客户端），不读取 2 MB 请求的对端也会阻塞 6 s；现严格按截止期终止。 |
| 本地模型客户端（`subprocess_jsonl`）超时后仍继续复用进程，导致迟到回答被当作下一次请求的回答（早于 0.16.0 的遗留缺陷）。 | 超时立即终止子进程，后续请求显式报错。 | 复现中第 2 次请求曾读到第 1 次请求产出的文本；现彻底阻断。 |
| SDK 宿主在 `export_artifacts` 上忽略了 `scope` 参数。 | 目前仅定义 `"all"`；传输层 Schema 与双端 SDK 宿主拒绝任何其他取值。 | 未知的 `scope` 此前会导出全部产物；现返回校验错误。 |
| 传输层 Schema 仅约束外层信封；仅支持 v0.1 的 Agent 仍响应 v0.2 路由，且不匹配或未知协议版本被放行。 | 按操作严格绑定请求体与响应体；Python 与 TypeScript 宿主对不匹配协议返回 404 或 400。 | 空的 `observe` 与 `restore` 请求体此前可蒙混过关；现实测 Agent 与后端通信全量校验。 |
| `memory_backend` 配置白名单放行了构造函数拒绝的字段名。 | 允许字段严格对齐构造函数签名。 | `max_transport_retries` 此前触发 `TypeError`，而合法的 `transport_retries` 却被拒绝；现已对齐。 |
| 参考分词估计器与 `tiktoken` 在部分文本上存在微小偏差，且 Python 与 TypeScript 在罕见空白字符上切分不一致。 | 检索预算满足任一计量器即视为合规；TypeScript 对齐 Python 空白字符集。 | 256 条抽样文本中此前有 4 条低估；20,000 条模糊测试字符串上 Python/TypeScript 分词差异从 4,657 例降至 0 例。 |
| *代码走查发现：* 失败的配对置信区间被静默丢弃，且迁移诊断隐藏了其模型调用消耗。 | 显式报告 `paired_ci_unavailable` 以及迁移诊断的运行次数、模型用量与核验范围边界。 | 新增配对区间回归测试；迁移诊断仍声明为不可从报告离线重放。 |

本地验证：在 Python 3.13（安装 `tiktoken`）与 Python 3.10（未安装 `tiktoken`）上均为 **675 passed, 8 skipped**，外加中英文镜像同步检查（同步更新中文镜像后通过）。5 项跳过需要评测方私有题库包，3 项跳过需要 Linux 命名空间。`examples/validation/measurement-0.6.1.json` 保存精简验证记录（`measurement-0.6.0.json` 归为历史记录）。42 模板 stub 运行保持 `fairness_valid: true` 与 `release_eligible: false`。上述均不属于真实模型实证。

尚未完成：迁移诊断暂不支持仅凭后端报告离线重放。

审查与修复署名：**Claude Opus 5.6**（Anthropic），2026-12-26。未使用子智能体，亦未执行外部模型调用。
