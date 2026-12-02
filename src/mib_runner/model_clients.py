from __future__ import annotations

import collections
import json
import math
import os
import select
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

MAX_SUBPROCESS_RESPONSE_CHARS = 8 * 1024 * 1024
RETRYABLE_HTTP_STATUSES = frozenset({429, 502, 503, 504})
TOKEN_BREAKDOWN_FIELDS = (
    "uncached_input_tokens",
    "cached_input_tokens",
    "cache_creation_input_tokens",
    "reasoning_tokens",
    "visible_output_tokens",
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects.

    urllib replays the original headers on a redirect, so a model endpoint that
    answers 302 would receive—and could forward—the Authorization bearer token
    to a host the operator never configured.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        raise RuntimeError(f"model endpoint attempted a redirect to {newurl!r}; refusing to follow")


def _require_secure_endpoint(endpoint: str) -> None:
    """Bearer credentials may only leave the host over TLS."""
    parsed = urllib.parse.urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" or host in {"localhost", "127.0.0.1", "::1"}:
        return
    raise RuntimeError(
        f"refusing to send model credentials to non-local plaintext endpoint {endpoint!r}; use https"
    )


def _open_no_redirect(req, timeout: float, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    opener = urllib.request.build_opener(_NoRedirectHandler)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise RuntimeError(f"model response exceeded {max_bytes} bytes")
    return raw


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def normalize_usage(raw_usage: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize provider token telemetry without fabricating unreported fields.

    Separates uncached vs cached prompt tokens and reasoning vs visible output
    tokens across OpenAI-compatible, Anthropic-style, and Gemini-style usage
    objects so Quality-Cost Frontier comparisons are not confounded by implicit
    prompt caching or hidden reasoning tokens.
    """
    if not isinstance(raw_usage, dict):
        return {}
    usage = dict(raw_usage)
    prompt_details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    if not isinstance(prompt_details, dict):
        prompt_details = {}
    if not isinstance(completion_details, dict):
        completion_details = {}

    cached = _int_or_none(usage.get("cached_input_tokens"))
    if cached is None:
        cached = _int_or_none(prompt_details.get("cached_tokens"))
    if cached is None:
        cached = _int_or_none(usage.get("cache_read_input_tokens"))
    if cached is None:
        cached = _int_or_none(usage.get("cachedContentTokenCount"))
    if cached is not None:
        usage["cached_input_tokens"] = cached

    cache_creation = _int_or_none(usage.get("cache_creation_input_tokens"))
    if cache_creation is not None:
        usage["cache_creation_input_tokens"] = cache_creation

    uncached = _int_or_none(usage.get("uncached_input_tokens"))
    anthropic_split = (
        ("cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage)
        and _int_or_none(usage.get("input_tokens")) is not None
        and "prompt_tokens" not in usage
    )
    if uncached is None:
        if anthropic_split:
            # Anthropic reports uncached input_tokens separately from cache_read/cache_creation.
            uncached = _int_or_none(usage.get("input_tokens"))
        elif cached is not None:
            total_in = (
                _int_or_none(usage.get("prompt_tokens"))
                or _int_or_none(usage.get("promptTokenCount"))
                or _int_or_none(usage.get("input_tokens"))
            )
            if total_in is not None:
                uncached = max(0, total_in - cached)
    if uncached is not None:
        usage["uncached_input_tokens"] = uncached

    if anthropic_split and uncached is not None:
        usage["input_tokens"] = uncached + (cached or 0) + (cache_creation or 0)
    elif _int_or_none(usage.get("input_tokens")) is None:
        in_alias = _int_or_none(usage.get("prompt_tokens"))
        if in_alias is None:
            in_alias = _int_or_none(usage.get("promptTokenCount"))
        if in_alias is not None:
            usage["input_tokens"] = in_alias

    reasoning = _int_or_none(usage.get("reasoning_tokens"))
    if reasoning is None:
        reasoning = _int_or_none(completion_details.get("reasoning_tokens"))
    if reasoning is None:
        reasoning = _int_or_none(usage.get("thoughtsTokenCount"))
    if reasoning is not None:
        usage["reasoning_tokens"] = reasoning

    visible_out = _int_or_none(usage.get("visible_output_tokens"))
    if visible_out is None:
        if _int_or_none(usage.get("candidatesTokenCount")) is not None:
            visible_out = _int_or_none(usage.get("candidatesTokenCount"))
        elif reasoning is not None:
            total_out = (
                _int_or_none(usage.get("completion_tokens"))
                or _int_or_none(usage.get("output_tokens"))
            )
            if total_out is not None:
                visible_out = max(0, total_out - reasoning)
        elif _int_or_none(usage.get("output_tokens")) is not None and anthropic_split:
            visible_out = _int_or_none(usage.get("output_tokens"))
    if visible_out is not None:
        usage["visible_output_tokens"] = visible_out

    if _int_or_none(usage.get("output_tokens")) is None:
        out_alias = _int_or_none(usage.get("completion_tokens"))
        if out_alias is None and _int_or_none(usage.get("candidatesTokenCount")) is not None:
            out_alias = _int_or_none(usage.get("candidatesTokenCount")) + (reasoning or 0)
        if out_alias is not None:
            usage["output_tokens"] = out_alias
    return usage


def _retry_delay(attempt: int, retry_after: str | None, base_s: float, max_s: float) -> float:
    if retry_after is not None:
        try:
            parsed = float(str(retry_after).strip())
            if math.isfinite(parsed) and parsed >= 0:
                return min(max_s, parsed)
        except ValueError:
            pass
    return min(max_s, max(0.0, base_s) * (2 ** attempt))


def _open_with_retry(
    req: urllib.request.Request,
    *,
    timeout: float,
    max_retries: int = 3,
    backoff_s: float = 0.5,
    max_backoff_s: float = 16.0,
    max_bytes: int = 16 * 1024 * 1024,
    sleeper: Callable[[float], None] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """POST/GET with bounded exponential backoff on 429/502/503/504 and transient socket errors."""
    sleep_fn = sleeper or time.sleep
    recovered: list[int | str] = []
    retries = max(0, int(max_retries))
    for attempt in range(retries + 1):
        try:
            raw = _open_no_redirect(req, timeout, max_bytes=max_bytes)
            meta = {"http_retries": len(recovered), "recovered_http_statuses": recovered} if recovered else {}
            return raw, meta
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:2000]
            if exc.code in RETRYABLE_HTTP_STATUSES and attempt < retries:
                recovered.append(int(exc.code))
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                sleep_fn(_retry_delay(attempt, retry_after, backoff_s, max_backoff_s))
                continue
            raise RuntimeError(f"model HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt < retries:
                recovered.append("transport")
                sleep_fn(_retry_delay(attempt, None, backoff_s, max_backoff_s))
                continue
            raise
    raise RuntimeError("unreachable")



@dataclass(slots=True)
class ModelCompletion:
    text: str
    usage: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


class ModelClient(Protocol):
    def identity(self) -> dict[str, Any]: ...
    def complete(self, *, messages: list[dict[str, str]], parameters: dict[str, Any], request_id: str) -> ModelCompletion: ...
    def close(self) -> None: ...


class HttpJsonModelClient:
    """Provider-neutral stateless HTTP JSON model adapter.

    Request contract:
      {"model": <id>, "messages": [...], "parameters": {...}, "request_id": "..."}

    Response contract:
      {"text": "...", "usage": {...}, "metadata": {...}}

    This intentionally avoids provider-specific conversational state.
    """

    def __init__(self, *, endpoint: str, model_id: str, timeout_s: float = 120.0,
                 headers: dict[str, str] | None = None, api_key_env: str | None = None,
                 max_http_retries: int = 3, retry_backoff_s: float = 0.5,
                 retry_max_backoff_s: float = 16.0) -> None:
        self.endpoint = endpoint
        self.model_id = model_id
        self.timeout_s = timeout_s
        self.max_http_retries = max(0, int(max_http_retries))
        self.retry_backoff_s = float(retry_backoff_s)
        self.retry_max_backoff_s = float(retry_max_backoff_s)
        self.headers = dict(headers or {})
        if api_key_env:
            token = os.environ.get(api_key_env)
            if not token:
                raise RuntimeError(f"missing model API key environment variable: {api_key_env}")
            if "Authorization" in self.headers:
                raise RuntimeError(
                    "model config sets both api_key_env and an explicit Authorization header; "
                    "remove one so the credential in use is unambiguous"
                )
            _require_secure_endpoint(endpoint)
            self.headers["Authorization"] = f"Bearer {token}"

    def identity(self) -> dict[str, Any]:
        return {"client": "http_json", "model_id": self.model_id, "endpoint": self.endpoint}

    def complete(self, *, messages: list[dict[str, str]], parameters: dict[str, Any], request_id: str) -> ModelCompletion:
        body = json.dumps({
            "model": self.model_id,
            "messages": messages,
            "parameters": parameters,
            "request_id": request_id,
        }, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", **self.headers}
        req = urllib.request.Request(self.endpoint, data=body, headers=headers, method="POST")
        raw, retry_meta = _open_with_retry(
            req,
            timeout=self.timeout_s,
            max_retries=self.max_http_retries,
            backoff_s=self.retry_backoff_s,
            max_backoff_s=self.retry_max_backoff_s,
        )
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
            raise RuntimeError("model endpoint must return an object containing string field 'text'")
        metadata = dict(payload.get("metadata") or {})
        metadata.update(retry_meta)
        return ModelCompletion(
            text=payload["text"],
            usage=normalize_usage(payload.get("usage")),
            metadata=metadata,
        )

    def close(self) -> None:
        return None


class OpenAICompatibleChatClient:
    """Minimal OpenAI-compatible chat-completions adapter.

    The endpoint is fully configurable; no provider session is used. The client
    sends independent requests and extracts choices[0].message.content.
    """

    def __init__(self, *, endpoint: str, model_id: str, timeout_s: float = 120.0,
                 api_key_env: str | None = None, headers: dict[str, str] | None = None,
                 max_http_retries: int = 3, retry_backoff_s: float = 0.5,
                 retry_max_backoff_s: float = 16.0) -> None:
        self.endpoint = endpoint
        self.model_id = model_id
        self.timeout_s = timeout_s
        self.max_http_retries = max(0, int(max_http_retries))
        self.retry_backoff_s = float(retry_backoff_s)
        self.retry_max_backoff_s = float(retry_max_backoff_s)
        self.headers = dict(headers or {})
        if api_key_env:
            token = os.environ.get(api_key_env)
            if not token:
                raise RuntimeError(f"missing model API key environment variable: {api_key_env}")
            if "Authorization" in self.headers:
                raise RuntimeError(
                    "model config sets both api_key_env and an explicit Authorization header; "
                    "remove one so the credential in use is unambiguous"
                )
            _require_secure_endpoint(endpoint)
            self.headers["Authorization"] = f"Bearer {token}"

    def identity(self) -> dict[str, Any]:
        return {"client": "openai_compatible_chat", "model_id": self.model_id, "endpoint": self.endpoint}

    def complete(self, *, messages: list[dict[str, str]], parameters: dict[str, Any], request_id: str) -> ModelCompletion:
        payload: dict[str, Any] = {"model": self.model_id, "messages": messages, **parameters}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "X-MIB-Request-ID": request_id, **self.headers}
        req = urllib.request.Request(self.endpoint, data=body, headers=headers, method="POST")
        raw, retry_meta = _open_with_retry(
            req,
            timeout=self.timeout_s,
            max_retries=self.max_http_retries,
            backoff_s=self.retry_backoff_s,
            max_backoff_s=self.retry_max_backoff_s,
        )
        out = json.loads(raw.decode("utf-8"))
        try:
            text = out["choices"][0]["message"]["content"]
        except Exception as exc:
            raise RuntimeError("invalid OpenAI-compatible response: expected choices[0].message.content") from exc
        if not isinstance(text, str):
            raise RuntimeError("model content is not a string")
        metadata = {"response_id": out.get("id"), **retry_meta}
        return ModelCompletion(text=text, usage=normalize_usage(out.get("usage")), metadata=metadata)

    def close(self) -> None:
        return None


class SubprocessJsonlModelClient:
    """Persistent JSONL subprocess model adapter for local servers/wrappers."""

    def __init__(self, *, command: list[str], model_id: str, cwd: str | None = None,
                 env: dict[str, str] | None = None, timeout_s: float = 120.0) -> None:
        self.command = list(command)
        self.model_id = model_id
        self.timeout_s = float(timeout_s)
        child_env = os.environ.copy()
        child_env.update(env or {})
        self.proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=cwd,
            env=child_env,
        )
        self._lock = threading.Lock()
        # stderr must be drained continuously: a chatty local model server fills
        # the pipe buffer and blocks while we block reading stdout, deadlocking
        # a multi-thousand-call calibration run.
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=256)
        if self.proc.stderr is not None:
            threading.Thread(target=self._drain_stderr, daemon=True).start()

    def _drain_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        try:
            for line in stream:
                self._stderr_tail.append(line)
        except Exception:
            return

    def _stderr_snapshot(self) -> str:
        return "".join(self._stderr_tail)[-2000:]

    def identity(self) -> dict[str, Any]:
        return {"client": "subprocess_jsonl", "model_id": self.model_id, "command": self.command}

    def complete(self, *, messages: list[dict[str, str]], parameters: dict[str, Any], request_id: str) -> ModelCompletion:
        if not self.proc.stdin or not self.proc.stdout:
            raise RuntimeError("model subprocess pipes unavailable")
        req = {"model": self.model_id, "messages": messages, "parameters": parameters, "request_id": request_id}
        with self._lock:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"model subprocess exited with code {self.proc.returncode}: {self._stderr_snapshot()}"
                )
            self.proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            # Bounded wait: a wedged local model server must fail the run rather
            # than hang it forever.
            if hasattr(self.proc.stdout, "fileno"):
                ready, _, _ = select.select([self.proc.stdout], [], [], self.timeout_s)
                if not ready:
                    raise TimeoutError(f"model subprocess timed out after {self.timeout_s}s")
            line = self.proc.stdout.readline(MAX_SUBPROCESS_RESPONSE_CHARS)
        if not line:
            raise RuntimeError(f"model subprocess exited without response: {self._stderr_snapshot()}")
        if not line.endswith("\n") and len(line) >= MAX_SUBPROCESS_RESPONSE_CHARS:
            raise RuntimeError(f"model subprocess response exceeded {MAX_SUBPROCESS_RESPONSE_CHARS} characters")
        out = json.loads(line)
        if "error" in out:
            raise RuntimeError(f"model subprocess error: {out['error']}")
        if not isinstance(out.get("text"), str):
            raise RuntimeError("subprocess model response requires string field 'text'")
        return ModelCompletion(out["text"], normalize_usage(out.get("usage")), dict(out.get("metadata") or {}))

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.write(json.dumps({"operation": "close"}) + "\n")
                    self.proc.stdin.flush()
            except Exception:
                pass
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=2)
                except Exception:
                    pass


class DeterministicStubModelClient:
    """Engineering-only model stub.

    It is deliberately small and never eligible for empirical release. It
    validates prompt construction, stateless calls, JSON parsing, and tool-loop
    plumbing without pretending to be a real LLM.
    """

    def __init__(self, *, model_id: str = "mib-deterministic-stub/0.1") -> None:
        self.model_id = model_id

    def identity(self) -> dict[str, Any]:
        return {"client": "deterministic_stub", "model_id": self.model_id, "empirical": False}

    def complete(self, *, messages: list[dict[str, str]], parameters: dict[str, Any], request_id: str) -> ModelCompletion:
        user = messages[-1]["content"] if messages else ""
        # A deliberately tiny smoke-test vocabulary.
        if "MODE: RESPONSE" in user:
            if "access code" in user.casefold():
                import re
                m = re.findall(r"\b[A-Z][A-Z0-9]{1,12}-\d{1,5}\b", user)
                answer = m[-1] if m else "unknown"
                return ModelCompletion(json.dumps({"type": "message", "content": answer}))
            return ModelCompletion(json.dumps({"type": "abstention", "content": "unknown"}))
        if "MODE: ACTION" in user:
            if "smoke.set_flag" in user and "\"flag\": true" not in user:
                return ModelCompletion(json.dumps({"type": "tool_call", "tool": "smoke.set_flag", "arguments": {"flag": True}}))
            return ModelCompletion(json.dumps({"type": "final", "content": "done"}))
        return ModelCompletion(json.dumps({"type": "abstention", "content": "unknown"}))

    def close(self) -> None:
        return None


def build_model_client(config: dict[str, Any]) -> ModelClient:
    kind = config.get("client")
    model_id = config.get("model_id") or ""
    if not model_id:
        raise ValueError("model.model_id is required")
    if kind == "http_json":
        return HttpJsonModelClient(
            endpoint=config["endpoint"], model_id=model_id,
            timeout_s=float(config.get("timeout_s", 120)),
            headers=dict(config.get("headers") or {}), api_key_env=config.get("api_key_env"),
            max_http_retries=int(config.get("max_http_retries", 3)),
            retry_backoff_s=float(config.get("retry_backoff_s", 0.5)),
            retry_max_backoff_s=float(config.get("retry_max_backoff_s", 16.0)),
        )
    if kind == "openai_compatible_chat":
        return OpenAICompatibleChatClient(
            endpoint=config["endpoint"], model_id=model_id,
            timeout_s=float(config.get("timeout_s", 120)),
            api_key_env=config.get("api_key_env"), headers=dict(config.get("headers") or {}),
            max_http_retries=int(config.get("max_http_retries", 3)),
            retry_backoff_s=float(config.get("retry_backoff_s", 0.5)),
            retry_max_backoff_s=float(config.get("retry_max_backoff_s", 16.0)),
        )
    if kind == "subprocess_jsonl":
        return SubprocessJsonlModelClient(
            command=list(config["command"]), model_id=model_id,
            cwd=config.get("cwd"), env=dict(config.get("env") or {}),
        )
    if kind == "deterministic_stub":
        return DeterministicStubModelClient(model_id=model_id)
    raise ValueError(f"unsupported model client: {kind!r}")
