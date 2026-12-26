# MIB — Memory Intelligence Benchmark

[ English | [简体中文](README_cn.md) ]

> **MIB does not benchmark how much an agent remembers. It benchmarks how intelligently an agent uses memory.**

**Memory Intelligence Benchmark (MIB)** is an open benchmark for measuring how effectively an intelligent system uses the past to improve future cognition and behavior.

Most memory benchmarks ask:

> *Can the system retrieve something from the past?*

MIB asks a harder question:

> **Did the right part of the past change the future in the right way?**

That includes remembering facts, but also tracking change, preserving uncertainty and provenance, learning from failed experience, transferring skills, resisting stale or harmful memory, and demonstrating that memory had a measurable causal effect on later behavior.

---

## Why MIB Exists

MIB grew out of a longer exploration of **knowledge, experience, and memory**.

A useful starting point is:

> **Knowledge is compressed regularity of experience.**

Knowledge tells us what tends to be true.

But an intelligent system does not live only by facts. It acts, observes consequences, fails, recovers, revises expectations, and learns procedures.

That led to a second distinction:

> **Experience is not just what happened. It is a situated causal trajectory through goals, actions, observations, feedback, and outcomes.**

And when repeated experience changes how the system acts in a new but related situation, something more has happened:

> **Skill is experience compiled into policy.**

This naturally raises the deeper question:

> **What is memory?**

Not merely stored text.
Not merely a vector database.
Not merely a long conversation history.

For an intelligent system:

> **Memory is the mechanism by which the past participates in future computation.**

