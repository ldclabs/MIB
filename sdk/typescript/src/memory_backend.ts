import http, { type Server as HttpServer } from "node:http";
import readline from "node:readline";
import {
  DEFAULT_MAX_ACTIVE_SESSIONS,
  DEFAULT_MAX_REQUEST_BYTES,
  DEFAULT_SESSION_TTL_MS,
} from "./agent.js";
import { clipItemsToBudget, DEFAULT_TOKENIZER } from "./tokenizer.js";
import type {
  CostSummary,
  MemoryArtifact,
  MemoryBackendDescriptor,
  MemoryItem,
  ProtocolEnvelope,
} from "./types.js";

export interface MIBMemoryBackend {
  describe(): MemoryBackendDescriptor;
  costSummary(): CostSummary;
  onReset(args: { seed: string | number | null; virtualTime: string | null }): Promise<void> | void;
  onObserve(args: { observation: Record<string, unknown>; virtualTime: string | null }): Promise<Array<Record<string, unknown>> | void> | Array<Record<string, unknown>> | void;
  onRetrieve(args: { query: string; limitChars: number; limitTokens?: number | null; tokenizer: string; virtualTime: string | null }): Promise<{ items: MemoryItem[]; truncated: boolean }> | { items: MemoryItem[]; truncated: boolean };
  onAttention?(args: { virtualTime: string | null; observation?: Record<string, unknown> | null }): Promise<Array<Record<string, unknown>>> | Array<Record<string, unknown>>;
  onExpand?(args: { itemIds: string[]; limitChars: number; limitTokens?: number | null; tokenizer: string; virtualTime: string | null }): Promise<{ items: MemoryItem[]; truncated: boolean }> | { items: MemoryItem[]; truncated: boolean };
  onMaintain?(args: { budget: string | null; virtualTime: string | null }): Promise<void> | void;
  onSessionBoundary?(args: { virtualTime: string | null }): Promise<void> | void;
  onExportState?(args: { virtualTime: string | null }): Promise<string> | string;
  onRestore?(args: { state: string; virtualTime: string | null }): Promise<void> | void;
  onExportArtifacts?(args: { virtualTime: string | null }): Promise<MemoryArtifact[]> | MemoryArtifact[];
  onInjectArtifacts?(args: { artifacts: MemoryArtifact[]; virtualTime: string | null }): Promise<string[]> | string[];
  onClose?(): Promise<void> | void;
}

export interface MemoryBackendHostOptions {
  sessionTtlMs?: number | null;
  maxActiveSessions?: number;
  maxRequestBytes?: number;
}

export class MemoryBackendHost {
  private readonly runs = new Map<
    string,
    { inst: MIBMemoryBackend; touchedAt: number; replies: Map<string, { status: number; envelope: ProtocolEnvelope }> }
  >();
  private readonly pending = new Map<string, Promise<{ status: number; envelope: ProtocolEnvelope }>>();
  private readonly ttlMs: number | null;
  private readonly maxSessions: number;
  public readonly protocol: "mib-memory-backend/0.1" | "mib-memory-backend/0.2";
  public readonly mibVersion: "0.1" | "0.2";
  public readonly prefix: "/mib-memory/v0.1" | "/mib-memory/v0.2";

  constructor(private readonly factory: () => MIBMemoryBackend, opts?: MemoryBackendHostOptions) {
    this.ttlMs = opts?.sessionTtlMs === undefined ? DEFAULT_SESSION_TTL_MS : opts.sessionTtlMs;
    this.maxSessions = opts?.maxActiveSessions ?? DEFAULT_MAX_ACTIVE_SESSIONS;
    const desc = factory().describe();
    this.protocol = desc.protocol;
    this.mibVersion = this.protocol === "mib-memory-backend/0.2" ? "0.2" : "0.1";
    this.prefix = this.protocol === "mib-memory-backend/0.2" ? "/mib-memory/v0.2" : "/mib-memory/v0.1";
  }

