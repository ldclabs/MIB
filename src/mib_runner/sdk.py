"""Zero-boilerplate Python SDK for building MIB Track B Agents and Track A Memory Backends.

Provides:
- ``MIBAgentBase`` and ``@mib_agent`` for ``mib-agent/0.2`` (and ``0.1``) external Agents (HTTP & stdio).
- ``MIBMemoryBackendBase``, ``MemoryBackendHost``, ``make_memory_backend_http_handler``,
  ``serve_memory_backend_http``, and ``serve_memory_backend_stdio`` for ``mib-memory-backend/0.2``
  memory services with session locks, in-flight TTL protection, request idempotency,
  token/char budget clipping, and optional AO artifact introspection.
- ``structured_answer`` and ``reminder_emission`` helpers matching the MIB evaluator contract.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from . import AGENT_PROTOCOL_V2, __version__
from .memory_backend import PROTOCOL, PROTOCOL_V2, SUPPORTED_PROTOCOLS
from .protocol import DEFAULT_MAX_ACTIVE_SESSIONS, DEFAULT_SESSION_TTL_SECONDS, SUPPORTED_PROTOCOLS as SUPPORTED_AGENT_PROTOCOLS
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
    """Minimal base class implementing the full ``mib-agent/0.2`` (and ``0.1``) lifecycle.

    Subclass and override ``observe``, ``respond``, and optionally ``act``,
    ``maintain``, ``session_boundary``, ``export_state``, and ``restore``.
    """

    mib_protocol: str = AGENT_PROTOCOL_V2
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
        "persisted_state": False,
    }

    def describe(self) -> dict[str, Any]:
        if self.mib_protocol not in SUPPORTED_AGENT_PROTOCOLS:
            raise ValueError(f"unsupported mib_protocol: {self.mib_protocol!r}")
        return {
            "protocol": self.mib_protocol,
            "implementation": {
                "name": self.mib_name,
                "version": self.mib_version,
                "vendor": self.mib_vendor,
            },
            "track_support": list(self.mib_track_support),
            "capabilities": dict(self.mib_capabilities),
            "state": {"run_isolation": "hard", "observe_visibility": "read_after_write", "request_idempotency": True},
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
        if (self.describe().get("capabilities") or {}).get("persisted_state") is True:
            exported = self.export_state(run_id=run_id, request_id=f"{request_id}:export", virtual_time=virtual_time)
            if isinstance(exported, dict) and isinstance(exported.get("state"), str):
                return {"accepted": True, "persisted_state": exported["state"]}
        return {"accepted": True}

    def export_state(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        raise NotImplementedError("export_state not implemented")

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
    protocol: str = AGENT_PROTOCOL_V2,
    track_support: tuple[str, ...] | list[str] = ("integrated_agent",),
    capabilities: dict[str, bool] | None = None,
):
    """Class decorator configuring MIB descriptor metadata on an ``MIBAgentBase`` subclass."""

    def decorator(cls: type[MIBAgentBase]) -> type[MIBAgentBase]:
        cls.mib_protocol = str(protocol)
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
    ``on_export_state``, ``on_restore``, ``on_export_artifacts``, and
    ``on_inject_artifacts``.
    """

    backend_name: str = "Custom MIB Memory Backend"
    backend_version: str = "0.2.0"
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
        "artifact_introspection": False,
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

    def on_export_artifacts(self, *, virtual_time: str | None) -> list[dict[str, Any]]:
        raise NotImplementedError("export_artifacts not implemented")

    def on_inject_artifacts(self, *, artifacts: list[dict[str, Any]], virtual_time: str | None) -> list[str]:
        raise NotImplementedError("inject_artifacts not implemented")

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


@dataclass(slots=True)
class _BackendRunSession:
    instance: MIBMemoryBackendBase
    last_active: float
    pending: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    replies: dict[tuple[str, str], tuple[int, dict[str, Any]]] = field(default_factory=dict)


