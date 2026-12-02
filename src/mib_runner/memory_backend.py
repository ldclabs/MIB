"""Track A runtime memory seam (mib-memory-backend/0.1 and 0.2).

The evaluator owns the business model, prompt, tools and action loop. A backend
only stores lived observations, returns memory context, optionally provides
active cognitive signals (attention candidates, graph expansion, persisted
state snapshots), and manages its lifecycle.
"""
from __future__ import annotations

import copy
import json
import os
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict
from typing import Any, Protocol

from .adapter_contract import AdapterLifecycleError, digest, require_accepted
from .tokenizer import DEFAULT_TOKENIZER, count_tokens
from .transports import (
    AgentTransportError,
    MAX_HTTP_RESPONSE_BYTES,
    _NoRedirectHandler,
    _check_response,
    PROTOCOL_IDENTITY_FIELDS,
)
from .types import Observation

PROTOCOL = "mib-memory-backend/0.1"
PROTOCOL_V2 = "mib-memory-backend/0.2"
SUPPORTED_PROTOCOLS = frozenset({PROTOCOL, PROTOCOL_V2})
PREFIX = "/mib-memory/v0.1"
PREFIX_V2 = "/mib-memory/v0.2"
PREFIX_BY_PROTOCOL = {PROTOCOL: PREFIX, PROTOCOL_V2: PREFIX_V2}
CAPABILITIES = ("observe", "retrieve", "maintenance", "session_boundary", "virtual_time", "run_isolation")
OPTIONAL_V2_CAPABILITIES = frozenset({"attention", "expand", "persisted_state", "token_budget"})
V1_OPERATIONS = frozenset({"reset", "observe", "retrieve", "maintain", "session_boundary", "close"})
V2_OPERATIONS = V1_OPERATIONS | frozenset({"attention", "expand", "export_state", "restore"})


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
            caps.update(dict.fromkeys(OPTIONAL_V2_CAPABILITIES, True) if self.capabilities is None else self.capabilities)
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

    def maintain(self, *, budget, virtual_time):
        return self._result("maintain")

    def session_boundary(self, *, virtual_time):
        return self._result("session_boundary")

    def close(self):
        return self._result("close")


class HttpMemoryBackend:
    """Bounded, correlated HTTP for mib-memory-backend/0.1 and 0.2.

    Supports an optional ``in_memory_handler`` (a ``BaseHTTPRequestHandler``
    subclass) for socket-free in-process testing in restricted sandboxes.
    """
    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 120.0,
        api_key_env: str | None = None,
        allow_remote_http: bool = False,
        protocol_version: str = PROTOCOL,
        in_memory_handler: Any = None,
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

    def _active_protocol(self) -> str:
        return self._negotiated_protocol

    def _active_prefix(self) -> str:
        return PREFIX_BY_PROTOCOL[self._active_protocol()]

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

    def _call(self, operation, *, body=None, virtual_time=None, describe=False, protocol_override: str | None = None):
        proto = protocol_override or self._active_protocol()
        prefix = PREFIX_BY_PROTOCOL[proto]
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
        evidence = {
            "operation": operation,
            "run_id": self.run_id,
            "request_id": request["request_id"],
            "request_digest": digest(request),
        }
        data = None if describe else json.dumps(request, ensure_ascii=False).encode("utf-8")
        try:
            raw = self._send_http(path=prefix + "/" + operation, method="GET" if describe else "POST", data=data)
            if len(raw) > MAX_HTTP_RESPONSE_BYTES:
                raise AgentTransportError("memory backend response exceeded size bound")
            envelope = json.loads(raw)
            # Preserve cumulative accounting even when the operation itself fails.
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
                elif operation not in {"retrieve", "expand", "attention", "export_state"}:
                    require_accepted(operation, result)
            evidence.update(outcome="success", response_digest=digest(result), cost_scope=result.get("cost_scope"))
            if operation in {"reset", "observe", "maintain", "session_boundary", "restore"}:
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
