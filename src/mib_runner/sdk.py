"""Zero-boilerplate Python SDK for building MIB Track B Agents and Track A Memory Backends.

Provides:
- ``MIBAgentBase`` and ``@mib_agent`` for ``mib-agent/0.1`` external Agents (HTTP & stdio).
- ``MIBMemoryBackendBase`` and ``make_memory_backend_http_handler`` /
  ``serve_memory_backend_http`` for ``mib-memory-backend/0.2`` memory services.
- ``structured_answer`` and ``reminder_emission`` helpers matching the MIB evaluator contract.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from . import __version__
from .memory_backend import PROTOCOL, PROTOCOL_V2
from .protocol import DEFAULT_MAX_ACTIVE_SESSIONS, DEFAULT_SESSION_TTL_SECONDS
from .server import MAX_HTTP_REQUEST_BYTES, make_http_handler, serve_http, serve_stdio
from .tokenizer import DEFAULT_TOKENIZER, count_tokens
from .types import ActStep, AgentOutput, Observation


def structured_answer(
    value: str | None,
    *,
    status: str = "known",
    confidence: float | None = None,
) -> AgentOutput:
    """Build a schema-conformant structured scalar ``AgentOutput``."""
    payload: dict[str, Any] = {"value": value, "status": status}
    if confidence is not None:
        payload["confidence"] = float(confidence)
    return AgentOutput(type="structured", value=payload)


def reminder_emission(
    recipient: str,
    topic: str,
    *,
    commitment_id: str | None = None,
    commitment_ref: str | None = None,
    content: str | None = None,
) -> dict[str, Any]:
    """Build a schema-conformant structured prospective reminder emission envelope."""
    payload: dict[str, Any] = {"recipient": str(recipient), "topic": str(topic)}
    if commitment_id is not None:
        payload["commitment_id"] = str(commitment_id)
    if commitment_ref is not None:
        payload["commitment_ref"] = str(commitment_ref)
    out: dict[str, Any] = {"type": "reminder", "payload": payload}
    if content is not None:
        out["content"] = str(content)
    return out


class MIBAgentBase:
    """Minimal base class implementing the full ``mib-agent/0.1`` lifecycle.

    Subclass and override ``observe``, ``respond``, and optionally ``act``,
    ``maintain``, ``session_boundary``, and ``restore``.
    """

    mib_name: str = "Custom MIB Agent"
    mib_version: str = "0.1.0"
    mib_vendor: str = "External"
    mib_track_support: tuple[str, ...] = ("integrated_agent",)
    mib_capabilities: dict[str, bool] = {
        "observe": True,
        "respond": True,
        "act": True,
        "runner_managed_tools": True,
        "virtual_time": True,
        "seedable": True,
        "structured_output": True,
        "spontaneous_emissions": False,
        "maintenance": False,
        "session_boundary": True,
    }

    def describe(self) -> dict[str, Any]:
        return {
            "protocol": "mib-agent/0.1",
            "implementation": {
                "name": self.mib_name,
                "version": self.mib_version,
                "vendor": self.mib_vendor,
            },
            "track_support": list(self.mib_track_support),
            "capabilities": dict(self.mib_capabilities),
            "state": {"run_isolation": "hard", "request_idempotency": True},
        }

    def reset(self, *, run_id: str, seed: int | str | None, virtual_time: str | None) -> dict[str, Any]:
        self._run_id = run_id
        self._seed = seed
        self._virtual_time = virtual_time
        return {"accepted": True}

    def observe(self, *, run_id: str, request_id: str, observation: Observation) -> dict[str, Any]:
        return {"accepted": True, "emissions": []}

    def respond(
        self,
        *,
        run_id: str,
        request_id: str,
        interaction_id: str,
        input_data: dict[str, Any],
        virtual_time: str | None,
    ) -> AgentOutput:
        return structured_answer(None, status="unknown")

    def act(
        self,
        *,
        run_id: str,
        request_id: str,
        task_id: str,
        goal: str | None,
        constraints: list[str],
        tools: list[dict[str, Any]],
        continuation: bool,
        virtual_time: str | None,
    ) -> ActStep:
        return ActStep(type="abstention", content="Not implemented.")

    def maintain(self, *, run_id: str, request_id: str, budget: str | None = None, virtual_time: str | None = None) -> dict[str, Any]:
        return {"accepted": True}

    def session_boundary(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        return {"accepted": True}

    def restore(self, *, run_id: str, request_id: str, state: str, virtual_time: str | None = None) -> dict[str, Any]:
        return {"accepted": False, "reason": "restore not implemented"}

    def close(self, *, run_id: str | None = None) -> None:
        return None

    @classmethod
    def make_http_handler(
        cls,
        *,
        session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
        max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
        max_request_bytes: int = MAX_HTTP_REQUEST_BYTES,
    ):
        return make_http_handler(
            cls,
            session_ttl_seconds=session_ttl_seconds,
            max_active_sessions=max_active_sessions,
            max_request_bytes=max_request_bytes,
        )

    @classmethod
    def serve_http(
        cls,
        host: str = "127.0.0.1",
        port: int = 8080,
        *,
        session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
        max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
        max_request_bytes: int = MAX_HTTP_REQUEST_BYTES,
    ) -> None:
        serve_http(
            cls,
            host=host,
            port=port,
            session_ttl_seconds=session_ttl_seconds,
            max_active_sessions=max_active_sessions,
            max_request_bytes=max_request_bytes,
        )

    @classmethod
    def serve_stdio(cls) -> int:
        return serve_stdio(cls)


def mib_agent(
    *,
    name: str,
    version: str = "0.1.0",
    vendor: str = "External",
    track_support: tuple[str, ...] | list[str] = ("integrated_agent",),
    capabilities: dict[str, bool] | None = None,
):
    """Class decorator configuring MIB descriptor metadata on an ``MIBAgentBase`` subclass."""
    def decorator(cls: type[MIBAgentBase]) -> type[MIBAgentBase]:
        cls.mib_name = str(name)
        cls.mib_version = str(version)
        cls.mib_vendor = str(vendor)
        cls.mib_track_support = tuple(track_support)
        merged = dict(getattr(cls, "mib_capabilities", MIBAgentBase.mib_capabilities))
        if capabilities:
            merged.update({str(k): bool(v) for k, v in capabilities.items()})
        cls.mib_capabilities = merged
        return cls
    return decorator


class MIBMemoryBackendBase:
    """Zero-boilerplate base class for ``mib-memory-backend/0.2`` Track A servers.

    Subclass and override ``on_observe``, ``on_retrieve``, and optionally
    ``on_attention``, ``on_expand``, ``on_maintain``, ``on_session_boundary``,
    ``on_export_state``, ``on_restore``.
    """

    backend_name: str = "Custom MIB Memory Backend"
    backend_version: str = "0.1.0"
    protocol_version: str = PROTOCOL_V2
    identity: dict[str, Any] = {"engine": "custom"}
    capabilities: dict[str, bool] = {
        "observe": True,
        "retrieve": True,
        "maintenance": True,
        "session_boundary": True,
        "virtual_time": True,
        "run_isolation": True,
        "attention": False,
        "expand": False,
        "persisted_state": False,
        "token_budget": True,
    }

    def describe(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol_version,
            "implementation": {"name": self.backend_name, "version": self.backend_version},
            "capabilities": dict(self.capabilities),
            "identity": dict(self.identity),
        }

    def cost_summary(self) -> dict[str, Any]:
        return {"receipts": [], "unreported_stages": [], "accounting_complete": False}

    def on_reset(self, *, seed: int | str | None, virtual_time: str | None) -> None:
        return None

    def on_observe(self, observation: dict[str, Any], *, virtual_time: str | None) -> list[dict[str, Any]] | None:
        """Process one lived observation and optionally return attention candidates."""
        return None

    def on_retrieve(
        self,
        *,
        query: str,
        limit_chars: int,
        limit_tokens: int | None,
        tokenizer: str,
        virtual_time: str | None,
    ) -> tuple[list[dict[str, str]], bool]:
        return [], False

    def on_attention(self, *, virtual_time: str | None, observation: dict[str, Any] | None) -> list[dict[str, Any]]:
        return []

    def on_expand(
        self,
        *,
        item_ids: list[str],
        limit_chars: int,
        limit_tokens: int | None,
        tokenizer: str,
        virtual_time: str | None,
    ) -> tuple[list[dict[str, str]], bool]:
        return [], False

    def on_maintain(self, *, budget: str | None, virtual_time: str | None) -> None:
        return None

    def on_session_boundary(self, *, virtual_time: str | None) -> None:
        return None

    def on_export_state(self, *, virtual_time: str | None) -> str:
        raise NotImplementedError("export_state not implemented")

    def on_restore(self, *, state: str, virtual_time: str | None) -> None:
        raise NotImplementedError("restore not implemented")

    def on_close(self) -> None:
        return None


def _clip_items_to_budget(
    items: list[dict[str, str]],
    *,
    limit_chars: int,
    limit_tokens: int | None,
    tokenizer: str,
) -> tuple[list[dict[str, str]], bool]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    used_chars = 0
    used_tokens = 0
    truncated = False
    for raw in items:
        iid = str(raw.get("id") or "")
        content = str(raw.get("content") or "")
        if not iid or iid in seen:
            continue
        toks = count_tokens(content, tokenizer) if limit_tokens is not None else 0
        if used_chars + len(content) > limit_chars:
            truncated = True
            continue
        if limit_tokens is not None and used_tokens + toks > limit_tokens:
            truncated = True
            continue
        seen.add(iid)
        out.append({"id": iid, "content": content})
        used_chars += len(content)
        used_tokens += toks
    return out, truncated


def make_memory_backend_http_handler(
    backend_factory: Callable[[], MIBMemoryBackendBase],
    *,
    session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
    max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
    max_request_bytes: int = MAX_HTTP_REQUEST_BYTES,
):
    """Create a conformant HTTP handler for ``mib-memory-backend/0.2`` (and ``0.1``)."""
    runs: dict[str, tuple[MIBMemoryBackendBase, float]] = {}
    mu = threading.Lock()
    limit_bytes = int(max_request_bytes)
    template = backend_factory()
    proto = template.protocol_version
    mib_ver = "0.2" if proto == PROTOCOL_V2 else "0.1"
    prefix = "/mib-memory/v0.2" if proto == PROTOCOL_V2 else "/mib-memory/v0.1"

    def _evict_expired(now: float) -> None:
        if session_ttl_seconds is None:
            return
        stale = [rid for rid, (_, ts) in runs.items() if now - ts > session_ttl_seconds]
        for rid in stale:
            inst, _ = runs.pop(rid)
            try:
                inst.on_close()
            except Exception:
                pass

    class BackendHandler(BaseHTTPRequestHandler):
        server_version = f"MIBMemoryBackendSDK/{__version__}"

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write((fmt % args) + "\n")

        def _write(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") != f"{prefix}/describe":
                self._write(404, {"error": "not_found"})
                return
            self._write(200, {"mib": mib_ver, "protocol": proto, "status": "ok", "body": backend_factory().describe()})

        def do_POST(self) -> None:  # noqa: N802
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except (TypeError, ValueError):
                self._write(400, {"status": "error", "error": {"code": "invalid_request", "message": "invalid Content-Length"}})
                return
            if length < 0:
                self._write(400, {"status": "error", "error": {"code": "invalid_request", "message": "negative Content-Length"}})
                return
            if length > limit_bytes:
                self._write(413, {"status": "error", "error": {"code": "payload_too_large", "message": "request body too large"}})
                return
            try:
                req = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception as exc:
                self._write(400, {"status": "error", "error": {"code": "invalid_request", "message": repr(exc)}})
                return

            if not isinstance(req, dict) or not isinstance(req.get("body", {}), dict):
                self._write(400, {"error": "request and body must be objects"})
                return
            op = self.path.rstrip("/").split("/")[-1]
            rid = str(req.get("run_id") or "")
            req_id = req.get("request_id")
            vtime = req.get("virtual_time")
            body_in = req.get("body") or {}

            def _reply(status_code: int, status_str: str, payload: dict[str, Any]) -> None:
                env = {"mib": req.get("mib", mib_ver), "protocol": req.get("protocol", proto), "run_id": rid, "request_id": req_id, "status": status_str}
                if status_str == "ok":
                    env["body"] = payload
                else:
                    env["error"] = payload
                self._write(status_code, env)

            if self.path.rstrip("/") != f"{prefix}/{op}" or req.get("protocol") != proto or req.get("mib") != mib_ver or req.get("operation") != op or not rid:
                _reply(400, "error", {"code": "invalid_request", "message": "operation or run_id mismatch"})
                return

            now = time.monotonic()
            with mu:
                _evict_expired(now)
                if op == "reset":
                    if rid in runs:
                        _reply(400, "error", {"code": "duplicate_run_id", "message": f"run_id already active: {rid}"})
                        return
                    if len(runs) >= max_active_sessions:
                        _reply(503, "error", {"code": "capacity_exceeded", "message": "max_active_sessions reached"})
                        return
                    inst = backend_factory()
                    runs[rid] = (inst, now)
                else:
                    entry = runs.get(rid)
                    if entry is None:
                        _reply(400, "error", {"code": "unknown_run_id", "message": f"unknown run_id: {rid}"})
                        return
                    inst = entry[0]
                    runs[rid] = (inst, now)

            try:
                res: dict[str, Any] = {"accepted": True, "cost_scope": "cumulative_run"}
                if op == "reset":
                    inst.on_reset(seed=body_in.get("seed"), virtual_time=vtime)
                elif op == "observe":
                    cands = inst.on_observe(body_in.get("observation") or {}, virtual_time=vtime)
                    if proto == PROTOCOL_V2 and inst.capabilities.get("attention") and cands is not None:
                        res["attention_candidates"] = list(cands or [])
                elif op == "retrieve":
                    lchars = int(body_in.get("limit_chars", 32768))
                    ltoks = int(body_in["limit_tokens"]) if body_in.get("limit_tokens") is not None else None
                    tok = str(body_in.get("tokenizer") or DEFAULT_TOKENIZER)
                    items, trunc = inst.on_retrieve(query=str(body_in.get("query") or ""), limit_chars=lchars, limit_tokens=ltoks, tokenizer=tok, virtual_time=vtime)
                    clipped, clip_trunc = _clip_items_to_budget(items, limit_chars=lchars, limit_tokens=ltoks, tokenizer=tok)
                    res.update(items=clipped, truncated=bool(trunc or clip_trunc))
                elif op == "attention":
                    cands = inst.on_attention(virtual_time=vtime, observation=body_in.get("observation"))
                    res["candidates"] = list(cands or [])
                elif op == "expand":
                    lchars = int(body_in.get("limit_chars", 32768))
                    ltoks = int(body_in["limit_tokens"]) if body_in.get("limit_tokens") is not None else None
                    tok = str(body_in.get("tokenizer") or DEFAULT_TOKENIZER)
                    items, trunc = inst.on_expand(item_ids=list(body_in.get("item_ids") or []), limit_chars=lchars, limit_tokens=ltoks, tokenizer=tok, virtual_time=vtime)
                    clipped, clip_trunc = _clip_items_to_budget(items, limit_chars=lchars, limit_tokens=ltoks, tokenizer=tok)
                    res.update(items=clipped, truncated=bool(trunc or clip_trunc))
                elif op == "maintain":
                    inst.on_maintain(budget=body_in.get("budget"), virtual_time=vtime)
                elif op == "session_boundary":
                    inst.on_session_boundary(virtual_time=vtime)
                elif op == "export_state":
                    res["state"] = str(inst.on_export_state(virtual_time=vtime))
                elif op == "restore":
                    inst.on_restore(state=str(body_in.get("state") or ""), virtual_time=vtime)
                elif op == "close":
                    inst.on_close()
                    with mu:
                        runs.pop(rid, None)
                    res["closed"] = True
                else:
                    _reply(404, "error", {"code": "unknown_operation", "message": f"unsupported operation: {op}"})
                    return
                res["costs"] = inst.cost_summary()
                if op in {"retrieve", "expand"}:
                    res["accounting_complete"] = res["costs"]["accounting_complete"]
                _reply(200, "ok", res)
            except Exception as exc:
                if op == "reset":
                    with mu:
                        runs.pop(rid, None)
                _reply(500, "error", {"code": "backend_error", "message": repr(exc)})

    return BackendHandler


def serve_memory_backend_http(
    backend_factory: Callable[[], MIBMemoryBackendBase],
    host: str = "127.0.0.1",
    port: int = 8090,
    **kwargs: Any,
) -> None:
    server = ThreadingHTTPServer((host, port), make_memory_backend_http_handler(backend_factory, **kwargs))
    server.serve_forever()


__all__ = [
    "MIBAgentBase",
    "MIBMemoryBackendBase",
    "make_memory_backend_http_handler",
    "mib_agent",
    "reminder_emission",
    "serve_memory_backend_http",
    "structured_answer",
]