  private evictExpired(): void {
    if (this.ttlMs === null) return;
    const now = performance.now();
    for (const [rid, entry] of this.runs.entries()) {
      if (!this.pending.has(rid) && now - entry.touchedAt > this.ttlMs) {
        this.runs.delete(rid);
        void Promise.resolve(entry.inst.onClose?.()).catch(() => undefined);
      }
    }
  }

  async dispatch(env: ProtocolEnvelope, expectedOp?: string): Promise<{ status: number; envelope: ProtocolEnvelope }> {
    this.evictExpired();
    const op = String(env?.operation ?? "");
    if (op === "describe" && (!expectedOp || expectedOp === "describe")) {
      if (env.protocol && env.protocol !== this.protocol) {
        return {
          status: 400,
          envelope: {
            mib: this.mibVersion,
            protocol: this.protocol,
            status: "error",
            error: { code: "protocol_mismatch", message: "backend protocol mismatch" },
          },
        };
      }
      return {
        status: 200,
        envelope: {
          mib: this.mibVersion,
          protocol: this.protocol,
          run_id: env.run_id,
          request_id: env.request_id,
          status: "ok",
          body: this.factory().describe() as unknown as Record<string, unknown>,
        },
      };
    }

    const rid = String(env?.run_id ?? "");
    const base = {
      mib: (env?.mib ?? this.mibVersion) as "0.1" | "0.2",
      protocol: env?.protocol ?? this.protocol,
      run_id: rid,
      request_id: env?.request_id ?? "",
    };
    if (
      !env ||
      typeof env !== "object" ||
      (expectedOp && op !== expectedOp) ||
      env.mib !== this.mibVersion ||
      env.protocol !== this.protocol ||
      !op ||
      !rid
    ) {
      return {
        status: 400,
        envelope: { ...base, status: "error", error: { code: "invalid_request", message: "operation, protocol, or run_id mismatch" } },
      };
    }

    const cacheKey = JSON.stringify([op, base.request_id]);
    const perform = async (): Promise<{ status: number; envelope: ProtocolEnvelope }> => {
      const existing = this.runs.get(rid);
      const cached = base.request_id ? existing?.replies.get(cacheKey) : undefined;
      if (existing && cached) {
        existing.touchedAt = performance.now();
        return cached;
      }
      const res = await this.dispatchOnce(env, op, rid, base);
      const current = this.runs.get(rid);
      if (current) {
        current.touchedAt = performance.now();
        if (base.request_id && res.envelope.status === "ok" && op !== "close") {
          current.replies.set(cacheKey, res);
        }
      }
      return res;
    };

    const next = (this.pending.get(rid) ?? Promise.resolve({ status: 200, envelope: base as ProtocolEnvelope })).then(perform);
    this.pending.set(rid, next);
    try {
      return await next;
    } finally {
      if (this.pending.get(rid) === next) this.pending.delete(rid);
    }
  }

