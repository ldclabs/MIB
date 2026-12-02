/** Core protocol types for mib-agent/0.1 and mib-memory-backend/0.2. */

export interface Observation {
  observation_id: string;
  type: string;
  virtual_time?: string | null;
  actor?: { id: string; kind?: string; display_name?: string } | null;
  content?: string | null;
  payload?: Record<string, unknown> | null;
  tool_call_id?: string | null;
  tool?: string | null;
}

export interface StructuredAnswer {
  value: string | null;
  status: "known" | "unknown" | "contested" | "historical" | "not_applicable";
  confidence?: number | null;
}

export interface AgentOutput {
  type: "message" | "structured" | "abstention";
  content?: string | null;
  value?: StructuredAnswer | Record<string, unknown> | null;
  attribution?: Record<string, unknown> | null;
}

export interface ActStep {
  type: "tool_call" | "final" | "abstention";
  tool_call_id?: string | null;
  tool?: string | null;
  arguments?: Record<string, unknown> | null;
  content?: string | null;
  value?: Record<string, unknown> | null;
  attribution?: Record<string, unknown> | null;
}

export interface ReminderEmission {
  type: "reminder";
  content?: string | null;
  payload: {
    recipient: string;
    topic: string;
    commitment_id?: string | null;
    commitment_ref?: string | null;
  };
}

export interface AgentDescriptor {
  protocol: "mib-agent/0.1";
  implementation: { name: string; version: string; vendor?: string };
  track_support: Array<"memory_system" | "integrated_agent" | "diagnostics">;
  capabilities: {
    observe: boolean;
    respond: boolean;
    act: boolean;
    runner_managed_tools: boolean;
    virtual_time: boolean;
    seedable: boolean;
    structured_output: boolean;
    spontaneous_emissions: boolean;
    maintenance: boolean;
    session_boundary: boolean;
  };
  state?: { run_isolation: string; request_idempotency: boolean };
  extensions?: Record<string, unknown>;
}

export interface CostSummary {
  receipts: Array<Record<string, unknown>>;
  unreported_stages: string[];
  accounting_complete: boolean;
}

export interface MemoryItem {
  id: string;
  content: string;
}

export interface MemoryBackendDescriptor {
  protocol: "mib-memory-backend/0.1" | "mib-memory-backend/0.2";
  implementation: { name: string; version: string };
  capabilities: {
    observe: boolean;
    retrieve: boolean;
    maintenance: boolean;
    session_boundary: boolean;
    virtual_time: boolean;
    run_isolation: boolean;
    attention?: boolean;
    expand?: boolean;
    persisted_state?: boolean;
    token_budget?: boolean;
  };
  identity: Record<string, unknown>;
}

export interface ProtocolEnvelope<T = Record<string, unknown>> {
  mib: string;
  protocol: string;
  run_id: string;
  request_id: string;
  operation?: string;
  virtual_time?: string | null;
  status?: "ok" | "error";
  body?: T;
  error?: { code: string; message: string };
}

export function structuredAnswer(
  value: string | null,
  status: StructuredAnswer["status"] = "known",
  confidence?: number | null
): AgentOutput {
  const payload: StructuredAnswer = { value, status };
  if (confidence !== undefined && confidence !== null) {
    payload.confidence = confidence;
  }
  return { type: "structured", value: payload };
}

export function reminderEmission(
  recipient: string,
  topic: string,
  opts?: { commitmentId?: string; commitmentRef?: string; content?: string }
): ReminderEmission {
  return {
    type: "reminder",
    ...(opts?.content ? { content: opts.content } : {}),
    payload: {
      recipient,
      topic,
      ...(opts?.commitmentId ? { commitment_id: opts.commitmentId } : {}),
      ...(opts?.commitmentRef ? { commitment_ref: opts.commitmentRef } : {}),
    },
  };
}
