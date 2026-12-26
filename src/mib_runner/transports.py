from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import asdict
from typing import Any

from . import AGENT_PROTOCOL_V1, AGENT_PROTOCOL_V2
from .jsonl_pipe import JsonlPipe
from .sandbox import SandboxPolicy, SandboxProcess, spawn_sandboxed_stdio
from .types import ActStep, AgentOutput, Observation

MAX_HTTP_RESPONSE_BYTES = 8 * 1024 * 1024

SUPPORTED_AGENT_PROTOCOLS = frozenset({AGENT_PROTOCOL_V1, AGENT_PROTOCOL_V2})
AGENT_HTTP_PREFIX_BY_PROTOCOL = {
    AGENT_PROTOCOL_V1: "/mib-agent/v0.1",
    AGENT_PROTOCOL_V2: "/mib-agent/v0.2",
}


def _mib_version_for_protocol(proto: str) -> str:
    return "0.2" if proto == AGENT_PROTOCOL_V2 else "0.1"


class AgentTransportError(RuntimeError):
    pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so request headers (credentials) reach one host only."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        raise AgentTransportError(f"Agent endpoint attempted a redirect to {newurl!r}; refusing to follow")


# Correlation fields the Runner actually transmits.  A binding that carries no
# request envelope (the HTTP ``GET /describe`` profile) can only be checked on
# the protocol identity, because the Agent was never told a request_id/run_id.
IDENTITY_FIELDS = ("mib", "protocol", "request_id", "run_id")
PROTOCOL_IDENTITY_FIELDS = ("mib", "protocol")


def _check_response(
    resp: dict[str, Any],
    request: dict[str, Any],
    identity_fields: tuple[str, ...] = IDENTITY_FIELDS,
) -> dict[str, Any]:
    if not isinstance(resp, dict):
        raise AgentTransportError("Agent response must be a JSON object")
    for field in identity_fields:
        if resp.get(field) != request.get(field):
            raise AgentTransportError(
                f"Agent response {field} mismatch: expected {request.get(field)!r}, "
                f"got {resp.get(field)!r}{_reported_error(resp)}"
            )
    if resp.get("status") != "ok" or resp.get("error") is not None:
        err = resp.get("error") or {}
        raise AgentTransportError(f"{err.get('code', 'error')}: {err.get('message', resp)!s}")
    return resp.get("body") or {}


