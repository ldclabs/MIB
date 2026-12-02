from __future__ import annotations

import email.message
import io
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .protocol import AgentHost, DEFAULT_MAX_ACTIVE_SESSIONS, DEFAULT_SESSION_TTL_SECONDS, error_response
from .transports import MAX_HTTP_RESPONSE_BYTES

MAX_HTTP_REQUEST_BYTES = MAX_HTTP_RESPONSE_BYTES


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
            resp = error_response({}, "invalid_request", repr(exc))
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
        server_version = "MIBAgentHTTP/0.1"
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

        def _operation(self) -> str:
            return self.path.rstrip("/").split("/")[-1]

        def do_GET(self) -> None:  # noqa: N802
            op = self._operation()
            if op != "describe":
                self._write(404, {"error": "not_found"})
                return
            req = {"mib": "0.1", "protocol": "mib-agent/0.1", "request_id": "describe", "run_id": "descriptor", "operation": "describe", "body": {}}
            self._write(200, host.dispatch(req))

        def do_POST(self) -> None:  # noqa: N802
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except (TypeError, ValueError):
                self._write(400, error_response({}, "invalid_request", f"invalid Content-Length: {raw_len!r}"))
                return
            if length < 0:
                self._write(400, error_response({}, "invalid_request", "negative Content-Length"))
                return
            if length > limit_bytes:
                self._write(
                    413,
                    error_response({}, "payload_too_large", f"request body exceeded {limit_bytes} bytes"),
                )
                return
            try:
                req = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception as exc:
                self._write(400, error_response({}, "invalid_request", repr(exc)))
                return
            if not isinstance(req, dict):
                self._write(400, error_response({}, "invalid_request", "request body must be a JSON object"))
                return
            op = self._operation()
            if req.get("operation") != op:
                self._write(400, error_response(req, "invalid_request", "URL operation does not match request.operation"))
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
