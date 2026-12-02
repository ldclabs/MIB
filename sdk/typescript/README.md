# `@ldclabs/mib-sdk` — TypeScript / Node.js SDK for MIB

Zero-runtime-dependency TypeScript SDK implementing:

- **Track B Integrated Agent Adapter (`mib-agent/0.1`)** over HTTP (`serveAgentHttp`) and stdio (`serveAgentStdio`), with built-in monotonic session TTL eviction, active session caps, and HTTP request-body size limits.
- **Track A Memory Backend (`mib-memory-backend/0.2`)** over HTTP (`serveMemoryBackendHttp`), including `attention`, `expand`, `export_state`, `restore`, and `o200k_base` token-budget fields.

## Quickstart (Track B Agent)

```ts
import { serveAgentHttp, structuredAnswer, type MIBAgent } from "@ldclabs/mib-sdk";

class MyAgent implements MIBAgent {
  private notes: string[] = [];

  describe() {
    return {
      protocol: "mib-agent/0.1" as const,
      implementation: { name: "My TS Agent", version: "0.1.0", vendor: "Acme" },
      track_support: ["integrated_agent" as const],
      capabilities: {
        observe: true, respond: true, act: true, runner_managed_tools: true,
        virtual_time: true, seedable: true, structured_output: true,
        spontaneous_emissions: false, maintenance: false, session_boundary: false,
      },
    };
  }

  reset() { this.notes = []; return { accepted: true as const }; }
  observe({ observation }: Parameters<MIBAgent["observe"]>[0]) {
    if (observation.content) this.notes.push(observation.content);
    return { accepted: true as const, emissions: [] };
  }
  respond() {
    return this.notes.length
      ? structuredAnswer(this.notes[this.notes.length - 1], "known", 0.5)
      : structuredAnswer(null, "unknown");
  }
}

serveAgentHttp(() => new MyAgent(), { host: "127.0.0.1", port: 8080 });
```

## Build

```bash
npm install
npm run build
```
