from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from .types import ActStep, AgentOutput, Observation

PROTOCOL = "mib-agent/0.1"
DEFAULT_SESSION_TTL_SECONDS = 3600.0
DEFAULT_MAX_ACTIVE_SESSIONS = 256


def ok_response(request: dict[str, Any], body: Any) -> dict[str, Any]:
    return {
        "mib": "0.1",
        "protocol": PROTOCOL,
        "request_id": request.get("request_id", "describe"),
        "run_id": request.get("run_id", "descriptor"),
        "status": "ok",
        "body": body,
    }


def error_response(request: dict[str, Any], code: str, message: str, retryable: bool = False) -> dict[str, Any]:
    return {
        "mib": "0.1",
        "protocol": PROTOCOL,
        "request_id": request.get("request_id", "unknown"),
        "run_id": request.get("run_id", "unknown"),
        "status": "error",
        "error": {"code": code, "message": message, "retryable": retryable},
    }


@dataclass(slots=True)
class _Session:
    agent: Any
    last_active: float
    pending: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    replies: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)


class AgentHost:
    """Protocol host that gives every run_id its own Agent instance.

    Inactive sessions are evicted using a monotonic clock after
    ``session_ttl_seconds``, and total concurrent sessions are capped at
    ``max_active_sessions`` so abnormally disconnected clients cannot leak
    memory in long-lived HTTP hosts.
    """

    def __init__(
        self,
        agent_factory: Callable[[], Any],
        *,
        session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
        max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if session_ttl_seconds is not None and session_ttl_seconds <= 0:
            raise ValueError("session_ttl_seconds must be positive or None")
        if int(max_active_sessions) < 1:
            raise ValueError("max_active_sessions must be >= 1")
        self.agent_factory = agent_factory
        self.session_ttl_seconds = session_ttl_seconds
        self.max_active_sessions = int(max_active_sessions)
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}
        self.evicted_sessions: int = 0
        self.descriptor = agent_factory().describe()

    @property
    def agents(self) -> dict[str, Any]:
        with self._lock:
            return {rid: session.agent for rid, session in self._sessions.items()}

    @staticmethod
    def _close_instance(agent: Any, run_id: str) -> None:
        hook = getattr(agent, "close", None)
        if callable(hook):
            try:
                hook(run_id=run_id)
            except TypeError:
                hook()

    def evict_expired(self, *, now: float | None = None) -> int:
        """Close and remove sessions idle longer than ``session_ttl_seconds``."""
        if self.session_ttl_seconds is None:
            return 0
        current = self._clock() if now is None else now
        expired: list[tuple[str, Any]] = []
        with self._lock:
            for rid, session in list(self._sessions.items()):
                if session.pending == 0 and current - session.last_active > self.session_ttl_seconds:
                    expired.append((rid, self._sessions.pop(rid).agent))
            self.evicted_sessions += len(expired)
        for rid, agent in expired:
            try:
                self._close_instance(agent, rid)
            except Exception:
                pass
        return len(expired)

    def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            op = request.get("operation")
            if op == "describe":
                return ok_response(request, self.descriptor)
            run_id = request.get("run_id")
            if not run_id:
                return error_response(request, "invalid_request", "run_id is required")
            now = self._clock()
            self.evict_expired(now=now)
            with self._lock:
                session = self._sessions.get(run_id)
                if session is None:
                    if op == "close":
                        return ok_response(request, {"closed": True})
                    if op != "reset":
                        return error_response(request, "invalid_state", "run_id has not been reset")
                    if len(self._sessions) >= self.max_active_sessions:
                        return error_response(request, "capacity_exceeded", "max active sessions exceeded", retryable=True)
                    session = self._sessions[run_id] = _Session(self.agent_factory(), now)
                session.pending += 1
            try:
                with session.lock:
                    key = (op, request.get("request_id"))
                    if key[1] and key in session.replies:
                        return session.replies[key]
                    if self._sessions.get(run_id) is not session:
                        return error_response(request, "invalid_state", "session closed")
                    if op == "reset" and session.replies:
                        self._close_instance(session.agent, run_id)
                        session.agent = self.agent_factory()
                        session.replies.clear()
                    reply = self._dispatch_session(request, session.agent)
                    if op == "close" or (op == "reset" and not (reply.get("body") or {}).get("accepted")):
                        with self._lock:
                            self._sessions.pop(run_id)
                        if op == "reset":
                            self._close_instance(session.agent, run_id)
                    elif key[1]:
                        session.replies[key] = reply
                    return reply
            finally:
                with self._lock:
                    session.pending -= 1
                    session.last_active = self._clock()
        except Exception as exc:
            return error_response(request, "internal_error", repr(exc), retryable=False)

    def _dispatch_session(self, request: dict[str, Any], agent: Any) -> dict[str, Any]:
        try:
            op, run_id = request["operation"], request["run_id"]
            body = request.get("body") or {}
            vt = request.get("virtual_time")
            if op == "reset":
                return ok_response(request, agent.reset(run_id=run_id, seed=body.get("seed"), virtual_time=body.get("virtual_time") or vt))
            if op == "close":
                self._close_instance(agent, run_id)
                return ok_response(request, {"closed": True})
            rid = request.get("request_id") or "req"
            if op == "observe":
                o = body["observation"]
                obs = Observation(**o)
                return ok_response(request, agent.observe(run_id=run_id, request_id=rid, observation=obs))
            if op == "respond":
                out = agent.respond(
                    run_id=run_id,
                    request_id=rid,
                    interaction_id=body["interaction_id"],
                    input_data=body.get("input") or {},
                    virtual_time=vt,
                )
                return ok_response(request, {"interaction_id": body["interaction_id"], "output": asdict(out)})
            if op == "maintain":
                hook = getattr(agent, "maintain", None)
                if not callable(hook):
                    return ok_response(request, {"accepted": False, "reason": "maintenance not supported"})
                return ok_response(request, hook(run_id=run_id, request_id=rid, budget=body.get("budget"), virtual_time=vt))
            if op == "learning_audit":
                hook = getattr(agent, "learning_audit", None)
                if not callable(hook):
                    return error_response(request, "unsupported_operation", "learning audit not supported")
                return ok_response(request, hook(run_id=run_id, request_id=rid))
            if op == 'session_boundary':
                hook = getattr(agent, 'session_boundary', None)
                if not callable(hook):
                    return error_response(request, 'unsupported_operation', 'session boundary not supported')
                return ok_response(request, hook(run_id=run_id, request_id=rid, virtual_time=vt))
            if op == 'restore':
                hook = getattr(agent, 'restore', None)
                if not callable(hook):
                    return error_response(request, 'unsupported_operation', 'restore not supported')
                return ok_response(request, hook(run_id=run_id, request_id=rid, state=body['state'], virtual_time=vt))
            if op == "act":
                step = agent.act(
                    run_id=run_id,
                    request_id=rid,
                    task_id=body["task_id"],
                    goal=body.get("goal"),
                    constraints=list(body.get("constraints") or []),
                    tools=list(body.get("tools") or []),
                    continuation=bool(body.get("continuation", False)),
                    virtual_time=vt,
                )
                return ok_response(request, {"task_id": body["task_id"], "result": asdict(step)})
            return error_response(request, "unsupported_operation", f"unsupported operation: {op}")
        except Exception as exc:
            return error_response(request, "internal_error", repr(exc), retryable=False)
