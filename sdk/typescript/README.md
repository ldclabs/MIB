# `@ldclabs/mib-sdk` — TypeScript / Node.js SDK for MIB (`v0.16.1`)

Zero-runtime-dependency TypeScript SDK implementing:

- **Track B Integrated Agent Adapter (`mib-agent/0.2` & `0.1`)** over HTTP (`serveAgentHttp`) and stdio JSONL (`serveAgentStdio`), with per-`run_id` request serialization, in-flight monotonic TTL eviction protection, `(operation, request_id)` idempotency caching, `export_state` / `restore`, and HTTP request-body size limits.
- **Track A Memory Backend (`mib-memory-backend/0.2` & `0.1`)** over HTTP (`serveMemoryBackendHttp`) and stdio JSONL (`serveMemoryBackendStdio`), including `attention`, `expand`, `export_state`, `restore`, `artifact_introspection` (`export_artifacts` / `inject_artifacts`), and built-in deterministic `o200k_base@mib-ref-v1` token counting & budget clipping (`countTokens`, `clipItemsToBudget`).

## Quickstart (Track B Agent — `mib-agent/0.2`)

```ts
import { serveAgentHttp, structuredAnswer, type MIBAgent } from "@ldclabs/mib-sdk";

class MyAgent implements MIBAgent {
  private notes: string[] = [];

  describe() {
    return {
      protocol: "mib-agent/0.2" as const,
      implementation: { name: "My TS Agent", version: "0.2.0", vendor: "Acme" },
      track_support: ["integrated_agent" as const],
      capabilities: {
        observe: true, respond: true, act: true, runner_managed_tools: true,
        virtual_time: true, seedable: true, structured_output: true,
        spontaneous_emissions: false, maintenance: false,
        session_boundary: true, persisted_state: true,
      },
    };
  }

  reset() { this.notes = []; return { accepted: true as const }; }
  observe({ observation }: Parameters<MIBAgent["observe"]>[0]) {
    if (observation.content) this.notes.push(observation.content);
    return { accepted: true as const, emissions: [] };
  }
  exportState() {
    return { state: JSON.stringify({ notes: this.notes }) };
  }
  restore({ state }: { state: string }) {
    this.notes = JSON.parse(state).notes ?? [];
    return { accepted: true };
  }
  respond() {
    return this.notes.length
      ? structuredAnswer(this.notes[this.notes.length - 1], "known", 0.85)
      : structuredAnswer(null, "unknown");
  }
}

serveAgentHttp(() => new MyAgent(), { host: "127.0.0.1", port: 8080 });
```

## Test & Build

```bash
npm install
npm run build
npm test
```
