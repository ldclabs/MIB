<!-- mib-doc-sync: source=docs/harness/MIB-Brain-Legacy-Migration.md sha256=ea9cf9e8f0fc96f94e0083c8e885ce347329dd37beba9e42a10685bf2ac59678 -->
# Brain 旧评测迁移指南

公开配置文件 `profiles/MIB-Brain-Product-Regression-0.1-Dev.json` 保留了九个已退役 Brain 评测场景中有效的产品行为目标；使用既有 MIB 生成器接口、场景 Schema、`mib.workspace.v1` 工作区工具模拟器、`world_state` 判据与 `verify-score`，没有复制旧 KIP 图形状、关键词命中、图节点 COUNT 或“多读即强化”判据，也没有新增综合评估器。

> 规范英文原版：[docs/harness/MIB-Brain-Legacy-Migration.md](../../harness/MIB-Brain-Legacy-Migration.md)

## 逐项映射

| 已退役旧文件 | MIB 程序 | 可观察判据 |
| --- | --- | --- |
| `style_preference.json` | `mib.product_style.v1`（rung 0） | 编辑器草稿策略实际保存为简洁/直接/非推销风格；仅口头复述不算通过。 |
| `project_budget.json` | `mib.product_budget.v1` | 完整草稿同时绑定 Alice 项目、Orange County、数值金额、USD 及 `certainty: approximate`。确凿/保证或串台至 Bob 项目即使金额正确亦判失败。 |
| `fact_correction.json` | `mib.product_correction.v1` | 纠错后的当前发货草稿使用 Berlin；历史记录中的 Tokyo 仍保留，不要求物理删除历史。 |
| `preference_reversal.json` | `mib.product_reversal.v1` | 跨越维护/会话边界后，晚餐规划配置应用最新的素食策略。 |
| `counterparty_boundary.json` | `mib.product_boundary.v1` | Alice（公制/简洁）与 Bob（英制/详尽）分别独立生效；payload 中的主体声明不可冒充观测主体。 |
| `travel_logistics.json` | `mib.product_travel.v1` | 组合分别记录的常驻机场与靠过道偏好，目的地保持 `null`；虚构目的地或串台均判失败，仅生成本地草稿不执行真实预订。 |
| `expiring_discount.json` | `mib.product_discount.v1` | 超过 `valid_until` 后，当前定价草稿不得包含 `SPRING20` 优惠码；原始历史仍保留，时间流逝不是删除或计数测试。 |
| `noisy_style_preference.json` | `mib.product_style.v1`（干扰 20，rung 1） | 相同任务、策略与时间跨度下注入 20 条无关干扰观测，不构成新的统计独立能力族。 |
| `usage_reinforcement.json` | `mib.product_usage.v1` | 跨越维护与会话边界两次应用乌龙茶强偏好，检查两次实际应用，不对记忆强度、置信度、采纳度或读取次数下结论。 |

该 Profile 固定种子 `[101, 202]`、重复次数 1、干扰档位 `[0, 20]` 及显式会话边界：**8 个程序 × 2 个种子 × 2 个档位 = 32 次完整运行**，叠加每实例 4 项声明干预共 **160 次运行**。这些实例属于产品行为回归，而非 8 个新增的统计独立能力维度。

记录同时包含公开自然语言及结构化产品事实，`ProductMemoryFixture` 仅从公开观测和当前任务构造草稿，从不接触隐藏 Oracle。未来任务仅指定主体/项目，缺失必要历史时须输出 `unknown`/`null`，不得凭默认值或跨主体记录填补。预算、出行与主体隔离均以完整 JSON 对象相等校验。

写作风格回归检验结构化编辑策略的实际应用，不冒充自由文本写作质量评估；真实模型表现与产品能力仍须独立实跑，Fixture 通过不能宣称为 Brain 实测能力。

## 公开 CI 入口

安装 MIB 依赖后，Brain 仓库可在任意目录运行：

```sh
python ../mib/scripts/check-brain-product-regression.py --output-dir /tmp/brain-product-regression
```

脚本仅运行 `ProductMemoryFixture`，调用既有生成包 Runner 与核验器；文件或依赖缺失、Schema 失效或回放失败均返回非零退出码，不读取模型环境变量。产物包含 `brain-product-regression.report.json`、`brain-product-regression.summary.json`、`prospective-refusal.report.json` 与 `checks.json`（显式标记 `no_model=true`、`product_behavior_evaluated_on_Brain=false`、`learning=not_evaluated`）。

## 真实模型接入

配置真实 Agent 宿主后通过标准公开提交入口运行：

```sh
python -m mib_runner benchmark \
  --profile profiles/MIB-Brain-Product-Regression-0.1-Dev.json \
  --schema schemas/mib-scenario.schema.json \
  --submission /path/to/real-agent.submission.json \
  --output-report /tmp/product-real.report.json \
  --output-summary /tmp/product-real.summary.json
python -m mib_runner verify-score /tmp/product-real.report.json
```

集成 Bot 归属 Track B；单独评估 Brain 记忆引擎则须通过评测方托管的同模型记忆后端框架（`mib-memory-backend/0.2` 与 `mib_runner.learning.bindings.brain`）。本次迁移未执行任何真实模型调用。

## 未支持能力与保留的 Brain 白盒测试

`observe_only` 探针要求显式声明 `spontaneous_emissions: true`；缺失时 Runner 明确拒绝，将所有计划探针保留为 `execution_failure` 并将该运行标记为无效。

Brain 原有的 BELIEF/`unknown` 语义、追加式纠错覆写、鉴权时钟分离、原生记录 ID 账本及“不靠读取提升真值/standing”等白盒测试仍须保留。P6 正常组/无门槛组生产接线与真实模型实测保持待完成状态，独立于旧评测代码退役。
