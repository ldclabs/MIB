# Runtime Memory Backend and Multi-Arm Track A Contract

**Implementation:** 0.16.1 | **Measurement Revision:** 0.6.1 | **Backend Report:** 0.3.1 | **Pack Report:** 0.7.1  
**Machine-Readable Wire Schema:** [`schemas/wire/mib-memory-backend-wire.schema.json`](../../schemas/wire/mib-memory-backend-wire.schema.json)

Implementation **0.16.1** provides `mib-memory-backend/0.2` (and legacy `0.1`) over **both HTTP and sandboxed stdio JSONL** on the Track A runtime memory seam. It drives external memory engines through the evaluator-owned `SameModelAgent`, `EpisodeRunner`, World Simulator, deterministic evaluators, and kernel-verified score aggregation. A participant's integrated Bot belongs to Track B even when it also exposes a memory-only endpoint.

## Success gates and report versions

- **Pack reports (`MIBReport`):** version **0.7.1**, binding `measurement_kernel_digest` (core world model, generators, runner, evaluators, scoring, dependence, tokenizer) alongside `runner_source_digest` provenance. Historical `0.1.0`–`0.6.0` pack reports remain verifiable under their respective rules; `0.7.0` reports need the 0.16.0 bundle that produced them.
- **Memory backend reports (`MIBMemoryBackendReport`):** version **0.3.1** (`schemas/mib-memory-backend-report.schema.json`), retaining backward verification for `0.1.0`, `0.2.0`, `0.2.1`, and `0.3.0`.

Every run begins with `describe`. Required capabilities must be explicitly `true`. During execution, `reset`, `observe`, declared `maintain`, `session_boundary`, and (when `persisted_state` is active) `restore` must return `accepted: true` with no error. Any lifecycle or retrieval contract failure invalidates the run (`status: "invalid"`), turning every scheduled Probe into `execution_failure` with score `0.0` while preserving fixed denominators.

## Transports and Wire Protocol (`0.1` & `0.2`)

All requests and responses conform to `schemas/wire/mib-memory-backend-wire.schema.json`.

- **HTTP transport (`HttpMemoryBackend`):**
  - `GET /mib-memory/v0.2/describe` and `POST /mib-memory/v0.2/<operation>` (or `/mib-memory/v0.1/...`).
  - Auto-negotiation (`protocol_version: "auto"`): probes `v0.2/describe` and falls back to `v0.1/describe` on HTTP `404`.
  - Fields: `base_url`, `timeout_seconds`, `api_key_env`, `allow_remote_http`, `protocol_version`, `transport_retries`.
- **Stdio JSONL transport (`StdioMemoryBackend`):**
  - Configure `"memory_backend": {"transport": "stdio", "command": ["python3", "my_backend.py"], "protocol_version": "auto"}`.
  - Runs local Python/Node/Rust memory engines over newline-delimited JSON without opening TCP ports, fully compatible with socket-restricted sandboxes.
  - Fields: `command`, `env`, `stage`, `timeout_seconds`, `protocol_version`, `transport_retries`. Use `stage: [{"source": "...", "dest": "..."}]` to copy local scripts or dependencies into the sandbox workdir (relative `source` paths resolve against the experiment file directory). The timeout covers writing the request and reading the complete response line. A timeout ends the process and never triggers protocol fallback.
- **Bounded read-only transport retries:** Read-only operations (`describe`, `retrieve`, `attention`, `expand`, `export_state`, `export_artifacts`) retry transient transport disconnects once while reusing the identical `request_id`; mutating operations (`reset`, `observe`, `maintain`, `session_boundary`, `restore`, `inject_artifacts`) rely on server-side `(operation, request_id)` idempotency caches (`MemoryBackendHost`).

### Core & `0.2` Capabilities

| Operation / Field | Capability Flag | Purpose |
| --- | --- | --- |
| `describe`, `reset`, `observe`, `retrieve`, `maintain`, `session_boundary`, `close` | Core (`observe`, `retrieve`, `maintenance`, `session_boundary`, `virtual_time`, `run_isolation`) | Base formation, bounded retrieval (`{items:[{id,content}], truncated}`), offline maintenance, transient clearing, and cumulative run cost receipts. |
| `retrieve` / `expand` with `limit_tokens`, `tokenizer` | `token_budget` | Unified `o200k_base` token budgeting alongside `limit_chars`, eliminating char-to-token ratio bias across JSON graphs, CJK, and English prose. |
| `observe` `attention_candidates` / `POST /attention` | `attention` | Zero-business-LLM-cost prospective trigger screening when `agent.attention_gated_observe: true`. |
| `POST /expand` (`{item_ids, limit_chars, limit_tokens, tokenizer}`) | `expand` | Read-only graph/node expansion for `agent.memory_tools_max_hops` (1–2). **Single-decision cumulative cap (`1.0x`):** Hop 0 reserves ~35% budget headroom and all hops of a single decision share one cumulative unique memory budget (`<= max_memory_chars` and `<= max_memory_tokens`), closing any `(max_hops + 1) * B` leakage channel. |
| `POST /export_state` & `POST /restore` | `persisted_state` | Cross-session serialization for `session_isolation: "persisted_state"` Profiles (including `max_persisted_bytes` / `max_persisted_tokens` enforcement). |
| `POST /export_artifacts` & `POST /inject_artifacts` | `artifact_introspection` | Bridges Track A memory backends directly into the 2×2 Transfer Diagnostics matrix (`AO` cell: Automatic Formation under Oracle Routing), making Formation Efficiency measurable without custom Python wrappers. |

