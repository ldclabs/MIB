from __future__ import annotations

import email.message
import io
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .protocol import (
    AgentHost,
    DEFAULT_MAX_ACTIVE_SESSIONS,
    DEFAULT_SESSION_TTL_SECONDS,
    PROTOCOL,
    PROTOCOL_V2,
    error_response,
)
from .transports import MAX_HTTP_RESPONSE_BYTES

MAX_HTTP_REQUEST_BYTES = MAX_HTTP_RESPONSE_BYTES
_AGENT_PATH_PREFIXES = {
    "/mib-agent/v0.1": ("0.1", PROTOCOL),
    "/mib-agent/v0.2": ("0.2", PROTOCOL_V2),
}


def serve_stdio(agent_factory: Callable[[], Any]) -> int:
    host = AgentHost(agent_factory)
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
            resp = host.dispatch(req)
        except Exception as exc:
            resp = error_response({}, "invalid_request", repr(exc), default_protocol=host.default_protocol)
        sys.stdout.write(json.dumps(resp, separators=(",", ":"), ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


def make_http_handler(
    agent_factory: Callable[[], Any],
    *,
    session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
    max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
    max_request_bytes: int = MAX_HTTP_REQUEST_BYTES,
):
    host = AgentHost(
        agent_factory,
        session_ttl_seconds=session_ttl_seconds,
        max_active_sessions=max_active_sessions,
    )
    limit_bytes = int(max_request_bytes)
    if limit_bytes <= 0:
        raise ValueError("max_request_bytes must be positive")

    class Handler(BaseHTTPRequestHandler):
        server_version = "MIBAgentHTTP/0.2"
        agent_host = host

        def log_message(self, fmt: str, *args) -> None:
            # Protocol test servers should not pollute stdout.
            sys.stderr.write((fmt % args) + "\n")

        def _write(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serves(self, proto: str) -> bool:
            # A v0.1-only Agent must not masquerade on v0.2 routes; v0.2 Agents
            # keep accepting v0.1 callers for backward compatibility.
            return proto != PROTOCOL_V2 or host.default_protocol == PROTOCOL_V2

        def _route(self) -> tuple[str | None, str | None, str]:
            clean = self.path.split("?", 1)[0].rstrip("/")
            for prefix, (mib_ver, proto) in _AGENT_PATH_PREFIXES.items():
                if clean.startswith(prefix + "/"):
                    op = clean[len(prefix) + 1 :]
                    if "/" not in op and op:
                        return mib_ver, proto, op
            # Allow bare /<op> fallback for minimalist unit tests while keeping
            # strict prefix discrimination for /mib-agent/v0.1 vs /mib-agent/v0.2.
            parts = [p for p in clean.split("/") if p]
            if len(parts) == 1:
                mib_ver = "0.2" if host.default_protocol == PROTOCOL_V2 else "0.1"
                return mib_ver, host.default_protocol, parts[0]
            return None, None, ""

        def do_GET(self) -> None:  # noqa: N802
            mib_ver, proto, op = self._route()
            if op != "describe" or proto is None or mib_ver is None or not self._serves(proto):
                self._write(404, {"error": "not_found"})
                return
            req = {
                "mib": mib_ver,
                "protocol": proto,
                "request_id": "describe",
                "run_id": "descriptor",
                "operation": "describe",
                "body": {},
            }
            self._write(200, host.dispatch(req))

        def do_POST(self) -> None:  # noqa: N802
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except (TypeError, ValueError):
                self._write(400, error_response({}, "invalid_request", f"invalid Content-Length: {raw_len!r}", default_protocol=host.default_protocol))
                return
            if length < 0:
                self._write(400, error_response({}, "invalid_request", "negative Content-Length", default_protocol=host.default_protocol))
                return
            if length > limit_bytes:
                self._write(
                    413,
                    error_response({}, "payload_too_large", f"request body exceeded {limit_bytes} bytes", default_protocol=host.default_protocol),
                )
                return
            mib_ver, proto, op = self._route()
            if not op or proto is None or not self._serves(proto):
                self._write(404, {"error": "not_found"})
                return
            try:
                req = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception as exc:
                self._write(400, error_response({}, "invalid_request", repr(exc), default_protocol=proto))
                return
            if not isinstance(req, dict):
                self._write(400, error_response({}, "invalid_request", "request body must be a JSON object", default_protocol=proto))
                return
            if req.get("operation") != op:
                self._write(400, error_response(req, "invalid_request", "URL operation does not match request.operation", default_protocol=proto))
                return
            if req.get("protocol") not in (None, proto):
                self._write(400, error_response(req, "protocol_mismatch", "URL protocol does not match request.protocol", default_protocol=proto))
                return
            resp = host.dispatch(req)
            self._write(200 if resp.get("status") == "ok" else 400, resp)

    return Handler


def serve_http(
    agent_factory: Callable[[], Any],
    host: str = "127.0.0.1",
    port: int = 8080,
    *,
    session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
    max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
    max_request_bytes: int = MAX_HTTP_REQUEST_BYTES,
) -> None:
    server = ThreadingHTTPServer(
        (host, port),
        make_http_handler(
            agent_factory,
            session_ttl_seconds=session_ttl_seconds,
            max_active_sessions=max_active_sessions,
            max_request_bytes=max_request_bytes,
        ),
    )
    server.serve_forever()


def invoke_http_handler(
    handler_cls: type[BaseHTTPRequestHandler],
    *,
    method: str,
    path: str,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Execute a ``BaseHTTPRequestHandler`` request completely in memory (no TCP bind).

    Useful for unit-testing HTTP handlers, size limits, authentication, and
    routing inside restricted sandboxes where binding local ports is prohibited.
    """
    hdrs = email.message.Message()
    provided = {k.lower(): (k, str(v)) for k, v in (headers or {}).items()}
    if body and "content-length" not in provided:
        provided["content-length"] = ("Content-Length", str(len(body)))
    for _, (k, v) in provided.items():
        hdrs[k] = v

    handler = object.__new__(handler_cls)
    handler.path = path
    handler.command = method.upper()
    handler.request_version = "HTTP/1.1"
    handler.headers = hdrs
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()
    handler.client_address = ("127.0.0.1", 0)
    handler.close_connection = True
    status_holder = {"code": 200}
    resp_headers: dict[str, str] = {}

    def _send_response(code: int, message: str | None = None) -> None:
        status_holder["code"] = int(code)

    def _send_header(keyword: str, value: str) -> None:
        resp_headers[keyword] = str(value)

    def _end_headers() -> None:
        return None

    handler.send_response = _send_response  # type: ignore[method-assign]
    handler.send_header = _send_header  # type: ignore[method-assign]
    handler.end_headers = _end_headers  # type: ignore[method-assign]
    fn = getattr(handler, f"do_{method.upper()}", None)
    if not callable(fn):
        return 405, {}, b""
    fn()
    return status_holder["code"], resp_headers, handler.wfile.getvalue()
