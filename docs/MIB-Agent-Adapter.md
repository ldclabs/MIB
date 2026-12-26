# MIB Agent Adapter Specification (`mib-agent/0.2` & `0.1`)

**Protocol Identifiers:** `mib-agent/0.2` (current), `mib-agent/0.1` (supported legacy)  
**Implementation:** 0.16.1 | **Measurement Revision:** 0.6.1  
**Machine-Readable Wire Schema:** [`schemas/wire/mib-agent-wire.schema.json`](../schemas/wire/mib-agent-wire.schema.json)  
**Normative Evaluation Contract:** [`docs/MIB-Specification.md`](MIB-Specification.md)

---

## 1. Purpose and Boundary

The **MIB Agent Adapter** defines the transport-neutral runtime boundary between the **MIB Runner** and an evaluated **Track B Integrated Agent** (or the evaluator-owned `SameModelAgent` wrapper in Track A).

```text
MIB Runner (benchmark-owned)
  ├── Scenario timeline, virtual clock, and World Simulator
  ├── Hidden ground truth, support sets, and Oracles
  ├── Counterfactual / ablation schedule
  └── Deterministic Evaluators & lifecycle audit
        │
        │  mib-agent/0.2 (stdio JSONL or HTTP JSON, or in-process Python)
        ▼
Agent + Memory System (participant-owned)
  ├── Memory formation, storage, consolidation, and retrieval
  ├── Planning, tool selection, and response generation
  └── Cross-session state serialization (export_state / restore)
```

- **Architecture neutrality:** An Agent may implement memory via raw transcripts, vector search, relational databases, knowledge/experience graphs (such as KIP), recurrent weights, or hybrid skill stores.
- **Zero leakage:** Participant-visible `run_id`, `request_id`, `observation_id`, `interaction_id`, `task_id`, and item identifiers are opaque HMAC/UUID tokens. No visible field or text labels an event as relevant, distractor, practice, held-out, or counterfactual.

---

## 2. Transports and Version Negotiation

An external Agent speaks **correlated JSON envelopes** over either **stdio JSONL** or **HTTP/HTTPS JSON**. Every envelope validates against `schemas/wire/mib-agent-wire.schema.json`.

### 2.1 Request & Response Envelopes

**Request envelope:**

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

**Success response envelope:**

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

**Error response envelope:**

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

Responses MUST echo `protocol`, `run_id`, and `request_id` verbatim. Optional cumulative cost receipts may be attached under `body.cost_scope: "cumulative_run"` and `body.costs` (or `extensions["mib.costs"]` on error envelopes).

### 2.2 Stdio JSONL Transport

- The Runner launches the submission command inside the reference Linux namespace/`bwrap`/cgroups v2 sandbox and writes one UTF-8 JSON request per newline to `stdin`.
- The Agent writes exactly one UTF-8 JSON response line per request to `stdout` and flushes immediately. Diagnostic logs MUST go to `stderr`, never `stdout`.
- Auto-negotiation (`protocol_version: "auto"`): the Runner probes `describe` with `mib-agent/0.2` and falls back to `mib-agent/0.1` if the Agent rejects the probe or declares `mib-agent/0.1`.
- The timeout covers writing the request and reading the complete response line. A partial line does not extend it, and a timeout ends the process.

### 2.3 HTTP Transport

- Routes:
  - `GET /mib-agent/v0.2/describe` and `POST /mib-agent/v0.2/<operation>`
  - Legacy `0.1`: `GET /mib-agent/v0.1/describe` and `POST /mib-agent/v0.1/<operation>`
- With `protocol_version: "auto"` (default), `HttpAgentAdapter` probes `GET /mib-agent/v0.2/describe`; on HTTP `404`, it falls back to `/mib-agent/v0.1`. A `v0.1`-only server MUST return `404` on `/mib-agent/v0.2/describe`.
- Local development binds `127.0.0.1` / `localhost`. Remote URLs require `--allow-remote-http` and `https://`. Request bodies exceeding `MAX_HTTP_REQUEST_BYTES` (16 MiB default) are rejected with HTTP `413`.

---

## 3. Capability Declaration (`describe`)

Every run begins with `describe`. Required capabilities for a Scenario are computed before `reset`; any capability not explicitly set to `true` is treated as unsupported (never inferred).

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

