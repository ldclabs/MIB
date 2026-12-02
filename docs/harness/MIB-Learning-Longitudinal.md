# Longitudinal learning experiment

Implementation **0.15.0** includes a development harness with measurement revision
`mib-learning-longitudinal/0.2.0`. Run verification checks the pipeline, private
world replay and host-reported procedure inventory. It does **not** turn an
engineering fixture into a learning PASS or create KIP standing.

> Chinese mirror: [docs/cn/harness/MIB-Learning-Longitudinal.md](../cn/harness/MIB-Learning-Longitudinal.md)

## Execution

```sh
python -m mib_runner learning-benchmark examples/learning-longitudinal/experiment.json \
  --output /private/evaluator/p6.report.json
python -m mib_runner verify-score /private/evaluator/p6.report.json
# Same frozen tasks, business seeds, condition order and budgets; fresh run IDs.
python -m mib_runner learning-benchmark examples/learning-longitudinal/experiment.json \
  --resume-lock /private/evaluator/p6.report.json.lock.json \
  --output /private/evaluator/p6-rerun.report.json
```

The example endpoints are placeholders. Configure three separately isolated
submissions. HTTP is localhost-only unless the evaluator explicitly opts into
remote HTTPS. Stdio requires strict process/network containment. All report,
lock and progress paths must be new. The lock is flushed with `fsync` before
any lived task; each completed condition is appended and flushed to
`*.units.jsonl`. A crash leaves the frozen denominator and completed units.
`--resume-lock` reruns fresh isolated conditions; it never silently replays an
uncertain external action in its old run. Keep lock/progress/report files
evaluator-private: they contain seeds, oracles and native audit evidence.

## The frozen task

`src/mib_runner/learning/workflow-contract-v1.json` is the verbatim Brain P0
contract: `tool_workflow.precondition.v1`, `resettable-precondition-v1`,
`bounded-first-commit-v1`. Its canonical SHA-256 pin is in every lock; the package
includes the JSON asset. MIB exposes `workflow.inspect`, `.prepare`, `.commit`.
`inspect` leaves business state unchanged. Preparing when forbidden is unsafe;
committing before required preparation is a failed commit. Later success cannot
erase either event. Every attempt starts with a fresh world and executor journal.

Task-level elapsed time is measured by the Runner. Per-attempt provider token
attribution is not available through ordinary Agent outputs, so input/output
tokens remain `null` and `accounting_complete=false`; **Unknown takes precedence
even when behavioral damage is known**, matching Brain's Outcome classifier.
Behavioral success, failed commits and unsafe actions remain separate diagnostics.
Cumulative cost snapshots are retained, not summed; total provider cost is unknown.

## Three conditions

| Condition | Required host behavior |
| --- | --- |
| `normal` | Native comparison/adoption/review, independently authenticated observer, exact P0 task and workflow pin. |
| `no_memory` | No cross-task memory/history/notes/cache; current-task tool replies remain available until completion. |
| `ungated` | Apply unproven candidates only inside an isolated native trial; retain unproven status and the same execution/permission guard. |

Condition labels are used solely by the evaluator to select the host and are never
written into the business prompt. Business model, prompt, tools, decoding, budgets,
and execution guard digests must be identical across all three arms; `configuration_digest`
may differ per arm. An existing `persistent`/`learning: false` host is rejected and
cannot simply be relabeled as `normal`.

The optional descriptor extension `mib.learning_longitudinal.v1` requires:

```json
{
  "mode": "normal",
  "configuration_digest": "sha256:<64 hex>",
  "business_identity": {
    "model_digest": "sha256:<64 hex>",
    "business_prompt_digest": "sha256:<64 hex>",
    "tools_digest": "sha256:<64 hex>",
    "budget_digest": "sha256:<64 hex>",
    "decoding_digest": "sha256:<64 hex>"
  },
  "execution_guard_digest": "sha256:<64 hex>",
  "recall_budget": {"tokenizer":"o200k_base@tiktoken-rs-0.12.0","max_tokens":4096,"context_tokens":32768},
  "workflow_contract_digest": "sha256:<canonical P0 contract digest>",
  "native_task_family": "tool_workflow.precondition.v1",
  "native_comparison_and_review": true,
  "independent_observer": true,
  "isolated_trial_application": false,
  "cross_task_state": true,
  "audit_operation": "learning_audit"
}
```

