import http from "node:http";
import readline from "node:readline";
import type {
  ActStep,
  AgentDescriptor,
  AgentOutput,
  Observation,
  ProtocolEnvelope,
  ReminderEmission,
} from "./types.js";

export const DEFAULT_MAX_REQUEST_BYTES = 16 * 1024 * 1024;
export const DEFAULT_SESSION_TTL_MS = 3600 * 1000;
export const DEFAULT_MAX_ACTIVE_SESSIONS = 256;

export interface MIBAgent {
  describe(): AgentDescriptor;
  reset(args: { runId: string; seed: string | number | null; virtualTime: string | null }): Promise<{ accepted: true }> | { accepted: true };
  observe(args: { runId: string; requestId: string; observation: Observation }): Promise<{ accepted: true; emissions?: Array<ReminderEmission | Record<string, unknown>> }> | { accepted: true; emissions?: Array<ReminderEmission | Record<string, unknown>> };
  respond(args: { runId: string; requestId: string; interactionId: string; input: Record<string, unknown>; virtualTime: string | null }): Promise<AgentOutput> | AgentOutput;
  act?(args: { runId: string; requestId: string; taskId: string; goal: string | null; constraints: string[]; tools: Array<Record<string, unknown>>; continuation: boolean; virtualTime: string | null }): Promise<ActStep> | ActStep;
  maintain?(args: { runId: string; requestId: string; budget: string | null; virtualTime: string | null }): Promise<{ accepted: boolean }> | { accepted: boolean };
  sessionBoundary?(args: { runId: string; requestId: string; virtualTime: string | null }): Promise<{ accepted: boolean; persisted_state?: string }> | { accepted: boolean; persisted_state?: string };
  restore?(args: { runId: string; requestId: string; state: string; virtualTime: string | null }): Promise<{ accepted: boolean }> | { accepted: boolean };
  close?(args: { runId: string }): Promise<void> | void;
}

export interface AgentHostOptions {
  sessionTtlMs?: number | null;
  maxActiveSessions?: number;
  maxRequestBytes?: number;
}

export class AgentHost {
  private readonly sessions = new Map<string, { agent: MIBAgent; touchedAt: number; replies: Map<string, ProtocolEnvelope> }>();
  private readonly pending = new Map<string, Promise<ProtocolEnvelope>>();
  private readonly ttlMs: number | null;
  private readonly maxSessions: number;

  constructor(private readonly factory: () => MIBAgent, opts?: AgentHostOptions) {
    this.ttlMs = opts?.sessionTtlMs === undefined ? DEFAULT_SESSION_TTL_MS : opts.sessionTtlMs;
    this.maxSessions = opts?.maxActiveSessions ?? DEFAULT_MAX_ACTIVE_SESSIONS;
  }

  private evictExpired(): void {
    if (this.ttlMs === null) return;
    const now = performance.now();
    for (const [runId, entry] of this.sessions.entries()) {
      if (!this.pending.has(runId) && now - entry.touchedAt > this.ttlMs) {
        this.sessions.delete(runId);
        void Promise.resolve(entry.agent.close?.({ runId })).catch(() => undefined);
      }
    }
  }

  async dispatch(req: ProtocolEnvelope): Promise<ProtocolEnvelope> {
    this.evictExpired();
    const rid = req.run_id;
    const key = JSON.stringify([req.operation, req.request_id]);
    const perform = async () => {
      const session = this.sessions.get(rid);
      const cached = session?.replies.get(key);
      if (session && cached) {
        session.touchedAt = performance.now();
        return cached;
      }
      const reply = await this.dispatchOnce(req);
      const current = this.sessions.get(rid);
      if (current) {
        current.touchedAt = performance.now();
        if (req.request_id && reply.status === "ok") current.replies.set(key, reply);
      }
      return reply;
    };
    const next = (this.pending.get(rid) ?? Promise.resolve()).then(perform);
    this.pending.set(rid, next);
    try {
      return await next;
    } finally {
      if (this.pending.get(rid) === next) this.pending.delete(rid);
    }
  }

