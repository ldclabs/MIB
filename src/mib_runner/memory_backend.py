"""Track A runtime memory seam (mib-memory-backend/0.1 and 0.2 over HTTP and sandboxed stdio).

The evaluator owns the business model, prompt, tools and action loop. A backend
only stores lived observations, returns memory context, optionally provides
active cognitive signals (attention candidates, graph expansion, persisted
state snapshots, and AO artifact introspection), and manages its lifecycle.
"""
from __future__ import annotations

import collections
import copy
import json
import os
import select
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict
from typing import Any, Protocol

from .adapter_contract import AdapterLifecycleError, digest, require_accepted
from .sandbox import SandboxPolicy, SandboxProcess, spawn_sandboxed_stdio
from .tokenizer import DEFAULT_TOKENIZER, count_tokens
from .transports import (
    AgentTransportError,
    MAX_HTTP_RESPONSE_BYTES,
    MAX_RESPONSE_CHARS,
    MAX_STDERR_TAIL_CHARS,
    PROTOCOL_IDENTITY_FIELDS,
    _NoRedirectHandler,
    _check_response,
)
from .types import Observation

PROTOCOL = "mib-memory-backend/0.1"
PROTOCOL_V2 = "mib-memory-backend/0.2"
SUPPORTED_PROTOCOLS = frozenset({PROTOCOL, PROTOCOL_V2})
PREFIX = "/mib-memory/v0.1"
PREFIX_V2 = "/mib-memory/v0.2"
PREFIX_BY_PROTOCOL = {PROTOCOL: PREFIX, PROTOCOL_V2: PREFIX_V2}
CAPABILITIES = ("observe", "retrieve", "maintenance", "session_boundary", "virtual_time", "run_isolation")
OPTIONAL_V2_CAPABILITIES = frozenset({
    "attention",
    "expand",
    "persisted_state",
    "token_budget",
    "artifact_introspection",
})
V1_OPERATIONS = frozenset({"reset", "observe", "retrieve", "maintain", "session_boundary", "close"})
V2_OPERATIONS = V1_OPERATIONS | frozenset({
    "attention",
    "expand",
    "export_state",
    "restore",
    "export_artifacts",
    "inject_artifacts",
})
READ_ONLY_OPERATIONS = frozenset({
    "describe",
    "retrieve",
    "attention",
    "expand",
    "export_state",
    "export_artifacts",
})


class MemoryBackend(Protocol):
    def describe(self) -> dict[str, Any]: ...
    def reset(self, *, seed, virtual_time) -> dict[str, Any]: ...
    def observe(self, observation: Observation) -> dict[str, Any]: ...
    def retrieve(self, *, query: str, limit_chars: int, virtual_time, limit_tokens: int | None = None, tokenizer: str | None = None) -> dict[str, Any]: ...
    def maintain(self, *, budget, virtual_time) -> dict[str, Any]: ...
    def session_boundary(self, *, virtual_time) -> dict[str, Any]: ...
    def close(self) -> dict[str, Any]: ...


def check_backend_descriptor(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict) or body.get("protocol") not in SUPPORTED_PROTOCOLS:
        raise AgentTransportError(f"memory backend must declare one of {sorted(SUPPORTED_PROTOCOLS)}")
    caps = body.get("capabilities")
    if not isinstance(caps, dict) or any(caps.get(c) is not True for c in CAPABILITIES):
        raise AgentTransportError("memory backend lacks explicit required capabilities")
    for opt in OPTIONAL_V2_CAPABILITIES:
        if opt in caps and type(caps[opt]) is not bool:
            raise AgentTransportError(f"memory backend capability {opt!r} must be boolean")
    impl = body.get("implementation", {})
    if not isinstance(impl, dict) or any(not impl.get(k) for k in ("name", "version")):
        raise AgentTransportError("memory backend lacks implementation identity")
    if not isinstance(body.get("identity"), dict) or not body["identity"]:
        raise AgentTransportError("memory backend lacks configuration identity")
    return body