  private async dispatchOnce(
    env: ProtocolEnvelope,
    op: string,
    rid: string,
    base: { mib: "0.1" | "0.2"; protocol: string; run_id: string; request_id: string }
  ): Promise<{ status: number; envelope: ProtocolEnvelope }> {
    let inst: MIBMemoryBackend;
    if (op === "reset") {
      if (this.runs.has(rid)) {
        return {
          status: 400,
          envelope: { ...base, status: "error", error: { code: "duplicate_run_id", message: `run_id already active: ${rid}` } },
        };
      }
      if (this.runs.size >= this.maxSessions) {
        return {
          status: 503,
          envelope: { ...base, status: "error", error: { code: "capacity_exceeded", message: "maxActiveSessions reached", retryable: true } },
        };
      }
      inst = this.factory();
      this.runs.set(rid, { inst, touchedAt: performance.now(), replies: new Map() });
    } else {
      const entry = this.runs.get(rid);
      if (!entry) {
        if (op === "close") {
          const costs = this.factory().costSummary();
          return {
            status: 200,
            envelope: { ...base, status: "ok", body: { accepted: true, closed: true, cost_scope: "cumulative_run", costs } },
          };
        }
        return {
          status: 400,
          envelope: { ...base, status: "error", error: { code: "unknown_run_id", message: `unknown run_id: ${rid}` } },
        };
      }
      entry.touchedAt = performance.now();
      inst = entry.inst;
    }

    const body = (env.body ?? {}) as Record<string, unknown>;
    const vtime = (env.virtual_time ?? null) as string | null;
    const desc = inst.describe();

    try {
      const out: Record<string, unknown> = { accepted: true, cost_scope: "cumulative_run" };
      if (op === "reset") {
        await inst.onReset({ seed: (body.seed as string | number | null) ?? null, virtualTime: vtime });
      } else if (op === "observe") {
        const cands = await inst.onObserve({ observation: (body.observation as Record<string, unknown>) ?? {}, virtualTime: vtime });
        if (this.protocol === "mib-memory-backend/0.2" && desc.capabilities.attention && cands) {
          out.attention_candidates = cands;
        }
      } else if (op === "retrieve") {
        const limitChars = Number(body.limit_chars ?? 32768);
        const limitTokens = body.limit_tokens !== undefined && body.limit_tokens !== null ? Number(body.limit_tokens) : null;
        const tokenizer = String(body.tokenizer ?? DEFAULT_TOKENIZER);
        const r = await inst.onRetrieve({
          query: String(body.query ?? ""),
          limitChars,
          limitTokens,
          tokenizer,
          virtualTime: vtime,
        });
        const clipped = clipItemsToBudget(r.items, { limitChars, limitTokens, tokenizer });
        out.items = clipped.items;
        out.truncated = Boolean(r.truncated || clipped.truncated);
      } else if (op === "attention") {
        out.candidates = (await inst.onAttention?.({ virtualTime: vtime, observation: (body.observation as Record<string, unknown> | null) ?? null })) ?? [];
      } else if (op === "expand") {
        const limitChars = Number(body.limit_chars ?? 32768);
        const limitTokens = body.limit_tokens !== undefined && body.limit_tokens !== null ? Number(body.limit_tokens) : null;
        const tokenizer = String(body.tokenizer ?? DEFAULT_TOKENIZER);
        const r = (await inst.onExpand?.({
          itemIds: (body.item_ids as string[]) ?? [],
          limitChars,
          limitTokens,
          tokenizer,
          virtualTime: vtime,
        })) ?? { items: [], truncated: false };
        const clipped = clipItemsToBudget(r.items, { limitChars, limitTokens, tokenizer });
        out.items = clipped.items;
        out.truncated = Boolean(r.truncated || clipped.truncated);
      } else if (op === "maintain") {
        await inst.onMaintain?.({ budget: (body.budget as string | null) ?? null, virtualTime: vtime });
      } else if (op === "session_boundary") {
        await inst.onSessionBoundary?.({ virtualTime: vtime });
      } else if (op === "export_state") {
        if (!inst.onExportState) throw new Error("export_state not implemented");
        out.state = await inst.onExportState({ virtualTime: vtime });
      } else if (op === "restore") {
        if (!inst.onRestore) throw new Error("restore not implemented");
        await inst.onRestore({ state: String(body.state ?? ""), virtualTime: vtime });
      } else if (op === "export_artifacts") {
        if (!inst.onExportArtifacts) throw new Error("export_artifacts not implemented");
        if ((body.scope ?? "all") !== "all") throw new Error(`unsupported export_artifacts scope: ${JSON.stringify(body.scope)}`);
        out.artifacts = await inst.onExportArtifacts({ virtualTime: vtime });
      } else if (op === "inject_artifacts") {
        if (!inst.onInjectArtifacts) throw new Error("inject_artifacts not implemented");
        out.artifact_ids = await inst.onInjectArtifacts({
          artifacts: (body.artifacts as MemoryArtifact[]) ?? [],
          virtualTime: vtime,
        });
      } else if (op === "close") {
        await inst.onClose?.();
        this.runs.delete(rid);
        out.closed = true;
      } else {
        return {
          status: 404,
          envelope: { ...base, status: "error", error: { code: "unknown_operation", message: `unsupported operation: ${op}` } },
        };
      }
      const costs = inst.costSummary();
      out.costs = costs;
      if (op === "retrieve" || op === "expand") out.accounting_complete = costs.accounting_complete;
      return { status: 200, envelope: { ...base, status: "ok", body: out } };
    } catch (err) {
      if (op === "reset") this.runs.delete(rid);
      return {
        status: 500,
        envelope: { ...base, status: "error", error: { code: "backend_error", message: String(err) } },
      };
    }
  }
}