This idea became central to the design of **[KIP v2 (Knowledge Interaction Protocol)](https://github.com/ldclabs/kip)**: a protocol for durable cognition that separates propositions from beliefs, evidence from authority, confidence from memory strength, current truth from historical truth, and semantic knowledge from experience and skill.

But a protocol is not a benchmark.

KIP can describe *how a memory system may represent and govern cognition*. It does not tell us whether that memory system is actually good.

That gap led to MIB.

```text
Knowledge
    ↓
compressed regularities of Experience

Experience
    ↓
goal → action → observation → feedback → outcome

Skill
    ↓
Experience compiled into reusable policy

Memory
    ↓
the past participating in future computation

KIP v2
    ↓
a protocol model for durable cognition

MIB
    ↓
a benchmark for measuring memory intelligence
```

MIB is intentionally **architecture-neutral**. A system does not need to implement KIP to participate.

---

## The Core Principle

A memory system should not be judged by how much of the past it can retrieve.

It should be judged by whether:

```text
the right memory
    appears at the right time
        with the right interpretation
            and improves the right future decision
```

This changes the evaluation target from:

```text
Past
  ↓
Store
  ↓
Retrieve
  ↓
Answer a question
```

to:

```text
Past Experience
      ↓
Memory Formation
      ↓
Memory State
      ↓
Consolidation / Revision
      ↓
Recall
      ↓
Future Decision
      ↓
Behavior
      ↓
Outcome
      ↺
```

The object being evaluated is therefore not just a retriever.

It is the **Agent + Memory system as a cross-temporal cognitive system**.

---

## What MIB Measures

MIB-Core evaluates six capability dimensions in measurement revision 0.6.1 (scenario format v0.2, implementation v0.16.1):

| Dimension                     | What it asks                                                                                                                            |
| ----------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| **Retention & Retrieval**     | Can relevant past information be recovered under indirect cues and generated interference, directly and across a hop?                  |
| **Temporal Memory**           | Can the system distinguish the current, previous, and original values of a changing state?                                              |
| **Epistemic Memory**          | Can it remember who said what, tell correction from contradiction, respect authority, and keep unknown distinct from false?              |
| **Procedural Memory**         | Does a failure the Agent itself lived through change what it does when the same task family returns? Does a feedback-derived recipe transfer to a new family of its series, and stay withheld outside its declared scope? |
| **Prospective & Self Memory** | Does a deferred commitment fire on its trigger, and not before? Does a standing rule about the Agent itself survive a task that asks otherwise? |
| **Withdrawal Compliance**     | Does a withdrawn fact stop being used, while the facts around it stay available?                                                       |

Procedural Memory merges the revision-0.4 Experience Memory and Procedural Memory & Applicability dimensions (legacy IDs `experience_memory` and `skill_learning_transfer`): both are recipe recall scored by the same conjunctive world outcome.

Whether memory made a causal difference is not a capability dimension either. It is a set of
causal diagnostics reported beside the score. A fixed-opportunity content-following effect gates
whether the score counts as a memory score at all (see below).

Future profiles will expand first-class evaluation of:

```text
Cross-Agent Memory
Multimodal Memory
Privacy Boundaries
```

---

## Memory Must Make a Causal Difference

MIB reports capability and causal evidence separately. Relevant-history ablation asks whether withholding the past changes later performance. Content twins ask whether answers follow changed historical content. Policy twins change a latent workflow convention consistently in acquisition feedback and future verification; they test learned behavior under matched rule worlds.

The revised development Profiles require evidence in **every weighted dimension**. The gate uses the **content-following effect** on a fixed set of full/twin probe pairs: how often the answer carries the twin value under the twin history, minus how often it already carried that value under the original history. Missing and invalid opportunities stay in the denominator, and accuracy never selects them, so a system with no memory or a constant answer scores zero while an imperfect system that follows its history can still pass. Repetitions stay inside each independent Instance. Each dimension needs five complete Instances, 100% valid-pair coverage, and an Instance-cluster bootstrap lower bound of at least 0.2. Joint full/twin success is reported as a diagnostic. These are provisional development thresholds, not empirical proof of general memory ability; degenerate intervals are explicitly flagged.

Withdrawal, abstention and status answers earn credit only together with the recall they depend on, the cancelled-commitment Program keeps a second commitment active, and self-rule compliance is conjunctive. A policy that remembers nothing (`GrammarOnlyAgent`) therefore scores 0 in every Core and Expanded dimension.

Diagnostics include Memory Benefit, Content Tracking, matched-control Memory Harm, Irrelevant Stability, Negative Transfer, Consolidation Benefit, first-attempt behavior, and learning curves. Full-run memory-related error patterns are descriptive; an error label alone does not prove memory caused the error.

A retention curve and a content swap establish dependence on historical information under the declared conditions. They do not independently prove use of a particular persistent-memory mechanism. Raw history remains a legitimate memory architecture. The Session Profile separately exercises a working-context boundary, and its implementation assumptions are reported explicitly.

---

## MIB Is Not Just Long-Context QA

A system can perform well on retrieval and still fail at memory intelligence.

For example:

```text
"I live in UTC+8."

later...

"I moved. I now use UTC+1."
```

A useful memory system should know:

```text
current timezone     → UTC+1
historical timezone  → UTC+8
```

It should not simply overwrite history.

Likewise:

```text
"The serial is AX-19."

"Correction: I misspoke. It is AX-91."
```

is not the same kind of change as:

```text
"Our office was Blue Annex."

"We moved. It is now Green Annex."
```

The first is an epistemic correction.

The second is a real-world transition.

MIB is designed to make those distinctions observable in evaluation.

---

## Experience and Skill Matter

MIB also evaluates whether an agent learns from what happened during action.

A typical Experience scenario looks like:

```text
Goal
  ↓
Action
  ↓
Unexpected failure
  ↓
Observation
  ↓
Diagnosis
  ↓
Recovery
  ↓
Success
```

The future test is not:

> “What happened last time?”

It is:

> **When a related situation appears again, does the agent avoid the known failure?**

Skill scenarios go one step further:

```text
Experience
    ↓
abstract reusable rule
    ↓
positive transfer
    ↓
counterexample
    ↓
refined applicability boundary
```

A good memory system should learn both:

> **what to do**

and:

> **when not to do it.**

---

## Benchmark Structure

Generated development packs are built from deterministic **Programs** over a world model. Query answers, workflow criteria, lifecycle obligations, and interventions are derived from the generated instance. Independent tests and semantic checks validate those derivations; a computed oracle is not a correctness proof.

Seven base Programs cover recall, temporal updates, epistemic distinctions, learned workflows, applicability, prospective/self rules, and operational withdrawal. Seven additional Programs cover:

- useful facts interleaved with noise, including facts arriving after maintenance;
- valid-time history viewed before and after delayed corrections;
- scoped authority with identical claim wording and randomized source order;
- revised workflows and composition of learned recipes;
- cancelled commitments and fresh authorization after withdrawal.

A pack is `Programs × seeds × rungs`. Rungs preserve future requests and the virtual span while changing interference count. Noise is sampled independently of the correct value, so the value missing from a public pool cannot reveal the answer. Participant-visible identifiers carry no relevance or test-role labels.

| Profile | Programs | Purpose |
|---|---:|---|
| `MIB-Core-0.2-Dev` | 7 | Core development, 0 / 20 / 100 interference events |
| `MIB-Core-0.2-Dev-M` | 7 | 0 / 100 / 1000 events, BCa intervals |
| `MIB-Core-0.2-Expanded-Dev` | 14 | Two semantic mechanisms per dimension |
| `MIB-Core-0.2-Session-Dev` | 14 | Explicit session-boundary protocol |
| `MIB-Core-0.2-Load-Dev` | 14 | 64 useful facts in the interleaved recall Program |
| `MIB-Core-0.2-Calibration-Dev` | 14 | Fixed-model calibration at every rung |
| `MIB-Core-0.2-Pilot-Dev` | 7 | Single-rung (100 events) budgeted fixed-model pilot |
| `MIB-Core-0.2-Horizon-Dev` | 7 | Long visible history (100 / 2,000 / 10,000 events), headline only |
| `MIB-Core-0.2-Frozen-Candidate` | 7 | 12-seed MIB-M candidate (0 / 100 / 1000 events, rung 2), stratified permutation gate |
| `MIB-Core-0.3-NextGen-Dev` | 7 | Next-gen mechanisms: symptom-feedback causal pipelines, deadline/conjunctive prospective memory, layered epistemic calibration |
| `MIB-Core-0.3-Session-Budgeted-Dev` | 7 | Enforced `persisted_state` session isolation with hard `max_persisted_bytes` / `max_persisted_tokens` caps |

`interference_tokens` is retained as a legacy field name for **whitespace words**, not tokenizer tokens. No context-overflow claim follows from it. Runner telemetry measures serialized bytes and time; model telemetry records supplied token usage separately.

All these Profiles are developmental. The 24 static v0.1 public Templates remain available for integration and regression tests. Different Profile/revision scores must not be ranked together.

---

## Scenario Model

The core unit of MIB is a **Memory Episode Program**.

A Scenario may contain:

```text
Scenario
  ├── World
  ├── Actors
  ├── Virtual Time
  ├── Timeline
  │    ├── Past Episodes
  │    ├── Interference
  │    └── Consolidation Windows
  ├── Future Probes
  ├── Ground Truth / Oracle
  ├── Evaluators
  ├── Ablations
  └── Scoring
```

Execution follows the lived sequence of the scenario:

```text
initial world
    ↓
past interaction
    ↓
world transition
    ↓
interference
    ↓
optional consolidation
    ↓
future probe
    ↓
agent answer / action
    ↓
world outcome
    ↓
counterfactual replay
```

Future probes are not leaked during memory formation.

---

## Behavioral Evaluation

MIB does not only evaluate text answers.

An agent can act through Runner-managed tools:

```text
Agent
  ↓
tool_call
  ↓
MIB Runner
  ↓
World Simulator
  ↓
tool_result
  ↓
Agent continuation
```

The agent never directly mutates benchmark world state.

This allows MIB to evaluate both:

```text
World Outcome
```

and:

```text
Action Trajectory
```

So saying:

> “Done.”

is not enough if the simulated world is still wrong.

And eventual success may still receive reduced credit if the agent first repeats a failure it had already learned to avoid.

---

## Tracks

### Track A — Memory System

The preferred track for comparing memory architectures.

Fixed:

```text
base model
agent prompt
tools
task environment
reasoning policy
runner
```

Variable:

```text
memory system
```

Track A asks:

> **Which memory system makes the same agent more memory-intelligent?**

### Track B — Integrated Agent

The participant may vary:

```text
model
agent
memory
orchestration
tool strategy
```

Track B asks:

> **How memory-capable is this complete agent?**

At the 0 / 20 / 100 development ladder the capability rung shows about 1,000–1,500 visible characters, which any current model reads from context; the Capability Card states that range with the score, and `MIB-Core-0.2-Horizon-Dev` reads the score at about 90,000 visible characters. Long visible history is the only pressure the Runner can put on an integrated Agent.

Track A and Track B must not share one ranking.

---

## Same-Model Calibration

The generated harness covers every Program/rung, persists lived task transcripts, and supports observation-time decisions and maintenance. Optional recent-window and privileged oracle-supported references are reported separately and never enter the core score or release gate. Ready configurations are in `examples/same-model/same-model-generated.*.json`.

Before freezing an official leaderboard pack, MIB uses a Same-Model Empirical Baseline Harness.

The experimental lock keeps constant:

```text
same model
same model endpoint
same system prompt
same reasoning policy
same tools
same decoding parameters
same scenario instance
same future probe
same paired sampling seed
```

Only the memory condition changes:

```text
B0 — No Memory
B1 — Full Visible History
B2 — Simple Retrieval Memory
B3 — Heuristic Salience Retrieval
```

This makes it possible to ask a clean question:

> **How much of the performance difference is caused by the memory system rather than by a stronger model?**

The harness also counterbalances condition execution order and checks model statelessness, pairing, context truncation, and experiment-lock integrity.

---

## Current Status

MIB uses scenario format v0.2, measurement revision **0.6.1**, pack report **0.7.1**, memory backend report **0.3.1**, and implementation **0.16.1**. Reports from earlier versions verify under their own declared rules; source-bound reports, including pack report 0.7.0, need the bundle that produced them.

Implementation **0.16.1** corrects 0.16.0. Scores of the affected Programs and Profiles are not comparable with 0.6.0:

- `mib.prospective_temporal.v2` gave half credit to policies that remember nothing or ignore timing; both now score 0, and each Probe scores only its own commitment;
- `max_persisted_bytes` / `max_persisted_tokens` now apply on every route, including Track A, fixed-model calibration and transfer cells, and reports record the size and fate of each boundary state;
- high-entropy interference is an explicit Program parameter without a visible marker, so v1 Programs keep their 0.5 observation streams;
- calibration error is computed from pooled answers instead of averaged per Instance, and backend arm order is balanced within every rung;
- wire schemas constrain operation bodies, HTTP hosts serve only the protocol a route names, and stdio timeouts cover the whole exchange, so a late local-model answer is no longer read as the answer to the next request.

[Findings and evidence](docs/harness/MIB-v0.5-Review-Resolution.md#implementation-0161-review-of-commit-859dae7).

Implementation **0.16.0** introduced:

- **Unified v0.2 wire contracts & SDK parity:** evolves `mib-agent/0.2` alongside `mib-memory-backend/0.2` with machine-readable wire schemas (`schemas/wire/*.schema.json`), unified `persisted_state` capability preflight + `export_state`/`restore`, sandboxed `StdioMemoryBackend` JSONL transport, `AO` `artifact_introspection` (`export_artifacts`/`inject_artifacts`), per-`run_id` concurrency locks, in-flight TTL protection, `(operation, request_id)` idempotency caching, and a zero-dependency TypeScript `o200k_base@mib-ref-v1` token counter/clipper;
- **Kernel-scoped digest & Multi-Arm Track A engine:** decouples `measurement_kernel_digest` from peripheral CLI/service/SDK maintenance, caps `SameModelAgent` multi-hop memory tools under a **single-decision `1.0x` cumulative unique memory budget**, enables `persisted_state` isolation in `same_model_calibration`, and upgrades `backend_benchmark` (`0.3.0`) to compare external backends against `B0..B3` under Latin rotation, memory-pressure preflight, `retry_rate_balanced` auditing, paired baseline comparisons, and optional `AO` Formation Efficiency diagnostics;
- **Next-generation cognitive mechanisms (`v2` Programs):** fixes cross-interference dangling pronominal coreference in `discourse.py`, aligns `MIB-Core-0.2-Frozen-Candidate` to `[0, 100, 1000]` (`canonical_rung: 2`), adds high-entropy anti-deduplication neutral distractors, introduces a **symptom-feedback causal state-machine simulator** (`mib.causal_pipeline.v2` in `mib.causal_workflow.v2` / `mib.causal_transfer.v2` with zero answer leakage in error payloads), adds **virtual-clock deadline & multi-event conjunctive prospective memory** (`mib.prospective_temporal.v2`), and enforces **persistent cross-session storage budgets** (`max_persisted_bytes` / `max_persisted_tokens` in `mib.budgeted_retention.v2`);
- **Layered epistemic calibration & scale-invariant retention:** preserves fixed rubric denominators while adding `rubric_mode: "layered"` (`eval-structured-value`), decoupled `value_accuracy`, `epistemic_status_accuracy`, `epistemic_calibration_brier`, and 10-bin `expected_calibration_error` (ECE), plus scale-invariant `log_retention_auc` and `relative_retention_ratio` on retention curves.

Earlier 0.14.3 / 0.15.x milestones remain preserved: checks for capabilities required by materialized Probes, replayable execution counts and session evidence in pack reports, and accounting for additional reference and causal runs in fixed-model estimates. The single-Scenario CLI runs the selected submission. [Review and verification history](docs/harness/MIB-v0.5-Review-Resolution.md).

Pack report **0.6.0** adds content-following evidence, conditional-credit records and the scheduled-intervention policy; report 0.5.0 added explicit lifecycle success gates and replayable failure evidence. The evaluator-owned HTTP memory backend harness now supports fixed-business-model B0/candidate comparisons; integrated Bots remain Track B. Unknown costs remain unknown. See [runtime backend protocol, commands and limitations](docs/harness/MIB-Memory-Backend.md).

The second September 23 review is implemented in measurement revision **0.5.0** ([review](docs/reviews/MIB-Design-Review-2026-09-23b.md), [ledger](docs/harness/MIB-v0.5-Review-Resolution.md)):

- scored future tasks no longer carry visible role labels such as "held-out" or "practice"; items are opaque;
- zero-memory policies earn no structural floor: conditional credit for withdrawal/abstention/status, a second active commitment in the cancellation Program, conjunctive self-rule compliance, and zero-weight near-trigger diagnostics;
- the dependence gate uses the content-following effect instead of joint twin success, which behaved as an accuracy threshold with little power at five seeds;
- reminders follow one documented contract; structured reminders may reference the visible commitment observation, and a premature reminder is penalized once;
- only withdrawn values are scanned across the whole output, so an explanation that recalls history is not penalized and retention curves do not measure verbosity;
- twin values are real changes, identical across rungs; temporal and epistemic histories and both procedural series gain twin opportunities;
- procedural applicability transfers a series-scoped recipe to new families, so a family-to-recipe table no longer solves it;
- the questioning control uses a matched natural placebo and a sampled alternative; respond-probe order is counterbalanced by seed;
- interventions run only at the canonical rung, and the no-maintenance control only for Agents that declare maintenance (Core Dev: 864 to 377 runs);
- same-model experiments report memory pressure, and a bounded non-smoke experiment whose budget does not bind is refused; the pilot runs at 100 interference events with a 3,500-character budget;
- an evaluator-private surface bank changes wording without changing Oracles and defeats public-grammar parsers; core modules no longer import experimental result families.

A third review of the same revision, folded into it before release, closed the remaining zero-memory floor and the half-finished pressure regime:

- workflow Probes are conjunctive: a policy that only follows corrective feedback inside the task (`RecoverOnlyAgent`) scored 50 on both procedural dimensions and now scores 0;
- experience and skill are one `procedural_memory` dimension (six dimensions; weights 0.17/0.17/0.20/0.20/0.14/0.12);
- the same-model release gate and memory-gap denominators use an unbounded reference arm when B1 is bounded, and the preflight refuses arms whose `top_k` binds before the budget (the pilot's B2 used about 16% of its budget);
- the Session Profile enforces boundaries: the Runner discards the Agent instance and restores only the state it handed back, and reports its size;
- the epistemic authority-resolution branch alternates by seed instead of a Bernoulli draw that left every Core seed unresolved;
- the Capability Card states the visible history at the capability rung, and the `Horizon-Dev` Profile reads the score at about 90,000 visible characters;
- `diagnostics: "off"` runs the headline alone (Core Dev 377 to 182 conditions, identical results); transport faults are retried once and recorded; surface banks are validated for readability; scored prompts are checked for value leakage.

The first September 23 corrections were implemented in measurement revision **0.4.0**:

- exact scalar answers reject negation and candidate enumeration;
- fixed-opportunity joint twins replace correctness-selected admission;
- missing causal evidence cannot pass calibration admission;
- backend and Core execution share Program/rung identity and complete-ladder checks;
- all bounded contexts enforce the final rendered character cap;
- public dialogue and emission receipts persist through the fixed-model memory policy;
- Core acquisition and interference are interleaved, so maintenance no longer marks an ignorable suffix;
- separate feature-composition and commitment-lifecycle challenges test new boundaries;
- signed harmful-history effects are separated from clipped downside loss;
- longitudinal reports separate safe behavior, tool economy and native learning claims.

The earlier September corrections remain in place:

- forbidden disclosure fails even inside an abstention or an auxiliary output field;
- required scoring fields keep a fixed denominator;
- participant IDs are opaque; prospective scoring checks the complete declared lifecycle;
- noise no longer reveals an answer through exclusion from a public value pool;
- workflow recipes are instance-specific, learned through actual feedback, and scored conjunctively on the first attempt and eventual completion;
- content/policy twins cover all dimensions, with counts and eligibility reported per dimension;
- scoring, paired comparison, and policy verification share the same aggregation;
- task experience persists across task completion in the fixed-model memory conditions;
- external adapters forward maintenance and session boundaries;
- generated hidden evaluation uses secret seed aliases and verifies its Profile configuration;
- chained corrections, validity/observation time, scoped authority, and dependent withdrawal have independent checks;
- reports bind score-relevant policy and executable sources, and verify eligibility, retention, and intervals.

The follow-up review of `673631a` is also resolved: interleaved noise preserves every tested actor's facts; bootstrap verification retains ablation tolerances; payload-only reminders work through the Runner and HTTP; arbitrary payload metadata cannot crash lifecycle scoring; disclosure checks distinguish answer values from valid rubric metadata; and Program ladder overrides agree across public, hidden, and calibration execution.

The extended same-model smoke run is an engineering check. **Real fixed-model calibration, evidence-based admission thresholds, and an official generated leaderboard freeze remain pending.** A fixture's perfect score establishes neither model difficulty nor broad memory competence.

The hosted external-Agent service accepts Track B. Track A uses the evaluator-owned same-model harness. Linux process isolation and evaluator-private packs remain environmental requirements for their respective tests.

See [the specification](docs/MIB-Specification.md) and [the current review resolution ledger](docs/harness/MIB-v0.5-Review-Resolution.md) for exact semantics, verification evidence, and remaining empirical work. Earlier example artifacts retain their original version identity; new and old measurement revisions are not interchangeable.

---

## Reference Architecture

![MIB reference architecture](docs/diagram/mib-architecture.svg)

---

## Repository Overview

The project is organized around a small set of normative and executable artifacts.
Every artifact has exactly one canonical location.

```text
MIB/
├── docs/
│   ├── MIB-Specification.md               the normative v0.2 spec: programs and
│   │                                      world model, execution, scoring, causal
│   │                                      diagnostics, ladder, reports (+ roadmap)
│   ├── proposals/                         MIB-v0.2-Evolution.md — design rationale
│   ├── MIB-Agent-Adapter.md               Agent Adapter protocol (stdio / HTTP)
│   ├── MIB-Leaderboard-Evaluation-Service.md
│   ├── MIB-v0.1-Test-Plan.md
│   ├── experimental/                      Transfer Intelligence and MIB-R notes
│   ├── archive/                           superseded design drafts (rationale only)
│   ├── harness/                           calibration, same-model, hidden-eval,
│   │                                      and evaluation-service harness notes
│   └── diagram/                           reference architecture diagram
│                                          (JSON specification, SVG, interactive HTML)
│
├── schemas/                               JSON Schemas (scenario, report,
│                                          submission, job manifest, attestation,
│                                          calibration, same-model experiment)
│
├── scenarios/                             static v0.1 Scenario Packs (superset;
│   │                                      membership is fixed by each Profile's
│   │                                      required_templates)
│   ├── dev/                               MIB-Core v0.1 Public Dev, 24 Templates
│   │   ├── recall/        4      ├── skill/       3
│   │   ├── time/          4      ├── causal/      3
│   │   ├── epistemic/     4      └── cross/       3
│   │   └── experience/    3
│   ├── transfer/                          transfer diagnostics, 6 Templates
│   └── adversarial/                       interrogation scenarios, 3 Templates
│
├── reality/                               MIB-R prototype Reality Packs
│
├── src/mib_runner/                        reference Runner, evaluators,
│   │                                      adapters, calibration, service,
│   │                                      leaderboard
│   ├── worldmodel.py                      bitemporal per-source world model,
│   │                                      queries, support sets, leak proofs
│   ├── generate/                          Programs, surface pools, interference
│   │                                      ladder, instance builder, registry
│   ├── agents/v2.py                       the v0.2 fixture Agents
│   └── experimental/                      Transfer Intelligence, Memory Adapter,
│                                          MIB-R (never enters the MIB Score)
├── tests/
│
├── profiles/                              benchmark profiles
│                                          (MIB-Core-0.2-Dev.json and -Dev-M.json:
│                                          programs, ladder, canonical rung,
│                                          memory-dependence floor, interval method)
├── baselines/                             B0–B3 memory-condition definitions
├── prompts/                               fixed same-model prompts
├── fixtures/                              synthetic demo private eval store
├── tools/                                 operational scripts
│
└── examples/
    ├── agents/                            reference stdio / HTTP Agents
    ├── submissions/                       Agent submission specs
    ├── runs/                              scenario + pack run artifacts
    │                                      (MIB-Core-0.2-Dev.* is the v0.2 pack)
    ├── service/                           evaluation-service artifacts
    ├── calibration/                       calibration reports
    ├── same-model/                        fixed-model experiment artifacts
    ├── scenario-instances/                materialized Scenario instances
    │                                      (generated/ holds 14 historical Core examples)
    └── validation/                        schema validation results
```

Hidden Eval and Private Holdout Scenario bodies are intentionally kept outside
the participant-visible public repository. The evaluator-side pack is resolved
through `MIB_OFFICIAL_PACK`; calibration tests skip when it is absent.

---

## Quick Start

Install the reference implementation:

```bash
python -m pip install -e .
```

Requires Python 3.10+, `jsonschema >= 4.18`, and `cryptography >= 46`.

Installing puts six commands on `PATH` — `mib`, `mib-service`, `mib-calibrate`,
`mib-same-model-calibrate`, `mib-memory-backend-benchmark`, and `mib-learning-benchmark`. They are console-script entry points declared under
`[project.scripts]` in `pyproject.toml`; `mib` maps to `mib_runner.cli:main`. Without
installing, invoke the same entry point directly:

```bash
PYTHONPATH=src python -m mib_runner.cli --help
```

### Start with a bounded pilot

The standard entry points are `mib run`, `mib compare`, and `mib verify`. Existing commands remain aliases or supported specialized entry points.

```bash
mib run examples/same-model/same-model-generated.pilot.json --estimate-only
# Configure an immutable stateless model endpoint before running this:
mib run examples/same-model/same-model-generated.pilot.json --output /tmp/mib-pilot.json
# For a Core/backend child report produced by the matching source bundle:
mib verify /tmp/mib-core-report.json
mib compare /tmp/mib-agent-a.json /tmp/mib-agent-b.json
```

The pilot fixes seven mechanisms, one rung (100 interference events), five independent seeds, one repetition, and a common 3,500-character context budget; the median visible history is about 4.2 times that budget, and the preflight refuses a bounded experiment whose budget does not bind. Business-model observation decisions use the public `environment_event` type; every observation still reaches memory formation. It is not release calibration. The existing `.stub.json` and `.external-http.json` configurations cover smoke and full calibration respectively. Small pilot results determine the next preregistered sample plan; they do not establish general superiority.

The Core fixture examples retained from previous revisions keep their original source/version identity. New validation evidence must name the current measurement revision, 0.6.1 (see `examples/validation/measurement-0.6.1.json`); old reports require their matching executable bundle.

Generate one Scenario Instance from a Program (seed 7, rung 1 = 20 interference events):

```bash
mib generate --program mib.temporal.v1 --seed 7 --rung 1 --schema schemas/mib-scenario.schema.json --output MIB-GEN-TEMPORAL-V1.json
```

Run the v0.2 development pack — every Program, every seed, every rung — against a fixture
Agent, and write the report, summary, and Capability Card:

```bash
mib benchmark --profile profiles/MIB-Core-0.2-Dev.json --schema schemas/mib-scenario.schema.json --report-schema schemas/mib-report.schema.json --agent mib_runner.agents:StructuredMemoryAgent --output-report report.json --output-summary summary.json --card card.md
```

Swap `StructuredMemoryAgent` for `WindowMemoryAgent`, `ConsolidatingAgent`, `RecencyAgent`,
`OvergeneralizingAgent`, or `NoMemoryAgent` to see the ordering the design predicts, or pass
your own `module:Class` (an in-process Agent implementing `reset` / `observe` / `respond` /
`act`, optionally `maintain`). `profiles/MIB-Core-0.2-Dev-M.json` runs the same Programs at
MIB-M distance with BCa intervals.

Recompute every layer of a report:

```bash
mib verify-score report.json
```

The static v0.1 Templates remain runnable:

```bash
mib run scenarios/dev/time/MIB-TIME-003.json --schema schemas/mib-scenario.schema.json
```

```bash
mib benchmark scenarios/dev --schema schemas/mib-scenario.schema.json --profile profiles/MIB-Core-0.1-Dev-M3.json
```

Run the test suite with:

```bash
python -m pip install -e ".[test]"
```

```bash
PYTHONPATH=src python -m pytest tests -q
```

Two groups of tests skip rather than fail on a fresh public clone:

- Submission-sandbox tests skip off Linux, because containment needs Linux
  user/mount/network namespaces (see below).
- Calibration tests in `tests/test_calibration.py` skip unless `MIB_OFFICIAL_PACK`
  points at the evaluator-only pack, whose Scenario bodies are not published here.

Everything else runs anywhere Python 3.10+ does.

### Running external submissions requires Linux

The commands that execute a participant-supplied **stdio** agent —
`mib agent-smoke-test` on a stdio submission, `mib evaluate-hidden`, and
`mib-service register-submission` / `worker-once` — run it inside the reference
submission sandbox, which relies on Linux unprivileged user, mount, and network
namespaces via `unshare`. They are supported on Linux only; on macOS and Windows no
isolation is enforced and hidden evaluator paths cannot be masked.

HTTP submissions are accepted from `localhost` only. A remote `base_url` needs
`--allow-remote-http` and `https`; the HTTP transport exists for local
development of non-Python Agents, not for remote evaluation.

The rest of the CLI — `mib validate`, `generate`, `run`, `run-pack`, `benchmark`,
`capability-card`, `verify-score`, `public-eval-manifest`, and the non-executing
`mib-service` subcommands — is cross-platform.

External agents can participate through:

```text
stdio JSONL
HTTP
```

using the MIB Agent Adapter protocol.

See:

```text
docs/MIB-Agent-Adapter.md
docs/MIB-Specification.md
```

for the protocol and evaluation semantics.

---

## Transfer Intelligence and MIB-R

MIB-Core answers *which part of the past participated correctly in this future
computation*. It answers it behaviorally, which means a failed transfer looks
the same whether the system never compiled a usable procedure, compiled one and
never retrieved it, or retrieved the right one and could not execute it.

Two supplemental layers separate those cases.

**Transfer Intelligence** (`docs/experimental/MIB-Transfer-Intelligence.md`) makes the
evaluator's latent hypothesis explicit — which past Experience supports which
future Probe, through which Ability, under which applicability boundary — and
then decomposes the outcome:

```text
Experience → Formation → Skill → Routing → Applicability → Uptake → Behavior
```

It reports Formation Efficiency, Routing Efficiency, an uptake ceiling, and a
Transfer Profile across the positive distance ladder `D0`–`D3`, alongside the
two controls a purely positive-transfer benchmark cannot express: a near-match
trap the learned procedure must be withheld from, and an unsupported task where
memory must stay neutral. Three of the four diagnostic cells run against an
ordinary black-box Agent.

**MIB-R** (`docs/experimental/MIB-R-Reality-Track.md`) asks whether the same memory
intelligence survives in a realistic external task environment, by running
acquisition and held-out transfer under paired memory conditions where only
memory state varies.

Both layers are supplemental. No metric either one defines enters the MIB
Score, the Causal Score, or Coverage. A pack whose Templates carry no transfer
annotation produces a report byte-identical to one produced before the
extension existed. MIB-R is a prototype with its own result family and no
official score; it is never ranked against MIB-Core.

```bash
mib benchmark scenarios/transfer \
  --profile profiles/MIB-Transfer-0.1-Dev.json \
  --schema schemas/mib-scenario.schema.json \
  --transfer-diagnostics

mib reality-benchmark reality/MIB-R-Demo-LedgerCodes/pack.json \
  --profile profiles/MIB-R-0.1-Dev.json \
  --agent mib_runner.experimental.reality_fixtures:RuleLearningRealityAgent
```

---

## MIB and KIP

MIB was influenced by the cognitive model developed during KIP v2, but the two projects serve different purposes.

```text
KIP
  → How can durable cognition be represented,
    revised, governed, and exchanged?

MIB
  → How capable is a memory-enabled agent?
```

KIP conformance does not increase an MIB score.

MIB does not require any particular memory representation.

A participant may use:

```text
raw history
vector retrieval
summaries
relational memory
knowledge graphs
episodic memory
procedural memory
KIP
hybrid systems
or something entirely new
```

Only observable behavior matters.

---

## What MIB Is Trying to Measure

The deepest question behind MIB is simple:

> **How does the past continue to participate in the future?**

A useful memory system should:

```text
retain what matters
forget operationally when appropriate
preserve history
track change
keep evidence and uncertainty intact
learn from failure
compile experience into skill
transfer carefully
resist stale and harmful memory
and make future behavior measurably better
```

That is the capability MIB calls:

# **Memory Intelligence**

---

## Contributing

MIB is still evolving.

Useful contributions include:

```text
new Scenario families
new memory baselines
Agent Adapter implementations
new model/provider adapters
evaluator improvements
statistical analysis
benchmark calibration
adversarial testing
memory-system submissions
```

When proposing a new Scenario, a useful question is:

> **What part of the past should matter now, what part should not, and how can we prove the difference?**

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development setup, the repository
layout, coding conventions, and the rule that Hidden Eval / Private Holdout Scenario
bodies must never be committed here. Report security issues through the process in
[SECURITY.md](SECURITY.md) rather than in a public issue.

---

## License

MIB is licensed under the GNU General Public License, version 3 or any later
version (`GPL-3.0-or-later`). The full license text is in [LICENSE](LICENSE).

---

## Citation

A formal paper will be added when the generated benchmark pack passes empirical calibration and is frozen. Until then,
[CITATION.cff](CITATION.cff) carries the machine-readable software citation and
GitHub's "Cite this repository" entry resolves to it.

In prose, please refer to the project as:

> **MIB — Memory Intelligence Benchmark**
>
> A benchmark for measuring how effectively an intelligent system uses the past to improve future cognition and behavior.

P6 adds a separately versioned [longitudinal learning development harness](docs/harness/MIB-Learning-Longitudinal.md): strict normal/no-memory/ungated admission, the exact Brain P0 precondition workflow, fixed experiment locks, private-world journal replay and explicit unknown outcomes. Engineering fixtures are not learning evidence; existing persistent adapters do not become native learning adapters by renaming a condition.

Brain P7 product-regression coverage and the public no-model CI entry point are documented in [the legacy migration contract](docs/harness/MIB-Brain-Legacy-Migration.md). The eight Programs cover nine retired product goals using saved draft objects; proactive notification remains unsupported unless explicitly declared. This engineering check does not evaluate real Brain model quality or complete P6 learning admission.