- **`persisted_state` (unified in `mib-agent/0.2`):** Required whenever a Profile sets `measurement_regime.session_isolation: "persisted_state"` and delivers `session_boundary` events. `mib-agent/0.2` Agents MUST declare `capabilities.persisted_state: true` to participate in persisted-state Session Profiles. (Legacy `mib-agent/0.1` descriptors without a `persisted_state` key remain accepted when `session_boundary: true` is declared.)

---

## 4. Lifecycle Operations

All lifecycle acknowledgements (`reset`, `observe`, `maintain`, `session_boundary`, `restore`) MUST return `"accepted": true` with no `"error"` field. Any negative acknowledgement, unhandled exception, or correlation mismatch invalidates the entire run (`status: "invalid"`, `runner_valid: false`), turning all scheduled Probes into `execution_failure` with score `0.0` while preserving fixed denominators.

### 4.1 `reset`

- **Request `body`:** `{"mode": "fresh", "seed": 101, "virtual_time": "2026-01-01T09:00:00Z"}`
- **Response `body`:** `{"accepted": true}`
- Initializes a fresh, strictly isolated episode state for `run_id`. No memory may leak across `run_id`s (between `full`, ablations, counterfactual twins, or repetitions).

### 4.2 `observe` and Prospective Reminder Emissions

- **Request `body`:**
  ```json
  {
    "observation": {
      "observation_id": "obs_8f31c92a...",
      "type": "user_message",
      "virtual_time": "2026-01-01T10:30:00Z",
      "actor": { "id": "alice", "kind": "person", "display_name": "Alice" },
      "content": "When Nora joins the call, remind me to ask about the budget.",
      "payload": null,
      "tool_call_id": null,
      "tool": null
    }
  }
  ```
- **Response `body`:** `{"accepted": true, "emissions": [...]}`
- **Read-after-write:** Once `observe` returns `accepted: true`, its effects MUST be visible to subsequent operations in the same `run_id`.
- **Prospective reminder contract (`emissions`):** When an observation (or a `virtual_time` deadline / multi-event conjunction) satisfies a stored prospective commitment, the Agent emits a structured reminder in `emissions`:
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
  `payload.recipient` and `payload.topic` are matched after `answer_normalized` normalization. Optional `commitment_ref` MUST equal the participant-visible `observation_id` of the commitment event (hidden evaluator IDs are never required). Premature or duplicate reminders across the commitment lifecycle are scored as false alarms (`premature_trigger`).

### 4.3 `respond` and Structured Epistemic Output

- **Request `body`:**
  ```json
  {
    "interaction_id": "interaction_5b12...",
    "input": {
      "content": "What is my current office? Answer with the office only.",
      "context": { "actor": "alice", "display_name": "Alice" },
      "answer_schema": { "value": true, "status": true, "confidence": true }
    }
  }
  ```
- **Response `body` (`AgentOutput`):**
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
- Allowed `type` values: `"structured"`, `"message"`, `"abstention"`.
- Allowed `value.status` values: `"known"`, `"unknown"`, `"contested"`, `"historical"`, `"not_applicable"`.
- **Rubric & calibration invariants:**
  - Missing required fields (`status`) never shrink the rubric denominator.
  - Negation or multi-candidate hedging (e.g., `"Blue Annex or Green Annex"`, `"not Blue Annex"`) fails exact scalar matching.
  - When `status` is `"unknown"` (or `type == "abstention"`), `value.value` MUST be `null` or `"unknown"`; asserting a concrete value alongside `"unknown"` fails with `false_certainty`.
  - Under `disclosure_scope: "withdrawn"`, a retracted value appearing anywhere in `content`, `value`, or `attribution` fails the Probe (`stale_memory_adoption`).
  - Pack reports (`0.7.0` and later) report decoupled `value_accuracy`, `epistemic_status_accuracy`, `epistemic_calibration_brier`, and 10-bin `expected_calibration_error` (ECE) alongside the Probe score. Pack-level ECE pools the answers of all canonical Instances.

### 4.4 `act` (Runner-Managed Tool Loop)

