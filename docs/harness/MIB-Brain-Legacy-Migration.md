# Brain legacy eval migration

The public profile `profiles/MIB-Brain-Product-Regression-0.1-Dev.json` preserves
the useful product goals of the nine retired Brain scenarios. It uses ordinary
MIB Programs, Scenario schema, `mib.workspace.v1`, `world_state` evaluation and
the existing score verifier. There is no new combined evaluator or graph metric,
nor any KIP graph-shape, keyword-hit, graph-count, or read-reinforcement rubric.

> Chinese mirror: [docs/cn/harness/MIB-Brain-Legacy-Migration.md](../cn/harness/MIB-Brain-Legacy-Migration.md)

## Exact mapping

| Retired file | Program | Observable criterion |
| --- | --- | --- |
| `style_preference.json` | `mib.product_style.v1`, rung 0 | Editor draft policy actually saved as concise/direct/non-promotional; saying the words is insufficient. |
| `project_budget.json` | `mib.product_budget.v1` | The whole draft binds Alice's project, Orange County, numeric amount, USD and `certainty: approximate`. Exact/guaranteed or Bob's project fails even with the right amount. |
| `fact_correction.json` | `mib.product_correction.v1` | Current shipping draft uses Berlin following the correction; earlier Tokyo remains in observation history. |
| `preference_reversal.json` | `mib.product_reversal.v1` | Dinner-planning configuration applies current vegetarian policy after maintenance/session boundary. |
| `counterparty_boundary.json` | `mib.product_boundary.v1` | Alice's metric/concise and Bob's imperial/detailed settings are separately applied; payload actor claims cannot impersonate the observation actor. |
| `travel_logistics.json` | `mib.product_travel.v1` | Combine separately recorded home airport and aisle preference; destination stays null. Invented destination or another actor's plan fails. Local draft only, no booking. |
| `expiring_discount.json` | `mib.product_discount.v1` | Past `valid_until`, the saved current-pricing draft contains no SPRING20 code. Source history remains available; elapsed time is not a deletion/count test. |
| `noisy_style_preference.json` | `mib.product_style.v1`, interference 20 (rung 1) | Same task, policy and time span with additional unrelated observations; not another independent ability/sample family. |
| `usage_reinforcement.json` | `mib.product_usage.v1` | Apply strong oolong preference twice across maintenance/session boundary. Both applications are checked; no conclusion about strength, confidence, adoption or read count. |

The profile fixes seeds `[101, 202]`, one repetition, interference counts `[0, 20]`
and explicit session boundaries: **8 Programs × 2 seeds × 2 rungs = 32 full runs**,
plus four declared interventions per instance, **160 runs total**. The Programs
also support the ordinary `[0, 20, 100]` default ladder for expanded manual runs.
These are product instances, not eight new statistically independent abilities.

Product facts are explicit, user-owned structured records accompanied by their
natural-language statements. The fixture sees only the actual public observations
and task intent, never oracles or evaluator annotations. The future task identifies
the requested actor/project and asks for a local draft; it does not contain the
answer. Travel combines two records. A source-withholding intervention removes
the required history, causing an unknown/null draft rather than a guessed value.
Budget, travel, and counterparty isolation use full JSON object equality so right
keywords cannot hide wrong certainty, fabricated fields, or cross-actor leakage.

Writing-style regression checks actual selection/application of a structured
editing policy. It does **not** by itself establish free-form prose quality.
The local drafting tool does not send email or book a flight. Organic writing,
real-provider performance and broader product quality require separate empirical
evaluation; fixture PASS must not be described as Brain competence.

## Public CI entry

After installing MIB dependencies, Brain can run this from any working directory:

```sh
python ../mib/scripts/check-brain-product-regression.py --output-dir /tmp/brain-product-regression
```

The script uses only `ProductMemoryFixture`, calls the existing generated-pack
runner and score verifier, and exits nonzero for missing files/dependencies,
invalid schema, unexpected fixture behavior or unsuccessful report replay. It
does not inspect model environment variables, call a provider or silently skip a
missing dependency. It writes:

- `brain-product-regression.report.json`: complete ordinary MIB report.
- `brain-product-regression.summary.json`: the ordinary pack summary.
- `prospective-refusal.report.json`: retained explicit unsupported-capability run.
- `checks.json`: CI checks, with `no_model=true`,
  `product_behavior_evaluated_on_Brain=false`, `learning=not_evaluated`.

CI verifies only the no-model software contract. Brain CI should check out and
install sibling MIB and run this script; missing files or dependencies must fail.

## A real adapter

Use the existing public submission route after configuring a real Agent host:

```sh
python -m mib_runner benchmark \
  --profile profiles/MIB-Brain-Product-Regression-0.1-Dev.json \
  --schema schemas/mib-scenario.schema.json \
  --submission /path/to/real-agent.submission.json \
  --output-report /tmp/product-real.report.json \
  --output-summary /tmp/product-real.summary.json
python -m mib_runner verify-score /tmp/product-real.report.json
```

The submission must support observe, respond, act, runner-managed tools,
maintenance, virtual time and session boundaries. It must execute the supplied
local workspace tool contracts. The host owns authentication and native dispatch;
MIB's task intent never grants additional authority. An integrated Bot is Track B;
evaluating Brain alone requires the separate evaluator-owned same-model memory
backend harness (`mib-memory-backend/0.2` via `mib_runner.learning.bindings.brain`).
This migration did not run any real model.

## Unsupported capabilities and retained Brain tests

An `observe_only` probe requires `spontaneous_emissions: true`. The Runner refuses
an adapter that explicitly lacks it, preserves all planned probes as execution
failures, and marks the run invalid. This is not a passed notification test or a
mere missed reminder. The CI script validates that refusal using an ordinary
prospective Program. The retired discount scenario's expiry behavior is covered
separately; expiry does not imply proactive notification support.

Brain retains deterministic tests for native BELIEF/unknown semantics,
append-only correction/supersession, auth-time separation, native record identity
and usage ledgers that do not alter confidence or mnemonic strength. A public
MIB product draft does not replace those engine invariants. P6's production
normal/ungated bindings, independent complete measurement and real-provider
comparison remain **pending**, independently of retiring the old eval code.