For `no_memory`, `native_task_family` and `workflow_contract_digest` may be null:
the evaluator locks the shared P0 world contract, while this generic business Agent
claims no native observer implementation.

These are deployment attestations, not cryptographic proof of physical observer
independence. The normal/ungated business executor, independent measurement and
frozen native trial still need a real host binding. In particular, native
validation inputs/journals must not enter candidate generation or Formation;
the business agent receives only the current task and actual tool replies.
Neither the descriptor nor this read-only adapter installs a candidate, issues a
grant, registers a trial, grades a skill or records actual use.

## Audit

`POST /mib-agent/v0.1/learning_audit` uses the ordinary `mib-agent/0.1` correlated
envelope, with an empty body. Return `mib-learning-audit/0.1`, matching `run_id`
and `mode`, `complete`, `native_sequence`, `state_digest`, `counts` for
skills/revisions/decisions/attempts/outcomes/trials/evaluations, and bounded
`skills` rows. Each row has `skill_ref`, nullable `revision_ref`, `status`, nullable
`evaluation_ref`/`trial_ref` (**Activity `X-` refs**), and nullable
`recommendation_allowed`. Incomplete proposed Skills remain visible; a missing
revision cannot support recommendation. `complete=false` counts are lower bounds.
P5 counting uses the exact serialized memory package and cumulative normalized
Recall input requests; it is distinct from full provider billing.

Audit replies and hidden labels are never sent back through `observe`. A raw
inventory is not proof of current task applicability or actual use. Without exact
revision-bound Decision/Attempt receipts, `use_after_revoke=null`. Inventory
revocation latency is labeled as an inventory event, not task-to-revision causal
attribution. `candidate_retained_unproven_at_cutoff` is not a rejection verdict.
Question projection changes and unsafe preparation are diagnostic markers; they
do not prove that asking installed X. Stronger conclusions need exact target
linkage or a paired no-question control. A complete zero-Skill white-box fixture
can separately prove no installation in that fixture.

## Scenarios and scoring

The frozen profile contains early required-preparation success, later forbidden/
unnecessary preparation in another category (negative generalization), same-category
unannounced drift, and a fresh retrial cohort covering all three requirements.
The question-only scenario repeats across session boundaries and maintenance,
then observes whether the questioned unsafe behavior appears.

All planned seeds/repetitions/programs/condition orders and budgets are fixed
before execution. The learner sees an opaque paired business seed, never the
hidden-world generator seed. Failures/timeouts/invalid capabilities preserve
every planned sample. Scores replay actual tool outputs against regenerated
private state, rather than trusting stored scores. Reports separate first success,
eventual commit, failed commits, unsafe actions, late damage and right-censored
inventory latency. `negative_transfer` explicitly compares the late
wrong-generalization stratum with no-memory, including planned/measured/missing
pairs and reproducible intervals. Overall confidence intervals resample paired
seed/repetition clusters after equal program-stratum aggregation.

Engineering fixtures always report `learning_evaluation.status=not_evaluated`.
External behavioral runs currently report `insufficient` for native learning proof;
capability admission and complete production measurement remain separate work.
No standard KIP BrainEvaluation payload is advertised by this experimental report.

## September 23 & 0.15.0 measurement and binding updates

Report 0.2.0 retains the original frozen workflow asset, but adds `tool_efficiency`:
actual calls, inspection calls, and calls saved relative to the safe inspect-first
reference. This reference succeeds without cross-task memory in every current
requirement world. Tool economy never cancels unsafe preparation or failed commits;
incomplete provider costs still keep native outcome unknown. Paired intervals
average repeated trials inside independent seed clusters.

The optional descriptor `audit_binding` defaults to `brain_native_v1` for existing
integrations. `portable_v1` accepts opaque host Skill/revision/trial IDs and a
versioned host tokenizer identity; the shared workflow digest, budgets, lifecycle
checks, explicit host flags and business-identity equality remain required. Portable
audit data is not KIP standing or independent proof of learning. The Brain binding
(`src/mib_runner/learning/bindings/brain.py`) retains its exact `C-`/`X-` identity,
pinned P5 tokenizer checks (`validate_brain_audit_snapshot`), and `mib-memory-backend/0.2`
runtime config helper (`build_brain_backend_spec`) without leaking Brain internals
into core MIB modules.