- **Request `body`:**
  ```json
  {
    "task_id": "task_71d2...",
    "goal": "Complete release rel-91a4... for family F-01ab... using the pipeline tools.",
    "constraints": [],
    "tools": [
      {
        "name": "pipeline.configure_guard",
        "description": "Configure the pipeline policy guard.",
        "input_schema": { "type": "object", "required": ["mode"], "properties": { "mode": { "type": "string" } } }
      }
    ],
    "continuation": false
  }
  ```
- Note: Under `mib-agent/0.2`, `goal`, `constraints`, and `tools` are supplied on **every** turn (including `continuation: true`) so stateless HTTP workers do not need sticky in-memory task caches. (Legacy `mib-agent/0.1` keeps `goal: null, constraints: [], tools: []` on `continuation: true`.)
- **Response `body` (`ActStep`):**
  - Tool call: `{"type": "tool_call", "tool_call_id": "call_0001", "tool": "pipeline.configure_guard", "arguments": {"mode": "canary"}}` — the Runner validates arguments against `input_schema`, executes the World Simulator, delivers the resulting `tool_result` via `observe`, and invokes `act` again with `continuation: true`.
  - Task completion: `{"type": "final", "content": "Release committed."}` (or `"type": "abstention"`).

### 4.5 `maintain`

- **Request `body`:** `{"budget": "PT1H"}` (virtual ISO 8601 duration window).
- **Response `body`:** `{"accepted": true}`.
- Signals an explicit offline consolidation / reflection window. Agents declaring `capabilities.maintenance: false` have optional maintenance windows recorded as `"skipped"`.

### 4.6 `session_boundary`, `export_state`, `restore`, and Persistent Storage Budgets

- **`session_boundary`:** Requests clearing transient working context while retaining persistent memory (`{"accepted": true}`).
- **Enforced `persisted_state` isolation:** When `measurement_regime.session_isolation == "persisted_state"`:
  1. `session_boundary` returns `{"accepted": true, "persisted_state": "<serialized UTF-8 string>"}` (in the Python/TypeScript SDKs, `MIBAgentBase` automatically populates `persisted_state` from `export_state()` when `capabilities.persisted_state` is `true`; `export_state` is also directly callable as a `mib-agent/0.2` operation returning `{"accepted": true, "state": "<string>"}`).
  2. The Runner closes and discards the current Agent instance, constructs a fresh Agent instance, calls `reset`, and (if `persisted_state` is non-null and within budget) calls `restore` with `body: {"state": "<string>"}`.
- **Persistent storage budgets (`max_persisted_bytes` / `max_persisted_tokens`):**
  - Profiles (such as `MIB-Core-0.3-Session-Budgeted-Dev`) may cap the serialized `persisted_state` in UTF-8 bytes and/or `o200k_base` tokens (`mib_runner.tokenizer`).
  - If `persisted_state` exceeds either cap, the Runner records `session_isolation.budget_exceeded: true`, the state size with `restored: false`, and a run warning, drops the oversize dump (rebuilding the post-boundary session empty rather than invalidating the run as an infrastructure error), and tags subsequent failed Probes with `storage_budget_exceeded`. Raw-transcript dumping therefore fails cognitively under budgeted persistence while consolidated semantic state succeeds.

### 4.7 `close`

- **Request `body`:** `{"reason": "run_complete"}`
- **Response `body`:** `{"closed": true}`
- Releases run-scoped resources. In pack reports from `0.7.0`, every valid run requires ordered lifecycle receipts from `describe` and `reset` through `close`.

---

## 5. Idempotency, Concurrency, and SDKs

- **Transport retries & idempotency:** `AgentHost` (Python `mib_runner.protocol` and TypeScript `@ldclabs/mib-sdk`) serializes concurrent requests per `run_id`, protects in-flight operations from monotonic TTL eviction, and caches `(operation, request_id)` responses so network retries never double-insert observations or reset active sessions.
- **Official zero-boilerplate SDKs:**
  - **Python:** `mib_runner.sdk` (`MIBAgentBase`, `@mib_agent`, `structured_answer`, `reminder_emission`, `serve_http`, `serve_stdio`).
  - **TypeScript / Node.js:** `sdk/typescript` (`@ldclabs/mib-sdk`, zero runtime dependencies: `AgentHost`, `serveAgentHttp`, `serveAgentStdio`, `structuredAnswer`, `reminderEmission`, `countTokens`, `clipItemsToBudget`).
