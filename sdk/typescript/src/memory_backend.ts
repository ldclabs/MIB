import http from "node:http";
import {
  DEFAULT_MAX_ACTIVE_SESSIONS,
  DEFAULT_MAX_REQUEST_BYTES,
  DEFAULT_SESSION_TTL_MS,
} from "./agent.js";
import type { CostSummary, MemoryBackendDescriptor, MemoryItem, ProtocolEnvelope } from "./types.js";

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
  onClose?(): Promise<void> | void;
}

export function serveMemoryBackendHttp(
  factory: () => MIBMemoryBackend,
  opts?: {
    host?: string;
    port?: number;
    sessionTtlMs?: number | null;
    maxActiveSessions?: number;
    maxRequestBytes?: number;
  }
): http.Server {
  const runs = new Map<string, { inst: MIBMemoryBackend; touchedAt: number }>();
  const ttlMs = opts?.sessionTtlMs === undefined ? DEFAULT_SESSION_TTL_MS : opts.sessionTtlMs;
  const maxSessions = opts?.maxActiveSessions ?? DEFAULT_MAX_ACTIVE_SESSIONS;
  const maxBytes = opts?.maxRequestBytes ?? DEFAULT_MAX_REQUEST_BYTES;
  const descTemplate = factory().describe();
  const proto = descTemplate.protocol;
  const mibVer = proto === "mib-memory-backend/0.2" ? "0.2" : "0.1";
  const prefix = proto === "mib-memory-backend/0.2" ? "/mib-memory/v0.2" : "/mib-memory/v0.1";

  const evictExpired = () => {
    if (ttlMs === null) return;
    const now = performance.now();
    for (const [rid, entry] of runs.entries()) {
      if (now - entry.touchedAt > ttlMs) {
        runs.delete(rid);
        void Promise.resolve(entry.inst.onClose?.()).catch(() => undefined);
      }
    }
  };

  const server = http.createServer(async (req, res) => {
    const writeJson = (status: number, payload: unknown) => {
      const data = Buffer.from(JSON.stringify(payload), "utf8");
      res.writeHead(status, { "Content-Type": "application/json", "Content-Length": String(data.length) });
      res.end(data);
    };

    const path = (req.url ?? "").replace(/\/+$/, "");
    if (req.method === "GET") {
      if (path !== `${prefix}/describe`) {
        writeJson(404, { error: "not_found" });
        return;
      }
      writeJson(200, { mib: mibVer, protocol: proto, status: "ok", body: factory().describe() });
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
    if (!env || typeof env !== "object" || path !== `${prefix}/${op}` || env.mib !== mibVer || env.protocol !== proto) {
      writeJson(400, { error: "invalid_request" });
      return;
    }
    const rid = String(env.run_id ?? "");
    const base = { mib: env.mib ?? mibVer, protocol: env.protocol ?? proto, run_id: rid, request_id: env.request_id ?? "" };
    if (env.operation !== op || !rid) {
      writeJson(400, { ...base, status: "error", error: { code: "invalid_request", message: "operation or run_id mismatch" } });
      return;
    }

    evictExpired();
    let inst: MIBMemoryBackend;
    if (op === "reset") {
      if (runs.has(rid)) {
        writeJson(400, { ...base, status: "error", error: { code: "duplicate_run_id", message: `run_id already active: ${rid}` } });
        return;
      }
      if (runs.size >= maxSessions) {
        writeJson(503, { ...base, status: "error", error: { code: "capacity_exceeded", message: "maxActiveSessions reached" } });
        return;
      }
      inst = factory();
      runs.set(rid, { inst, touchedAt: performance.now() });
    } else {
      const entry = runs.get(rid);
      if (!entry) {
        writeJson(400, { ...base, status: "error", error: { code: "unknown_run_id", message: `unknown run_id: ${rid}` } });
        return;
      }
      entry.touchedAt = performance.now();
      inst = entry.inst;
    }

    const body = (env.body ?? {}) as Record<string, unknown>;
    const vtime = (env.virtual_time ?? null) as string | null;
    try {
      const out: Record<string, unknown> = { accepted: true, cost_scope: "cumulative_run" };
      if (op === "reset") {
        await inst.onReset({ seed: (body.seed as string | number | null) ?? null, virtualTime: vtime });
      } else if (op === "observe") {
        const cands = await inst.onObserve({ observation: (body.observation as Record<string, unknown>) ?? {}, virtualTime: vtime });
        if (proto === "mib-memory-backend/0.2" && descTemplate.capabilities.attention && cands) out.attention_candidates = cands;
      } else if (op === "retrieve") {
        const r = await inst.onRetrieve({
          query: String(body.query ?? ""),
          limitChars: Number(body.limit_chars ?? 32768),
          limitTokens: body.limit_tokens !== undefined ? Number(body.limit_tokens) : null,
          tokenizer: String(body.tokenizer ?? "o200k_base"),
          virtualTime: vtime,
        });
        out.items = r.items;
        out.truncated = Boolean(r.truncated);
      } else if (op === "attention") {
        out.candidates = (await inst.onAttention?.({ virtualTime: vtime, observation: (body.observation as Record<string, unknown> | null) ?? null })) ?? [];
      } else if (op === "expand") {
        const r = (await inst.onExpand?.({
          itemIds: (body.item_ids as string[]) ?? [],
          limitChars: Number(body.limit_chars ?? 32768),
          limitTokens: body.limit_tokens !== undefined ? Number(body.limit_tokens) : null,
          tokenizer: String(body.tokenizer ?? "o200k_base"),
          virtualTime: vtime,
        })) ?? { items: [], truncated: false };
        out.items = r.items;
        out.truncated = Boolean(r.truncated);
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
      } else if (op === "close") {
        await inst.onClose?.();
        runs.delete(rid);
        out.closed = true;
      } else {
        writeJson(404, { ...base, status: "error", error: { code: "unknown_operation", message: `unsupported operation: ${op}` } });
        return;
      }
      const costs = inst.costSummary();
      out.costs = costs;
      if (op === "retrieve" || op === "expand") out.accounting_complete = costs.accounting_complete;
      writeJson(200, { ...base, status: "ok", body: out });
    } catch (err) {
      if (op === "reset") runs.delete(rid);
      writeJson(500, { ...base, status: "error", error: { code: "backend_error", message: String(err) } });
    }
  });

  server.listen(opts?.port ?? 8090, opts?.host ?? "127.0.0.1");
  return server;
}