## Unified Multi-Arm Track A Benchmark (`0.3.x`)

`mib-memory-backend-benchmark` compares `candidate` against `B0` (`NullMemoryBackend`) and optionally the built-in Same-Model reference arms **`B1` (bounded recent/full history), `B2` (lexical top-k), and `B3` (salience + lexical heuristic)** under the **exact same** business LLM, prompts, tools, decoding parameters, paired seeds, and character/token memory budget:

```json
{
  "id": "track-a-multi-arm-dev",
  "pack": "../../scenarios/dev",
  "profile": "../../profiles/MIB-Core-0.3-NextGen-Dev.json",
  "scenario_schema": "../../schemas/mib-scenario.schema.json",
  "model": {
    "client": "openai_compatible",
    "model_id": "gpt-4o-mini-2024-07-18",
    "endpoint": "https://api.openai.com/v1/chat/completions",
    "api_key_env": "OPENAI_API_KEY",
    "parameters": { "temperature": 0 },
    "seed_policy": "paired_per_call"
  },
  "agent": {
    "system_prompt": "../../prompts/same-model-agent-v0.1.txt",
    "reasoning_policy": "../../prompts/reasoning-policy-v0.1.txt",
    "max_memory_chars": 3500,
    "max_memory_tokens": 900,
    "budget_tokenizer": "o200k_base",
    "memory_tools_max_hops": 1,
    "attention_gated_observe": true,
    "observe_decisions": true,
    "maintenance_decisions": false
  },
  "memory_backend": {
    "transport": "stdio",
    "command": ["python3", "../../examples/sdk/memory_backend_v02_server.py", "--stdio"],
    "protocol_version": "mib-memory-backend/0.2"
  },
  "execution": {
    "baseline_arms": ["B0", "B1", "B2", "B3"],
    "instance_seeds": [101, 202, 303, 404, 505],
    "repetitions": 1,
    "include_ablations": true,
    "purpose": "pilot",
    "min_memory_pressure": 1.0,
    "bootstrap_resamples": 1000
  }
}
```

- **Schedule & fairness:** `stratified_latin_rotation_v2` rotates the arms within each (Program, rung) cell, so no arm keeps one position at one distance. Reports up to `0.3.0` verify under the rotation they declare. `fairness_audit` verifies statelessness preflight digests, prompt/model/decoding fingerprints, hidden condition labels, clean execution, `retry_rate_balanced` across all arms, and paired seeds/instances.
- **Memory pressure & paired comparisons:** reports include `memory_pressure` (enforcing `min_memory_pressure` preflight when `purpose` is `"pilot"` or `"full"`), `paired_comparisons` (`candidate` vs each baseline arm with optional paired bootstrap CIs, or the reason in `paired_ci_unavailable`), and optional `transfer_diagnostics` (`execution.transfer_diagnostics.enabled: true`). Transfer diagnostics report their own run count and business-model usage; they are not replayable from the report.
- **Storage budget:** the caps of the Profile apply to every arm and to transfer cells. An oversize state is dropped, so that backend session has no `restore`; the run records it as `restored: false`.
- **Retrieval token budget:** `o200k_base` names two counters, exact `tiktoken` and the reference estimator of the SDKs. A retrieval that fits under either is conformant. The final prompt is cut with the evaluator's own counter.

## Commands & SDKs

```bash
mib-memory-backend-benchmark experiment.json \
  --output-json backend-report.json \
  --report-schema schemas/mib-memory-backend-report.schema.json \
  --max-concurrency 4 \
  --checkpoint /tmp/backend-run
mib verify backend-report.json
```

Zero-boilerplate `mib-memory-backend/0.2` hosts (`MemoryBackendHost`, HTTP + stdio servers, per-`run_id` concurrency locks, in-flight TTL protection, `(operation, request_id)` idempotency cache, and `o200k_base` budget clipping) ship in both Python (`mib_runner.sdk`: `MIBMemoryBackendBase`, `serve_memory_backend_http`, `serve_memory_backend_stdio`) and TypeScript (`sdk/typescript`: `serveMemoryBackendHttp`, `serveMemoryBackendStdio`, `countTokens`, `clipItemsToBudget`).