class MemoryBackendHost:
    """Transport-neutral host for ``mib-memory-backend/0.1`` & ``0.2`` (HTTP and stdio).

    Matches ``AgentHost`` lifecycle guarantees: per-run mutex serialization,
    ``pending`` in-flight guard against TTL eviction, ``max_active_sessions``
    bounding, and ``(operation, request_id)`` request idempotency.
    """

    def __init__(
        self,
        backend_factory: Callable[[], MIBMemoryBackendBase],
        *,
        session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
        max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if session_ttl_seconds is not None and session_ttl_seconds <= 0:
            raise ValueError("session_ttl_seconds must be positive or None")
        if int(max_active_sessions) < 1:
            raise ValueError("max_active_sessions must be >= 1")
        self.backend_factory = backend_factory
        self.session_ttl_seconds = session_ttl_seconds
        self.max_active_sessions = int(max_active_sessions)
        self._clock = clock
        self._mu = threading.Lock()
        self._runs: dict[str, _BackendRunSession] = {}
        self.evicted_sessions = 0
        template = backend_factory()
        self.protocol_version = template.protocol_version
        if self.protocol_version not in SUPPORTED_PROTOCOLS:
            raise ValueError(f"unsupported backend protocol_version: {self.protocol_version!r}")
        self.mib_version = "0.2" if self.protocol_version == PROTOCOL_V2 else "0.1"
        self.prefix = "/mib-memory/v0.2" if self.protocol_version == PROTOCOL_V2 else "/mib-memory/v0.1"

    def evict_expired(self, *, now: float | None = None) -> int:
        if self.session_ttl_seconds is None:
            return 0
        current = self._clock() if now is None else now
        expired: list[MIBMemoryBackendBase] = []
        with self._mu:
            for rid, sess in list(self._runs.items()):
                if sess.pending == 0 and current - sess.last_active > self.session_ttl_seconds:
                    expired.append(self._runs.pop(rid).instance)
            self.evicted_sessions += len(expired)
        for inst in expired:
            try:
                inst.on_close()
            except Exception:
                pass
        return len(expired)

    def dispatch(self, req: dict[str, Any], *, expected_op: str | None = None) -> tuple[int, dict[str, Any]]:
        if not isinstance(req, dict) or not isinstance(req.get("body", {}), dict):
            return 400, {"status": "error", "error": {"code": "invalid_request", "message": "request and body must be objects"}}
        op = str(req.get("operation") or "")
        rid = req.get("run_id")
        req_id = str(req.get("request_id") or "")

        def _reply(code: int, status_str: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            env: dict[str, Any] = {
                "mib": req.get("mib", self.mib_version),
                "protocol": req.get("protocol", self.protocol_version),
                "run_id": rid,
                "request_id": req.get("request_id"),
                "status": status_str,
            }
            if status_str == "ok":
                env["body"] = payload
            else:
                env["error"] = payload
            return code, env

        if op == "describe" and expected_op in (None, "describe"):
            if req.get("protocol") not in (None, self.protocol_version):
                return _reply(400, "error", {"code": "protocol_mismatch", "message": "backend protocol mismatch"})
            return 200, {
                "mib": self.mib_version,
                "protocol": self.protocol_version,
                "run_id": rid,
                "request_id": req.get("request_id"),
                "status": "ok",
                "body": self.backend_factory().describe(),
            }

        rid_str = str(rid or "")
        if (
            (expected_op is not None and op != expected_op)
            or req.get("protocol") != self.protocol_version
            or req.get("mib") != self.mib_version
            or not op
            or not rid_str
        ):
            return _reply(400, "error", {"code": "invalid_request", "message": "operation, protocol, or run_id mismatch"})

        now = self._clock()
        self.evict_expired(now=now)
        with self._mu:
            sess = self._runs.get(rid_str)
            if sess is None:
                if op == "close":
                    costs = self.backend_factory().cost_summary()
                    return _reply(200, "ok", {"accepted": True, "closed": True, "cost_scope": "cumulative_run", "costs": costs})
                if op != "reset":
                    return _reply(400, "error", {"code": "unknown_run_id", "message": f"unknown run_id: {rid_str}"})
                if len(self._runs) >= self.max_active_sessions:
                    return _reply(503, "error", {"code": "capacity_exceeded", "message": "max_active_sessions reached", "retryable": True})
                sess = self._runs[rid_str] = _BackendRunSession(self.backend_factory(), now)
            sess.pending += 1

        try:
            with sess.lock:
                cache_key = (op, req_id)
                if req_id and cache_key in sess.replies:
                    return sess.replies[cache_key]
                if op == "reset" and sess.replies:
                    return _reply(400, "error", {"code": "duplicate_run_id", "message": f"run_id already active: {rid_str}"})
                if self._runs.get(rid_str) is not sess:
                    return _reply(400, "error", {"code": "invalid_state", "message": "session closed"})

                inst = sess.instance
                body_in = req.get("body") or {}
                vtime = req.get("virtual_time")
                try:
                    res: dict[str, Any] = {"accepted": True, "cost_scope": "cumulative_run"}
                    if op == "reset":
                        inst.on_reset(seed=body_in.get("seed"), virtual_time=vtime)
                    elif op == "observe":
                        cands = inst.on_observe(body_in.get("observation") or {}, virtual_time=vtime)
                        if self.protocol_version == PROTOCOL_V2 and inst.capabilities.get("attention") and cands is not None:
                            res["attention_candidates"] = list(cands or [])
                    elif op == "retrieve":
                        lchars = int(body_in.get("limit_chars", 32768))
                        ltoks = int(body_in["limit_tokens"]) if body_in.get("limit_tokens") is not None else None
                        tok = str(body_in.get("tokenizer") or DEFAULT_TOKENIZER)
                        items, trunc = inst.on_retrieve(
                            query=str(body_in.get("query") or ""),
                            limit_chars=lchars,
                            limit_tokens=ltoks,
                            tokenizer=tok,
                            virtual_time=vtime,
                        )
                        clipped, clip_trunc = _clip_items_to_budget(items, limit_chars=lchars, limit_tokens=ltoks, tokenizer=tok)
                        res.update(items=clipped, truncated=bool(trunc or clip_trunc))
                    elif op == "attention":
                        cands = inst.on_attention(virtual_time=vtime, observation=body_in.get("observation"))
                        res["candidates"] = list(cands or [])
                    elif op == "expand":
                        lchars = int(body_in.get("limit_chars", 32768))
                        ltoks = int(body_in["limit_tokens"]) if body_in.get("limit_tokens") is not None else None
                        tok = str(body_in.get("tokenizer") or DEFAULT_TOKENIZER)
                        items, trunc = inst.on_expand(
                            item_ids=list(body_in.get("item_ids") or []),
                            limit_chars=lchars,
                            limit_tokens=ltoks,
                            tokenizer=tok,
                            virtual_time=vtime,
                        )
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
                    elif op == "export_artifacts":
                        if body_in.get("scope", "all") != "all":
                            raise ValueError(f"unsupported export_artifacts scope: {body_in['scope']!r}")
                        res["artifacts"] = list(inst.on_export_artifacts(virtual_time=vtime) or [])
                    elif op == "inject_artifacts":
                        res["artifact_ids"] = list(
                            inst.on_inject_artifacts(artifacts=list(body_in.get("artifacts") or []), virtual_time=vtime) or []
                        )
                    elif op == "close":
                        inst.on_close()
                        with self._mu:
                            self._runs.pop(rid_str, None)
                        res["closed"] = True
                    else:
                        return _reply(404, "error", {"code": "unknown_operation", "message": f"unsupported operation: {op}"})
                    res["costs"] = inst.cost_summary()
                    if op in {"retrieve", "expand"}:
                        res["accounting_complete"] = res["costs"]["accounting_complete"]
                    outcome = _reply(200, "ok", res)
                    if req_id and op != "close":
                        sess.replies[cache_key] = outcome
                    return outcome
                except Exception as exc:
                    if op == "reset":
                        with self._mu:
                            self._runs.pop(rid_str, None)
                    return _reply(500, "error", {"code": "backend_error", "message": repr(exc)})
        finally:
            with self._mu:
                sess.pending -= 1
                sess.last_active = self._clock()


def make_memory_backend_http_handler(
    backend_factory: Callable[[], MIBMemoryBackendBase],
    *,
    session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
    max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
    max_request_bytes: int = MAX_HTTP_REQUEST_BYTES,
    clock: Callable[[], float] = time.monotonic,
):
    """Create a conformant HTTP handler for ``mib-memory-backend/0.2`` (and ``0.1``)."""
    host = MemoryBackendHost(
        backend_factory,
        session_ttl_seconds=session_ttl_seconds,
        max_active_sessions=max_active_sessions,
        clock=clock,
    )
    limit_bytes = int(max_request_bytes)

    class BackendHandler(BaseHTTPRequestHandler):
        server_version = f"MIBMemoryBackendSDK/{__version__}"
        backend_host = host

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
            if self.path.rstrip("/") != f"{host.prefix}/describe":
                self._write(404, {"error": "not_found"})
                return
            self._write(
                200,
                {
                    "mib": host.mib_version,
                    "protocol": host.protocol_version,
                    "status": "ok",
                    "body": backend_factory().describe(),
                },
            )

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

            clean_path = self.path.rstrip("/")
            op = clean_path.split("/")[-1]
            if clean_path != f"{host.prefix}/{op}":
                self._write(404, {"status": "error", "error": {"code": "not_found", "message": "unknown backend route"}})
                return
            status_code, payload = host.dispatch(req, expected_op=op)
            self._write(status_code, payload)

    return BackendHandler


def serve_memory_backend_http(
    backend_factory: Callable[[], MIBMemoryBackendBase],
    host: str = "127.0.0.1",
    port: int = 8090,
    **kwargs: Any,
) -> None:
    server = ThreadingHTTPServer((host, port), make_memory_backend_http_handler(backend_factory, **kwargs))
    server.serve_forever()


def serve_memory_backend_stdio(
    backend_factory: Callable[[], MIBMemoryBackendBase],
    **kwargs: Any,
) -> int:
    """Serve a ``MIBMemoryBackendBase`` over JSON Lines stdio for sandboxed Track A runs."""
    host = MemoryBackendHost(backend_factory, **kwargs)
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
            _, resp = host.dispatch(req)
        except Exception as exc:
            resp = {
                "mib": host.mib_version,
                "protocol": host.protocol_version,
                "status": "error",
                "error": {"code": "invalid_request", "message": repr(exc)},
            }
        sys.stdout.write(json.dumps(resp, separators=(",", ":"), ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


__all__ = [
    "MIBAgentBase",
    "MIBMemoryBackendBase",
    "MemoryBackendHost",
    "make_memory_backend_http_handler",
    "mib_agent",
    "reminder_emission",
    "serve_memory_backend_http",
    "serve_memory_backend_stdio",
    "structured_answer",
]