def validate_retrieval(
    result: Any,
    limit_chars: int | None,
    *,
    limit_tokens: int | None = None,
    tokenizer: str = DEFAULT_TOKENIZER,
) -> dict[str, Any]:
    if not isinstance(result, dict) or not isinstance(result.get("items"), list) or type(result.get("truncated")) is not bool:
        raise AgentTransportError("retrieve requires items and boolean truncated")
    ids = set()
    for item in result["items"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"] or not isinstance(item.get("content"), str):
            raise AgentTransportError("retrieve items require nonempty id and string content")
        if item["id"] in ids:
            raise AgentTransportError("retrieve returned duplicate receipt ids")
        ids.add(item["id"])
    # The final prompt rendering is bounded separately, including [n] prefixes.
    if limit_chars is not None and sum(len(i["content"]) for i in result["items"]) > limit_chars:
        raise AgentTransportError("retrieve exceeded its requested content budget")
    if limit_tokens is not None:
        total_toks = sum(count_tokens(i["content"], tokenizer) for i in result["items"])
        if total_toks > limit_tokens:
            raise AgentTransportError("retrieve exceeded its requested token budget")
    return result


def validate_artifacts(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict) or not isinstance(result.get("artifacts"), list):
        raise AgentTransportError("export_artifacts requires an artifacts list")
    ids = set()
    for art in result["artifacts"]:
        if (
            not isinstance(art, dict)
            or not isinstance(art.get("artifact_id"), str)
            or not art["artifact_id"]
            or not isinstance(art.get("artifact_type"), str)
            or not art["artifact_type"]
            or not isinstance(art.get("content"), str)
        ):
            raise AgentTransportError("memory artifact requires artifact_id, artifact_type, and string content")
        if art["artifact_id"] in ids:
            raise AgentTransportError("export_artifacts returned duplicate artifact_id")
        ids.add(art["artifact_id"])
    return result


class NullMemoryBackend:
    """B0: current-task working state is owned by SameModelAgent; nothing persists."""

    def __init__(self, *, protocol_version: str = PROTOCOL, capabilities: dict[str, bool] | None = None):
        if protocol_version not in SUPPORTED_PROTOCOLS:
            raise ValueError(f"unsupported backend protocol_version: {protocol_version!r}")
        self.protocol_version = protocol_version
        self.capabilities = capabilities
        self.run_id = None
        self.operations = []

    def describe(self):
        caps = dict.fromkeys(CAPABILITIES, True)
        if self.protocol_version == PROTOCOL_V2:
            if self.capabilities is None:
                caps.update(dict.fromkeys(OPTIONAL_V2_CAPABILITIES - {"artifact_introspection"}, True))
                caps["artifact_introspection"] = False
            else:
                caps.update(self.capabilities)
        return {
            "protocol": self.protocol_version,
            "implementation": {"name": "MIB NullBackend", "version": "0.2.0" if self.protocol_version == PROTOCOL_V2 else "0.1.0"},
            "capabilities": caps,
            "identity": {"memory": "none"},
        }

    def _result(self, operation, **body):
        costs = {"receipts": [], "unreported_stages": [], "accounting_complete": True}
        result = {"accepted": True, "cost_scope": "cumulative_run", "costs": costs, **body}
        self.operations.append({
            "operation": operation,
            "run_id": self.run_id,
            "outcome": "success",
            "costs": costs,
            "cost_scope": "cumulative_run",
            "accepted": True,
            **({"closed": True} if operation == "close" else {}),
        })
        return result

    def reset(self, *, seed, virtual_time):
        if self.run_id is not None:
            raise AdapterLifecycleError("backend reset requires a fresh instance")
        self.run_id = "memory_" + uuid.uuid4().hex
        return self._result("reset")

    def observe(self, observation):
        extra = {"attention_candidates": []} if self.describe()["capabilities"].get("attention") else {}
        return self._result("observe", **extra)

    def retrieve(self, *, query, limit_chars, virtual_time, limit_tokens=None, tokenizer=None):
        return self._result("retrieve", items=[], truncated=False, accounting_complete=True)

    def attention(self, *, virtual_time, observation=None):
        return self._result("attention", candidates=[])

    def expand(self, *, item_ids, limit_chars, virtual_time, limit_tokens=None, tokenizer=None):
        return self._result("expand", items=[], truncated=False, accounting_complete=True)

    def export_state(self, *, virtual_time=None):
        return self._result("export_state", state="{}")

    def restore(self, *, state, virtual_time=None):
        return self._result("restore")

    def export_artifacts(self, *, scope: str = "all", virtual_time=None):
        return self._result("export_artifacts", artifacts=[])

    def inject_artifacts(self, *, artifacts, virtual_time=None):
        ids = [str(a.get("artifact_id") or f"injected-{i}") for i, a in enumerate(artifacts or [])]
        return self._result("inject_artifacts", artifact_ids=ids)

    def maintain(self, *, budget, virtual_time):
        return self._result("maintain")

    def session_boundary(self, *, virtual_time):
        return self._result("session_boundary")

    def close(self):
        return self._result("close")


class _WireMemoryBackendCommon:
    """Shared envelope validation, cost snapshot extraction, and v0.2 operation logic."""

    protocol_version: str
    _negotiated_protocol: str
    run_id: str | None
    operations: list[dict[str, Any]]
    last_costs: dict[str, Any] | None
    _descriptor: dict[str, Any] | None
    _closed: bool
    transport_retries: int

    def _active_protocol(self) -> str:
        return self._negotiated_protocol

    def _active_prefix(self) -> str:
        return PREFIX_BY_PROTOCOL[self._active_protocol()]

    def _transport_exchange(self, *, operation: str, proto: str, request: dict[str, Any], describe: bool) -> bytes:
        raise NotImplementedError

    def _call(self, operation: str, *, body=None, virtual_time=None, describe: bool = False, protocol_override: str | None = None):
        proto = protocol_override or self._active_protocol()
        mib_ver = "0.2" if proto == PROTOCOL_V2 else "0.1"
        request = {
            "mib": mib_ver,
            "protocol": proto,
            "operation": operation,
            "run_id": self.run_id,
            "request_id": "memory_req_" + uuid.uuid4().hex,
            "virtual_time": virtual_time,
            "body": body or {},
        }
        evidence: dict[str, Any] = {
            "operation": operation,
            "run_id": self.run_id,
            "request_id": request["request_id"],
            "request_digest": digest(request),
        }
        max_retries = max(0, int(self.transport_retries)) if operation in READ_ONLY_OPERATIONS else 0
        try:
            attempt = 0
            while True:
                try:
                    raw = self._transport_exchange(operation=operation, proto=proto, request=request, describe=describe)
                    break
                except (AgentTransportError, OSError) as exc:
                    attempt += 1
                    if attempt > max_retries:
                        raise
                    evidence["transport_retries"] = attempt
                    time.sleep(min(1.0, 0.1 * attempt))

            if len(raw) > MAX_HTTP_RESPONSE_BYTES:
                raise AgentTransportError("memory backend response exceeded size bound")
            envelope = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
            sources = [envelope.get("body"), envelope.get("extensions")]
            cost_source = next((source for source in sources if isinstance(source, dict) and "costs" in source), {})
            costs = cost_source.get("costs")
            cost_scope = cost_source.get("cost_scope")
            correlated = all(envelope.get(k) == request.get(k) for k in ("mib", "protocol", "run_id", "request_id"))
            if costs is not None and correlated:
                evidence["costs"] = copy.deepcopy(costs)
                evidence["cost_scope"] = cost_scope
                if cost_scope == "cumulative_run":
                    self.last_costs = copy.deepcopy(costs)
            result = _check_response(
                envelope,
                request,
                PROTOCOL_IDENTITY_FIELDS if describe else ("mib", "protocol", "request_id", "run_id"),
            )
            if not isinstance(result, dict):
                raise AgentTransportError("memory backend body must be an object")
            if not describe:
                if result.get("cost_scope") != "cumulative_run" or not isinstance(result.get("costs"), dict):
                    raise AgentTransportError("backend must return cumulative_run costs (unknown values remain null)")
                costs = result["costs"]
                if (
                    type(costs.get("accounting_complete")) is not bool
                    or not isinstance(costs.get("receipts"), list)
                    or not isinstance(costs.get("unreported_stages"), list)
                ):
                    raise AgentTransportError("invalid backend CostSummary")
                if operation == "close":
                    if result.get("closed") is not True:
                        raise AgentTransportError("close must return closed=true")
                elif operation not in {"retrieve", "expand", "attention", "export_state", "export_artifacts"}:
                    require_accepted(operation, result)
            evidence.update(outcome="success", response_digest=digest(result), cost_scope=result.get("cost_scope"))
            if operation in {"reset", "observe", "maintain", "session_boundary", "restore", "inject_artifacts"}:
                evidence["accepted"] = result.get("accepted")
            if operation == "observe" and isinstance(result.get("attention_candidates"), list):
                evidence["attention_candidates_count"] = len(result["attention_candidates"])
            if operation == "attention":
                cands = result.get("candidates")
                if not isinstance(cands, list):
                    raise AgentTransportError("attention must return a candidates list")
                evidence["candidates_count"] = len(cands)
            if operation == "export_state":
                if not isinstance(result.get("state"), str):
                    raise AgentTransportError("export_state must return string state")
                evidence["state_bytes"] = len(result["state"].encode("utf-8"))
            if operation == "export_artifacts":
                validate_artifacts(result)
                evidence["artifact_count"] = len(result["artifacts"])
            if operation == "close":
                evidence["closed"] = result.get("closed")
            if operation in {"retrieve", "expand"}:
                retrieval_ev: dict[str, Any] = {
                    "items": result.get("items"),
                    "truncated": result.get("truncated"),
                    "limit_chars": request["body"].get("limit_chars"),
                }
                if "limit_tokens" in request["body"]:
                    retrieval_ev["limit_tokens"] = request["body"]["limit_tokens"]
                    retrieval_ev["tokenizer"] = request["body"].get("tokenizer")
                evidence["retrieval"] = retrieval_ev
            return result
        except Exception as exc:
            evidence.update(outcome="failure", error=repr(exc))
            raise AdapterLifecycleError(f"memory backend {operation}: {exc}") from exc
        finally:
            if not describe:
                self.operations.append(evidence)

    def describe(self):
        if self._descriptor is None:
            if self.protocol_version == "auto":
                try:
                    desc = check_backend_descriptor(self._call("describe", describe=True, protocol_override=PROTOCOL_V2))
                    self._negotiated_protocol = desc["protocol"]
                    self._descriptor = desc
                except Exception:
                    desc = check_backend_descriptor(self._call("describe", describe=True, protocol_override=PROTOCOL))
                    self._negotiated_protocol = desc["protocol"]
                    self._descriptor = desc
            else:
                self._descriptor = check_backend_descriptor(self._call("describe", describe=True))
                if self._descriptor["protocol"] != self.protocol_version:
                    self._descriptor = None
                    raise AdapterLifecycleError("backend descriptor differs from the requested protocol")
                self._negotiated_protocol = self._descriptor["protocol"]
        expected = getattr(self, "expected_descriptor_digest", None)
        if expected is not None and digest(self._descriptor) != expected:
            raise AdapterLifecycleError("backend descriptor changed after experiment lock")
        return copy.deepcopy(self._descriptor)

    def reset(self, *, seed, virtual_time):
        if self.run_id is not None:
            raise AdapterLifecycleError("backend reset requires a fresh instance and run id")
        self.describe()
        self.run_id = "memory_" + uuid.uuid4().hex
        return self._call(
            "reset",
            body={"mode": "fresh", "seed": seed, "virtual_time": virtual_time},
            virtual_time=virtual_time,
        )

    def observe(self, observation: Observation):
        return self._call("observe", body={"observation": asdict(observation)}, virtual_time=observation.virtual_time)

    def retrieve(self, *, query, limit_chars, virtual_time, limit_tokens=None, tokenizer=None):
        req_body: dict[str, Any] = {"query": query, "limit_chars": limit_chars}
        if limit_tokens is not None:
            req_body["limit_tokens"] = int(limit_tokens)
            req_body["tokenizer"] = str(tokenizer or DEFAULT_TOKENIZER)
        result = self._call("retrieve", body=req_body, virtual_time=virtual_time)
        try:
            return validate_retrieval(
                result,
                limit_chars,
                limit_tokens=limit_tokens,
                tokenizer=str(tokenizer or DEFAULT_TOKENIZER),
            )
        except Exception as exc:
            self.operations[-1].update(outcome="failure", error=repr(exc))
            raise AdapterLifecycleError(f"memory backend retrieve: {exc}") from exc

    def attention(self, *, virtual_time, observation=None):
        if self._active_protocol() != PROTOCOL_V2:
            raise AdapterLifecycleError("attention requires mib-memory-backend/0.2")
        body: dict[str, Any] = {"virtual_time": virtual_time}
        if observation is not None:
            body["observation"] = asdict(observation) if isinstance(observation, Observation) else observation
        return self._call("attention", body=body, virtual_time=virtual_time)

    def expand(self, *, item_ids, limit_chars, virtual_time, limit_tokens=None, tokenizer=None):
        if self._active_protocol() != PROTOCOL_V2:
            raise AdapterLifecycleError("expand requires mib-memory-backend/0.2")
        ids = [str(i) for i in item_ids if str(i)]
        req_body: dict[str, Any] = {"item_ids": ids, "limit_chars": limit_chars}
        if limit_tokens is not None:
            req_body["limit_tokens"] = int(limit_tokens)
            req_body["tokenizer"] = str(tokenizer or DEFAULT_TOKENIZER)
        result = self._call("expand", body=req_body, virtual_time=virtual_time)
        try:
            return validate_retrieval(
                result,
                limit_chars,
                limit_tokens=limit_tokens,
                tokenizer=str(tokenizer or DEFAULT_TOKENIZER),
            )
        except Exception as exc:
            self.operations[-1].update(outcome="failure", error=repr(exc))
            raise AdapterLifecycleError(f"memory backend expand: {exc}") from exc

    def export_state(self, *, virtual_time=None):
        if self._active_protocol() != PROTOCOL_V2:
            raise AdapterLifecycleError("export_state requires mib-memory-backend/0.2")
        return self._call("export_state", body={}, virtual_time=virtual_time)

    def restore(self, *, state, virtual_time=None):
        if self._active_protocol() != PROTOCOL_V2:
            raise AdapterLifecycleError("restore requires mib-memory-backend/0.2")
        if not isinstance(state, str):
            raise AdapterLifecycleError("restore state must be a string")
        return self._call("restore", body={"state": state}, virtual_time=virtual_time)

    def export_artifacts(self, *, scope: str = "all", virtual_time=None):
        if self._active_protocol() != PROTOCOL_V2:
            raise AdapterLifecycleError("export_artifacts requires mib-memory-backend/0.2")
        return self._call("export_artifacts", body={"scope": scope}, virtual_time=virtual_time)

    def inject_artifacts(self, *, artifacts, virtual_time=None):
        if self._active_protocol() != PROTOCOL_V2:
            raise AdapterLifecycleError("inject_artifacts requires mib-memory-backend/0.2")
        if not isinstance(artifacts, list):
            raise AdapterLifecycleError("inject_artifacts requires a list of artifact objects")
        return self._call("inject_artifacts", body={"artifacts": artifacts}, virtual_time=virtual_time)

    def maintain(self, *, budget, virtual_time):
        return self._call("maintain", body={"budget": budget}, virtual_time=virtual_time)

    def session_boundary(self, *, virtual_time):
        return self._call("session_boundary", virtual_time=virtual_time)

    def close(self):
        if not self.run_id or self._closed:
            return {"accepted": True}
        result = self._call("close", body={"reason": "run_complete"})
        self._closed = True
        return result

    def evidence(self):
        return {
            "descriptor": self._descriptor,
            "operations": copy.deepcopy(self.operations),
            "cost_scope": "cumulative_run",
            "costs": copy.deepcopy(self.last_costs),
            "accounting_complete": bool(self.last_costs and self.last_costs.get("accounting_complete")),
        }


class HttpMemoryBackend(_WireMemoryBackendCommon):
    """Bounded, correlated HTTP for mib-memory-backend/0.1 and 0.2."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 120.0,
        api_key_env: str | None = None,
        allow_remote_http: bool = False,
        protocol_version: str = PROTOCOL,
        in_memory_handler: Any = None,
        transport_retries: int = 1,
    ):
        parsed = urllib.parse.urlparse(base_url)
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("backend URL must be an HTTP(S) origin without credentials/query/fragment")
        if not local and (not allow_remote_http or parsed.scheme != "https"):
            raise ValueError("remote backend requires explicit allow_remote_http and HTTPS")
        if timeout_seconds <= 0:
            raise ValueError("backend timeout must be positive")
        if protocol_version not in SUPPORTED_PROTOCOLS and protocol_version != "auto":
            raise ValueError(f"unsupported protocol_version: {protocol_version!r}")
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.protocol_version = protocol_version
        self._negotiated_protocol = PROTOCOL if protocol_version == "auto" else protocol_version
        self.in_memory_handler = in_memory_handler
        self.transport_retries = int(transport_retries)
        self.headers = {"Content-Type": "application/json"}
        if api_key_env:
            token = os.environ.get(api_key_env)
            if not token:
                raise ValueError(f"missing backend token environment variable {api_key_env}")
            self.headers["Authorization"] = "Bearer " + token
        self.opener = urllib.request.build_opener(_NoRedirectHandler)
        self.run_id = None
        self.operations: list[dict[str, Any]] = []
        self.last_costs = None
        self._descriptor = None
        self._closed = False

    def _send_http(self, *, path: str, method: str, data: bytes | None) -> bytes:
        if self.in_memory_handler is not None:
            from .server import invoke_http_handler

            status, _, raw = invoke_http_handler(
                self.in_memory_handler,
                method=method,
                path=path,
                body=data or b"",
                headers=self.headers,
            )
            if status >= 400:
                raise AgentTransportError(f"HTTP {status}: {raw.decode('utf-8', 'replace')[:512]}")
            return raw
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=self.headers,
            method=method,
        )
        with self.opener.open(req, timeout=self.timeout_seconds) as response:
            raw = response.read(MAX_HTTP_RESPONSE_BYTES + 1)
        return raw

    def _transport_exchange(self, *, operation: str, proto: str, request: dict[str, Any], describe: bool) -> bytes:
        prefix = PREFIX_BY_PROTOCOL[proto]
        data = None if describe else json.dumps(request, ensure_ascii=False).encode("utf-8")
        return self._send_http(path=prefix + "/" + operation, method="GET" if describe else "POST", data=data)


class StdioMemoryBackend(_WireMemoryBackendCommon):
    """Sandboxed JSONL stdio transport for mib-memory-backend/0.1 and 0.2.

    Enables running external Track A memory backends inside network-isolated
    Linux bwrap/unshare/OCI sandboxes without trusting remote HTTP state isolation.
    """

    def __init__(
        self,
        command: list[str],
        *,
        timeout_seconds: float = 120.0,
        protocol_version: str = "auto",
        sandbox_policy: SandboxPolicy | None = None,
        env: dict[str, str] | None = None,
        stage: list[dict[str, str]] | None = None,
        persistent: bool = False,
        transport_retries: int = 0,
    ):
        if timeout_seconds <= 0:
            raise ValueError("backend timeout must be positive")
        if protocol_version not in SUPPORTED_PROTOCOLS and protocol_version != "auto":
            raise ValueError(f"unsupported protocol_version: {protocol_version!r}")
        self.command = list(command)
        self.timeout_seconds = float(timeout_seconds)
        self.protocol_version = protocol_version
        self._negotiated_protocol = PROTOCOL_V2 if protocol_version == "auto" else protocol_version
        self.persistent = bool(persistent)
        self.transport_retries = int(transport_retries)
        self.sandbox: SandboxProcess = spawn_sandboxed_stdio(self.command, policy=sandbox_policy, env=env, stage=stage)
        self.proc = self.sandbox.process
        self.run_id = None
        self.operations: list[dict[str, Any]] = []
        self.last_costs = None
        self._descriptor = None
        self._closed = False
        self._stderr_tail: collections.deque[str] = collections.deque()
        self._stderr_len = 0
        self._stderr_lock = threading.Lock()
        if self.proc.stderr is not None:
            threading.Thread(target=self._drain_stderr, daemon=True).start()

    def _drain_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        try:
            for chunk in iter(lambda: stream.read(4096), ""):
                if not chunk:
                    break
                with self._stderr_lock:
                    self._stderr_tail.append(chunk)
                    self._stderr_len += len(chunk)
                    while self._stderr_len > MAX_STDERR_TAIL_CHARS and self._stderr_tail:
                        self._stderr_len -= len(self._stderr_tail.popleft())
        except Exception:
            return

    def _stderr_snapshot(self) -> str:
        with self._stderr_lock:
            return "".join(self._stderr_tail)[-2000:]

    def _transport_exchange(self, *, operation: str, proto: str, request: dict[str, Any], describe: bool) -> bytes:
        if self.proc.poll() is not None:
            raise AgentTransportError(f"stdio MemoryBackend exited with code {self.proc.returncode}: {self._stderr_snapshot()}")
        line = json.dumps(request, separators=(",", ":"), ensure_ascii=False)
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        if hasattr(self.proc.stdout, "fileno"):
            ready, _, _ = select.select([self.proc.stdout], [], [], self.timeout_seconds)
            if not ready:
                self.sandbox.terminate()
                raise TimeoutError(f"stdio MemoryBackend timed out after {self.timeout_seconds}s")
        response_line = self.proc.stdout.readline(MAX_RESPONSE_CHARS)
        if not response_line:
            raise AgentTransportError(f"stdio MemoryBackend closed output: {self._stderr_snapshot()}")
        if not response_line.endswith("\n") and len(response_line) >= MAX_RESPONSE_CHARS:
            raise AgentTransportError(f"stdio MemoryBackend response exceeded {MAX_RESPONSE_CHARS} characters")
        return response_line.encode("utf-8")

    def close(self):
        try:
            return super().close()
        finally:
            if not self.persistent:
                self.sandbox.terminate()

    def shutdown(self) -> None:
        self.sandbox.terminate()