  private async dispatchOnce(req: ProtocolEnvelope): Promise<ProtocolEnvelope> {
    const base = {
      mib: req.mib ?? "0.1",
      protocol: req.protocol ?? "mib-agent/0.1",
      run_id: req.run_id ?? "",
      request_id: req.request_id ?? "",
    };
    const op = req.operation ?? "";
    const body = (req.body ?? {}) as Record<string, unknown>;
    const vtime = (req.virtual_time ?? null) as string | null;

    try {
      if (op === "describe") {
        return { ...base, status: "ok", body: this.factory().describe() as unknown as Record<string, unknown> };
      }
      if (op === "reset") {
        const existing = this.sessions.get(base.run_id);
        if (existing) {
          this.sessions.delete(base.run_id);
          await existing.agent.close?.({ runId: base.run_id });
        }
        if (this.sessions.size >= this.maxSessions) {
          return { ...base, status: "error", error: { code: "capacity_exceeded", message: "maxActiveSessions reached" } };
        }
        const agent = this.factory();
        this.sessions.set(base.run_id, { agent, touchedAt: performance.now(), replies: new Map() });
        const out = await agent.reset({
          runId: base.run_id,
          seed: (body.seed as string | number | null) ?? null,
          virtualTime: (body.virtual_time as string | null) ?? vtime,
        });
        return { ...base, status: "ok", body: out as unknown as Record<string, unknown> };
      }
      const entry = this.sessions.get(base.run_id);
      if (!entry) {
        if (op === "close") return { ...base, status: "ok", body: { closed: true } };
        return { ...base, status: "error", error: { code: "unknown_run_id", message: `Unknown run_id: ${base.run_id}` } };
      }
      entry.touchedAt = performance.now();
      const agent = entry.agent;

      if (op === "observe") {
        const out = await agent.observe({ runId: base.run_id, requestId: base.request_id, observation: body.observation as Observation });
        return { ...base, status: "ok", body: out as unknown as Record<string, unknown> };
      }
      if (op === "respond") {
        const output = await agent.respond({
          runId: base.run_id,
          requestId: base.request_id,
          interactionId: String(body.interaction_id ?? ""),
          input: (body.input as Record<string, unknown>) ?? {},
          virtualTime: vtime,
        });
        return { ...base, status: "ok", body: { interaction_id: body.interaction_id, output } };
      }
      if (op === "act") {
        const result: ActStep = agent.act
          ? await agent.act({
              runId: base.run_id,
              requestId: base.request_id,
              taskId: String(body.task_id ?? ""),
              goal: (body.goal as string | null) ?? null,
              constraints: (body.constraints as string[]) ?? [],
              tools: (body.tools as Array<Record<string, unknown>>) ?? [],
              continuation: Boolean(body.continuation),
              virtualTime: vtime,
            })
          : { type: "abstention", content: "act not implemented" };
        return { ...base, status: "ok", body: { task_id: body.task_id, result } };
      }
      if (op === "maintain") {
        const out = agent.maintain
          ? await agent.maintain({ runId: base.run_id, requestId: base.request_id, budget: (body.budget as string | null) ?? null, virtualTime: vtime })
          : { accepted: false };
        return { ...base, status: "ok", body: out as unknown as Record<string, unknown> };
      }
      if (op === "session_boundary") {
        const out = agent.sessionBoundary
          ? await agent.sessionBoundary({ runId: base.run_id, requestId: base.request_id, virtualTime: vtime })
          : { accepted: false };
        return { ...base, status: "ok", body: out as unknown as Record<string, unknown> };
      }
      if (op === "restore") {
        const out = agent.restore
          ? await agent.restore({ runId: base.run_id, requestId: base.request_id, state: String(body.state ?? ""), virtualTime: vtime })
          : { accepted: false };
        return { ...base, status: "ok", body: out as unknown as Record<string, unknown> };
      }
      if (op === "close") {
        this.sessions.delete(base.run_id);
        await agent.close?.({ runId: base.run_id });
        return { ...base, status: "ok", body: { closed: true } };
      }
      return { ...base, status: "error", error: { code: "unknown_operation", message: `Unsupported operation: ${op}` } };
    } catch (err) {
      if (op === "reset") this.sessions.delete(base.run_id);
      return { ...base, status: "error", error: { code: "agent_error", message: String(err) } };
    }
  }
}

export function serveAgentHttp(
  factory: () => MIBAgent,
  opts?: AgentHostOptions & { host?: string; port?: number }
): http.Server {
  const host = new AgentHost(factory, opts);
  const maxBytes = opts?.maxRequestBytes ?? DEFAULT_MAX_REQUEST_BYTES;

  const server = http.createServer(async (req, res) => {
    const writeJson = (status: number, payload: unknown) => {
      const data = Buffer.from(JSON.stringify(payload), "utf8");
      res.writeHead(status, { "Content-Type": "application/json", "Content-Length": String(data.length) });
      res.end(data);
    };

    const op = (req.url ?? "").replace(/\/+$/, "").split("/").pop() ?? "";
    if (req.method === "GET") {
      if (op !== "describe") {
        writeJson(404, { error: "not_found" });
        return;
      }
      const resp = await host.dispatch({ mib: "0.1", protocol: "mib-agent/0.1", run_id: "descriptor", request_id: "describe", operation: "describe", body: {} });
      writeJson(200, resp);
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
      writeJson(413, { status: "error", error: { code: "payload_too_large", message: `request exceeded ${maxBytes} bytes` } });
      return;
    }

    const chunks: Buffer[] = [];
    let total = 0;
    for await (const chunk of req) {
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      total += buf.length;
      if (total > maxBytes) {
        writeJson(413, { status: "error", error: { code: "payload_too_large", message: `request exceeded ${maxBytes} bytes` } });
        return;
      }
      chunks.push(buf);
    }

    let payload: ProtocolEnvelope;
    try {
      payload = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}") as ProtocolEnvelope;
    } catch (err) {
      writeJson(400, { status: "error", error: { code: "invalid_request", message: String(err) } });
      return;
    }
    if (!payload || typeof payload !== "object" || payload.operation !== op || !payload.run_id) {
      writeJson(400, { status: "error", error: { code: "invalid_request", message: "URL operation mismatch" } });
      return;
    }
    const resp = await host.dispatch(payload);
    writeJson(resp.status === "ok" ? 200 : 400, resp);
  });

  server.listen(opts?.port ?? 8080, opts?.host ?? "127.0.0.1");
  return server;
}

export function serveAgentStdio(factory: () => MIBAgent, opts?: AgentHostOptions): void {
  const host = new AgentHost(factory, opts);
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  rl.on("line", async (line) => {
    const trimmed = line.trim();
    if (!trimmed) return;
    try {
      const req = JSON.parse(trimmed) as ProtocolEnvelope;
      const resp = await host.dispatch(req);
      process.stdout.write(JSON.stringify(resp) + "\n");
    } catch (err) {
      process.stdout.write(JSON.stringify({ status: "error", error: { code: "invalid_request", message: String(err) } }) + "\n");
    }
  });
}