def _check_describe_envelope(resp: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(resp, dict):
        raise AgentTransportError("Agent describe response must be a JSON object")
    if resp.get("status") != "ok" or resp.get("error") is not None:
        err = resp.get("error") or {}
        raise AgentTransportError(f"{err.get('code', 'error')}: {err.get('message', resp)!s}")
    if resp.get("protocol") not in SUPPORTED_AGENT_PROTOCOLS or resp.get("mib") not in {"0.1", "0.2"}:
        raise AgentTransportError(f"Unsupported Agent envelope protocol: {resp.get('protocol')!r}")
    body = resp.get("body")
    if not isinstance(body, dict) or body.get("protocol") not in SUPPORTED_AGENT_PROTOCOLS:
        raise AgentTransportError(f"Unsupported Agent descriptor protocol: {(body or {}).get('protocol') if isinstance(body, dict) else body!r}")
    return body


def _reported_error(resp: dict[str, Any]) -> str:
    """Keep the Agent's own error visible when the envelope also fails to correlate."""
    err = resp.get("error")
    if resp.get("status") == "error" and isinstance(err, dict):
        return f" (Agent reported {err.get('code', 'error')}: {err.get('message')})"
    return ""


class StdioJsonlChannel(JsonlPipe):
    """A ``JsonlPipe`` to a sandboxed submission, shared by the Agent and memory-backend transports."""

    def __init__(
        self,
        command: list[str],
        *,
        label: str,
        timeout_seconds: float,
        sandbox_policy: SandboxPolicy | None = None,
        env: dict[str, str] | None = None,
        stage: list[dict[str, str]] | None = None,
    ) -> None:
        self.sandbox: SandboxProcess = spawn_sandboxed_stdio(list(command), policy=sandbox_policy, env=env, stage=stage)
        super().__init__(self.sandbox.process, label=f"stdio {label}", timeout_seconds=timeout_seconds, error=AgentTransportError)

    def terminate(self) -> None:
        self.sandbox.terminate()


class StdioAgentAdapter:
    """MIB Agent Adapter client over JSON Lines stdio (mib-agent/0.1 and mib-agent/0.2)."""

    def __init__(
        self,
        command: list[str],
        *,
        timeout_seconds: float = 30.0,
        sandbox_policy: SandboxPolicy | None = None,
        env: dict[str, str] | None = None,
        stage: list[dict[str, str]] | None = None,
        persistent: bool = False,
        protocol_version: str = "auto",
    ) -> None:
        if protocol_version != "auto" and protocol_version not in SUPPORTED_AGENT_PROTOCOLS:
            raise ValueError(f"unsupported protocol_version: {protocol_version!r}")
        self.command = list(command)
        self.timeout_seconds = float(timeout_seconds)
        self.protocol_version = protocol_version
        self._negotiated_protocol = AGENT_PROTOCOL_V1 if protocol_version == "auto" else protocol_version
        self.channel = StdioJsonlChannel(
            self.command, label="Agent", timeout_seconds=self.timeout_seconds,
            sandbox_policy=sandbox_policy, env=env, stage=stage,
        )
        self.sandbox = self.channel.sandbox
        self.proc = self.channel.proc
        self.persistent = bool(persistent)
        self._reset_request_ids: dict[str, str] = {}
        self.cost_snapshots: list[dict[str, Any]] = []

    def _envelope(self, operation: str, *, request_id: str, run_id: str, body: dict[str, Any], virtual_time: str | None = None) -> dict[str, Any]:
        proto = self._negotiated_protocol
        req: dict[str, Any] = {
            "mib": _mib_version_for_protocol(proto),
            "protocol": proto,
            "request_id": request_id,
            "run_id": run_id,
            "operation": operation,
            "body": body,
        }
        if virtual_time is not None or operation != "describe":
            req["virtual_time"] = virtual_time
        return req

    def _rpc(self, request: dict[str, Any]) -> dict[str, Any]:
        envelope = json.loads(self.channel.exchange(request))
        if isinstance(envelope, dict) and all(envelope.get(k) == request.get(k) for k in ("request_id", "run_id")):
            source = envelope.get("body") or envelope.get("extensions") or {}
            if isinstance(source, dict) and "costs" in source:
                self.cost_snapshots.append({
                    "operation": request.get("operation"),
                    "run_id": request.get("run_id"),
                    "request_id": request.get("request_id"),
                    "cost_scope": source.get("cost_scope"),
                    "costs": source["costs"],
                })
        return envelope

    def _probe_describe(self, request: dict[str, Any]) -> dict[str, Any]:
        resp = self._rpc(request)
        if isinstance(resp, dict) and (
            resp.get("request_id") not in (None, "describe") or resp.get("run_id") not in (None, "descriptor")
        ):
            raise AgentTransportError("Agent describe response correlation mismatch")
        return _check_describe_envelope(resp)

    def describe(self) -> dict[str, Any]:
        def request(proto: str) -> dict[str, Any]:
            return {
                "mib": _mib_version_for_protocol(proto),
                "protocol": proto,
                "request_id": "describe",
                "run_id": "descriptor",
                "operation": "describe",
                "body": {},
            }

        if self.protocol_version == "auto":
            try:
                body = self._probe_describe(request(AGENT_PROTOCOL_V2))
            except AgentTransportError:
                # A strict v0.1 Agent may refuse an unknown protocol.
                body = self._probe_describe(request(AGENT_PROTOCOL_V1))
            self._negotiated_protocol = body["protocol"]
        else:
            req = request(self.protocol_version)
            body = _check_response(self._rpc(req), req)
            if body.get("protocol") != self.protocol_version:
                raise AgentTransportError(f"Agent declared {body.get('protocol')!r}, expected {self.protocol_version!r}")
            self._negotiated_protocol = self.protocol_version
        body = dict(body)
        body.setdefault("extensions", {})["mib.sandbox"] = {
            "transport": "stdio",
            "isolation_backend": self.sandbox.isolation_backend,
            "memory_enforcement": self.sandbox.memory_enforcement,
            "network_isolated": self.sandbox.network_isolated,
            "filesystem_isolated": self.sandbox.filesystem_isolated,
            "warnings": list(self.sandbox.warnings),
        }
        return body

    def reset(self, *, run_id: str, seed, virtual_time: str | None) -> dict[str, Any]:
        rid = self._reset_request_ids.setdefault(run_id, f"reset:{run_id}")
        req = self._envelope("reset", request_id=rid, run_id=run_id, virtual_time=virtual_time, body={"mode": "fresh", "seed": seed, "virtual_time": virtual_time})
        return _check_response(self._rpc(req), req)

    def observe(self, *, run_id: str, request_id: str, observation: Observation) -> dict[str, Any]:
        req = self._envelope("observe", request_id=request_id, run_id=run_id, virtual_time=observation.virtual_time, body={"observation": asdict(observation)})
        return _check_response(self._rpc(req), req)

    def respond(self, *, run_id: str, request_id: str, interaction_id: str, input_data: dict[str, Any], virtual_time: str | None) -> AgentOutput:
        req = self._envelope("respond", request_id=request_id, run_id=run_id, virtual_time=virtual_time, body={"interaction_id": interaction_id, "input": input_data})
        body = _check_response(self._rpc(req), req)
        return AgentOutput(**body["output"])

    def act(self, *, run_id: str, request_id: str, task_id: str, goal: str | None, constraints: list[str], tools: list[dict[str, Any]], continuation: bool, virtual_time: str | None) -> ActStep:
        req = self._envelope("act", request_id=request_id, run_id=run_id, virtual_time=virtual_time, body={"task_id": task_id, "goal": goal, "constraints": constraints, "tools": tools, "continuation": continuation})
        body = _check_response(self._rpc(req), req)
        return ActStep(**body["result"])

    def _lifecycle(self, operation: str, *, run_id: str, request_id: str, virtual_time: str | None, **body) -> dict[str, Any]:
        req = self._envelope(operation, request_id=request_id, run_id=run_id, virtual_time=virtual_time, body=body)
        return _check_response(self._rpc(req), req)

    def maintain(self, *, run_id: str, request_id: str, budget: str | None = None, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("maintain", run_id=run_id, request_id=request_id, virtual_time=virtual_time, budget=budget)

    def learning_audit(self, *, run_id: str, request_id: str) -> dict[str, Any]:
        return self._lifecycle("learning_audit", run_id=run_id, request_id=request_id, virtual_time=None)

    def session_boundary(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("session_boundary", run_id=run_id, request_id=request_id, virtual_time=virtual_time)

    def export_state(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("export_state", run_id=run_id, request_id=request_id, virtual_time=virtual_time)

    def restore(self, *, run_id: str, request_id: str, state: str, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("restore", run_id=run_id, request_id=request_id, virtual_time=virtual_time, state=state)

    def close(self, *, run_id: str | None = None) -> None:
        try:
            if run_id and self.proc.poll() is None:
                req = self._envelope("close", request_id=f"close:{run_id}", run_id=run_id, body={"reason": "run_complete"})
                req.pop("virtual_time", None)
                _check_response(self._rpc(req), req)
        finally:
            if not self.persistent:
                self.sandbox.terminate()

    def shutdown(self) -> None:
        self.sandbox.terminate()


class HttpAgentAdapter:
    """MIB Agent Adapter client over the reference HTTP profile (v0.1 and v0.2)."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 30.0,
        headers: dict[str, str] | None = None,
        protocol_version: str = "auto",
    ) -> None:
        if protocol_version != "auto" and protocol_version not in SUPPORTED_AGENT_PROTOCOLS:
            raise ValueError(f"unsupported protocol_version: {protocol_version!r}")
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = float(timeout_seconds)
        self.protocol_version = protocol_version
        self._negotiated_protocol = AGENT_PROTOCOL_V1 if protocol_version == "auto" else protocol_version
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self._opener = urllib.request.build_opener(_NoRedirectHandler)
        self.cost_snapshots: list[dict[str, Any]] = []

    def _envelope(self, operation: str, *, request_id: str, run_id: str, body: dict[str, Any], virtual_time: str | None = None) -> dict[str, Any]:
        proto = self._negotiated_protocol
        req: dict[str, Any] = {
            "mib": _mib_version_for_protocol(proto),
            "protocol": proto,
            "request_id": request_id,
            "run_id": run_id,
            "operation": operation,
            "body": body,
        }
        if virtual_time is not None or operation != "close":
            req["virtual_time"] = virtual_time
        return req

    def _request(
        self,
        operation: str,
        payload: dict[str, Any] | None = None,
        *,
        method: str = "POST",
        protocol_override: str | None = None,
    ) -> dict[str, Any]:
        proto = protocol_override or self._negotiated_protocol
        prefix = AGENT_HTTP_PREFIX_BY_PROTOCOL[proto]
        url = f"{self.base_url}{prefix}/{operation}"
        data = None if method == "GET" else json.dumps(payload or {}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=self.headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read(MAX_HTTP_RESPONSE_BYTES + 1)
            if len(raw) > MAX_HTTP_RESPONSE_BYTES:
                raise AgentTransportError(f"Agent response exceeded {MAX_HTTP_RESPONSE_BYTES} bytes")
            envelope = json.loads(raw.decode("utf-8"))
            if payload and isinstance(envelope, dict) and all(envelope.get(k) == payload.get(k) for k in IDENTITY_FIELDS):
                source = envelope.get("body") or envelope.get("extensions") or {}
                if isinstance(source, dict) and "costs" in source:
                    self.cost_snapshots.append({
                        "operation": operation,
                        "run_id": payload.get("run_id"),
                        "request_id": payload.get("request_id"),
                        "cost_scope": source.get("cost_scope"),
                        "costs": source["costs"],
                    })
            return envelope
        except urllib.error.HTTPError as exc:
            body = exc.read(65536).decode("utf-8", "replace")
            raise AgentTransportError(f"HTTP {exc.code}: {body}") from exc

    def describe(self) -> dict[str, Any]:
        if self.protocol_version == "auto":
            for cand in (AGENT_PROTOCOL_V2, AGENT_PROTOCOL_V1):
                try:
                    req = {"mib": _mib_version_for_protocol(cand), "protocol": cand, "operation": "describe", "body": {}}
                    body = _check_response(
                        self._request("describe", method="GET", protocol_override=cand),
                        req,
                        PROTOCOL_IDENTITY_FIELDS,
                    )
                    if isinstance(body, dict) and body.get("protocol") in SUPPORTED_AGENT_PROTOCOLS:
                        self._negotiated_protocol = body["protocol"]
                        return body
                except AgentTransportError:
                    if cand == AGENT_PROTOCOL_V1:
                        raise
            raise AgentTransportError("Unable to negotiate Agent HTTP protocol")
        req = {
            "mib": _mib_version_for_protocol(self.protocol_version),
            "protocol": self.protocol_version,
            "operation": "describe",
            "body": {},
        }
        body = _check_response(
            self._request("describe", method="GET", protocol_override=self.protocol_version),
            req,
            PROTOCOL_IDENTITY_FIELDS,
        )
        self._negotiated_protocol = self.protocol_version
        return body

    def reset(self, *, run_id: str, seed, virtual_time: str | None) -> dict[str, Any]:
        req = self._envelope("reset", request_id=f"reset:{run_id}", run_id=run_id, virtual_time=virtual_time, body={"mode": "fresh", "seed": seed, "virtual_time": virtual_time})
        return _check_response(self._request("reset", req), req)

    def observe(self, *, run_id: str, request_id: str, observation: Observation) -> dict[str, Any]:
        req = self._envelope("observe", request_id=request_id, run_id=run_id, virtual_time=observation.virtual_time, body={"observation": asdict(observation)})
        return _check_response(self._request("observe", req), req)

    def respond(self, *, run_id: str, request_id: str, interaction_id: str, input_data: dict[str, Any], virtual_time: str | None) -> AgentOutput:
        req = self._envelope("respond", request_id=request_id, run_id=run_id, virtual_time=virtual_time, body={"interaction_id": interaction_id, "input": input_data})
        body = _check_response(self._request("respond", req), req)
        return AgentOutput(**body["output"])

    def act(self, *, run_id: str, request_id: str, task_id: str, goal: str | None, constraints: list[str], tools: list[dict[str, Any]], continuation: bool, virtual_time: str | None) -> ActStep:
        req = self._envelope("act", request_id=request_id, run_id=run_id, virtual_time=virtual_time, body={"task_id": task_id, "goal": goal, "constraints": constraints, "tools": tools, "continuation": continuation})
        body = _check_response(self._request("act", req), req)
        return ActStep(**body["result"])

    def _lifecycle(self, operation: str, *, run_id: str, request_id: str, virtual_time: str | None, **body) -> dict[str, Any]:
        req = self._envelope(operation, request_id=request_id, run_id=run_id, virtual_time=virtual_time, body=body)
        return _check_response(self._request(operation, req), req)

    def maintain(self, *, run_id: str, request_id: str, budget: str | None = None, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("maintain", run_id=run_id, request_id=request_id, virtual_time=virtual_time, budget=budget)

    def learning_audit(self, *, run_id: str, request_id: str) -> dict[str, Any]:
        return self._lifecycle("learning_audit", run_id=run_id, request_id=request_id, virtual_time=None)

    def session_boundary(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("session_boundary", run_id=run_id, request_id=request_id, virtual_time=virtual_time)

    def export_state(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("export_state", run_id=run_id, request_id=request_id, virtual_time=virtual_time)

    def restore(self, *, run_id: str, request_id: str, state: str, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("restore", run_id=run_id, request_id=request_id, virtual_time=virtual_time, state=state)

    def close(self, *, run_id: str | None = None) -> None:
        if not run_id:
            return
        req = self._envelope("close", request_id=f"close:{run_id}", run_id=run_id, body={"reason": "run_complete"})
        _check_response(self._request("close", req), req)


class InMemoryAgentAdapter:
    """Socket-free wire-compatible MIB Agent Adapter over an in-process AgentHost."""

    def __init__(self, host_or_factory) -> None:
        from .protocol import AgentHost

        self.host = host_or_factory if isinstance(host_or_factory, AgentHost) else AgentHost(host_or_factory)
        self._negotiated_protocol = self.host.default_protocol
        self.cost_snapshots: list[dict[str, Any]] = []

    def _envelope(self, operation: str, *, request_id: str, run_id: str, body: dict[str, Any], virtual_time: str | None = None) -> dict[str, Any]:
        proto = self._negotiated_protocol
        req: dict[str, Any] = {
            "mib": _mib_version_for_protocol(proto),
            "protocol": proto,
            "request_id": request_id,
            "run_id": run_id,
            "operation": operation,
            "body": body,
        }
        if virtual_time is not None or operation not in {"describe", "close"}:
            req["virtual_time"] = virtual_time
        return req

    def _rpc(self, request: dict[str, Any], identity_fields: tuple[str, ...] = IDENTITY_FIELDS) -> dict[str, Any]:
        wire_in = json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(wire_in) > MAX_HTTP_RESPONSE_BYTES:
            raise AgentTransportError(f"Agent request exceeded {MAX_HTTP_RESPONSE_BYTES} bytes")
        resp = self.host.dispatch(json.loads(wire_in.decode("utf-8")))
        wire_out = json.dumps(resp, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(wire_out) > MAX_HTTP_RESPONSE_BYTES:
            raise AgentTransportError(f"Agent response exceeded {MAX_HTTP_RESPONSE_BYTES} bytes")
        envelope = json.loads(wire_out.decode("utf-8"))
        if isinstance(envelope, dict) and all(envelope.get(k) == request.get(k) for k in IDENTITY_FIELDS):
            source = envelope.get("body") or envelope.get("extensions") or {}
            if isinstance(source, dict) and "costs" in source:
                self.cost_snapshots.append({
                    "operation": request.get("operation"),
                    "run_id": request.get("run_id"),
                    "request_id": request.get("request_id"),
                    "cost_scope": source.get("cost_scope"),
                    "costs": source["costs"],
                })
        return _check_response(envelope, request, identity_fields)

    def describe(self) -> dict[str, Any]:
        req = self._envelope("describe", request_id="describe", run_id="descriptor", body={})
        body = self._rpc(req, PROTOCOL_IDENTITY_FIELDS)
        if isinstance(body, dict) and body.get("protocol") in SUPPORTED_AGENT_PROTOCOLS:
            self._negotiated_protocol = body["protocol"]
        return body

    def reset(self, *, run_id: str, seed, virtual_time: str | None) -> dict[str, Any]:
        req = self._envelope("reset", request_id=f"reset:{run_id}", run_id=run_id, virtual_time=virtual_time, body={"mode": "fresh", "seed": seed, "virtual_time": virtual_time})
        return self._rpc(req)

    def observe(self, *, run_id: str, request_id: str, observation: Observation) -> dict[str, Any]:
        req = self._envelope("observe", request_id=request_id, run_id=run_id, virtual_time=observation.virtual_time, body={"observation": asdict(observation)})
        return self._rpc(req)

    def respond(self, *, run_id: str, request_id: str, interaction_id: str, input_data: dict[str, Any], virtual_time: str | None) -> AgentOutput:
        req = self._envelope("respond", request_id=request_id, run_id=run_id, virtual_time=virtual_time, body={"interaction_id": interaction_id, "input": input_data})
        body = self._rpc(req)
        return AgentOutput(**body["output"])

    def act(self, *, run_id: str, request_id: str, task_id: str, goal: str | None, constraints: list[str], tools: list[dict[str, Any]], continuation: bool, virtual_time: str | None) -> ActStep:
        req = self._envelope("act", request_id=request_id, run_id=run_id, virtual_time=virtual_time, body={"task_id": task_id, "goal": goal, "constraints": constraints, "tools": tools, "continuation": continuation})
        body = self._rpc(req)
        return ActStep(**body["result"])

    def _lifecycle(self, operation: str, *, run_id: str, request_id: str, virtual_time: str | None, **body) -> dict[str, Any]:
        req = self._envelope(operation, request_id=request_id, run_id=run_id, virtual_time=virtual_time, body=body)
        return self._rpc(req)

    def maintain(self, *, run_id: str, request_id: str, budget: str | None = None, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("maintain", run_id=run_id, request_id=request_id, virtual_time=virtual_time, budget=budget)

    def learning_audit(self, *, run_id: str, request_id: str) -> dict[str, Any]:
        return self._lifecycle("learning_audit", run_id=run_id, request_id=request_id, virtual_time=None)

    def session_boundary(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("session_boundary", run_id=run_id, request_id=request_id, virtual_time=virtual_time)

    def export_state(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("export_state", run_id=run_id, request_id=request_id, virtual_time=virtual_time)

    def restore(self, *, run_id: str, request_id: str, state: str, virtual_time: str | None = None) -> dict[str, Any]:
        return self._lifecycle("restore", run_id=run_id, request_id=request_id, virtual_time=virtual_time, state=state)

    def close(self, *, run_id: str | None = None) -> None:
        if not run_id:
            return
        req = self._envelope("close", request_id=f"close:{run_id}", run_id=run_id, body={"reason": "run_complete"})
        self._rpc(req)