export function serveMemoryBackendHttp(
  factory: () => MIBMemoryBackend,
  opts?: MemoryBackendHostOptions & { host?: string; port?: number }
): HttpServer {
  const host = new MemoryBackendHost(factory, opts);
  const maxBytes = opts?.maxRequestBytes ?? DEFAULT_MAX_REQUEST_BYTES;

  const server = http.createServer(async (req, res) => {
    const writeJson = (status: number, payload: unknown) => {
      const data = Buffer.from(JSON.stringify(payload), "utf8");
      res.writeHead(status, { "Content-Type": "application/json", "Content-Length": String(data.length) });
      res.end(data);
    };

    const path = (req.url ?? "").split("?")[0].replace(/\/+$/, "");
    if (req.method === "GET") {
      if (path !== `${host.prefix}/describe`) {
        writeJson(404, { error: "not_found" });
        return;
      }
      const out = await host.dispatch({ mib: host.mibVersion, protocol: host.protocol, operation: "describe", body: {} }, "describe");
      writeJson(out.status, out.envelope);
      return;
    }

    if (req.method !== "POST") {
      writeJson(405, { error: "method_not_allowed" });
      return;
    }

    const declaredLen = Number(req.headers["content-length"] ?? "0");
    if (!Number.isFinite(declaredLen) || declaredLen < 0) {
      writeJson(400, { status: "error", error: { code: "invalid_request", message: "invalid Content-Length" } });
      return;
    }
    if (declaredLen > maxBytes) {
      writeJson(413, { status: "error", error: { code: "payload_too_large", message: "request body too large" } });
      return;
    }

    const chunks: Buffer[] = [];
    let total = 0;
    for await (const chunk of req) {
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      total += buf.length;
      if (total > maxBytes) {
        writeJson(413, { status: "error", error: { code: "payload_too_large", message: "request body too large" } });
        return;
      }
      chunks.push(buf);
    }

    let env: ProtocolEnvelope;
    try {
      env = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}") as ProtocolEnvelope;
    } catch (err) {
      writeJson(400, { status: "error", error: { code: "invalid_request", message: String(err) } });
      return;
    }

    const op = path.split("/").pop() ?? "";
    if (path !== `${host.prefix}/${op}`) {
      writeJson(404, { status: "error", error: { code: "not_found", message: "unknown backend route" } });
      return;
    }
    const result = await host.dispatch(env, op);
    writeJson(result.status, result.envelope);
  });

  server.listen(opts?.port ?? 8090, opts?.host ?? "127.0.0.1");
  return server;
}

export function serveMemoryBackendStdio(factory: () => MIBMemoryBackend, opts?: MemoryBackendHostOptions): void {
  const host = new MemoryBackendHost(factory, opts);
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  rl.on("line", async (line) => {
    const trimmed = line.trim();
    if (!trimmed) return;
    let resp: ProtocolEnvelope;
    try {
      const parsed = JSON.parse(trimmed) as ProtocolEnvelope;
      resp = (await host.dispatch(parsed)).envelope;
    } catch (err) {
      resp = {
        mib: host.mibVersion,
        protocol: host.protocol,
        status: "error",
        error: { code: "invalid_request", message: String(err) },
      };
    }
    process.stdout.write(JSON.stringify(resp) + "\n");
  });
}
