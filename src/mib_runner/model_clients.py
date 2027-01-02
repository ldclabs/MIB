from __future__ import annotations

import copy
import json
import math
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .jsonl_pipe import JsonlPipe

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
            total_in = next((usage[k] for k in ("prompt_tokens", "promptTokenCount", "input_tokens")
                             if _int_or_none(usage.get(k)) is not None), None)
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
        reasoning = _int_or_none(completion_details.get("thinking_tokens"))
    if reasoning is None:
        reasoning = _int_or_none(usage.get("thoughtsTokenCount"))
    if reasoning is not None:
        usage["reasoning_tokens"] = reasoning

    visible_out = _int_or_none(usage.get("visible_output_tokens"))
    if visible_out is None:
        if _int_or_none(usage.get("candidatesTokenCount")) is not None:
            visible_out = _int_or_none(usage.get("candidatesTokenCount"))
        elif reasoning is not None:
            total_out = next((usage[k] for k in ("completion_tokens", "output_tokens")
                              if _int_or_none(usage.get(k)) is not None), None)
            if total_out is not None:
                visible_out = max(0, total_out - reasoning)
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
            with exc:
                detail = exc.read(2000).decode("utf-8", errors="replace")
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


def _normalize_gemini_thinking_config(raw: dict[str, Any]) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    for k, v in raw.items():
        if v is None:
            continue
        if k in {"includeThoughts", "include_thoughts"}:
            cfg["includeThoughts"] = bool(v)
        elif k in {"thinkingBudget", "thinking_budget"}:
            cfg["thinkingBudget"] = int(v)
        elif k in {"thinkingLevel", "thinking_level"}:
            cfg["thinkingLevel"] = str(v).strip().upper()
        else:
            cfg[k] = v
    return cfg


def _resolve_gemini_endpoint(endpoint: str, model_id: str) -> str:
    parsed = urllib.parse.urlparse(endpoint)
    query_keys = {k.lower() for k, _ in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)}
    if "key" in query_keys:
        raise RuntimeError(
            "refusing Gemini endpoint with URL query parameter 'key'; use api_key_env or headers instead"
        )
    if ":generateContent" in parsed.path or ":streamGenerateContent" in parsed.path:
        return endpoint
    base = endpoint.rstrip("/")
    quoted_model = urllib.parse.quote(model_id.removeprefix("models/"), safe="")
    if base.endswith(f"/{quoted_model}"):
        return f"{base}:generateContent"
    return f"{base}/{quoted_model}:generateContent"


class GeminiGenerateContentClient:
    """Stateless native Google Gemini GenerateContent REST adapter.

    Calls ``POST {endpoint}/{model_id}:generateContent`` with ``x-goog-api-key``
    authentication, translates ``system`` messages into ``systemInstruction``,
    maps MIB JSON output modes to ``responseMimeType: "application/json"`` (and
    ``responseJsonSchema`` when requested), supports optional ``thinkingConfig``,
    strips reasoning ``thought: true`` parts from visible output text, and
    records full ``promptTokenCount`` / ``cachedContentTokenCount`` /
    ``thoughtsTokenCount`` / ``candidatesTokenCount`` usage telemetry.
    """

    def __init__(self, *, endpoint: str, model_id: str, timeout_s: float = 120.0,
                 api_key_env: str | None = None, headers: dict[str, str] | None = None,
                 thinking_config: dict[str, Any] | None = None,
                 max_http_retries: int = 3, retry_backoff_s: float = 0.5,
                 retry_max_backoff_s: float = 16.0) -> None:
        self.model_id = model_id
        self.endpoint = _resolve_gemini_endpoint(endpoint, model_id)
        self.timeout_s = timeout_s
        self.max_http_retries = max(0, int(max_http_retries))
        self.retry_backoff_s = float(retry_backoff_s)
        self.retry_max_backoff_s = float(retry_max_backoff_s)
        self.thinking_config = (
            _normalize_gemini_thinking_config(thinking_config)
            if isinstance(thinking_config, dict)
            else None
        )
        self.headers = dict(headers or {})
        if api_key_env:
            token = os.environ.get(api_key_env)
            if not token:
                raise RuntimeError(f"missing model API key environment variable: {api_key_env}")
            lower_headers = {k.lower() for k in self.headers}
            if "x-goog-api-key" in lower_headers or "authorization" in lower_headers:
                raise RuntimeError(
                    "model config sets both api_key_env and an explicit auth header; "
                    "remove one so the credential in use is unambiguous"
                )
            _require_secure_endpoint(self.endpoint)
            self.headers["x-goog-api-key"] = token

    def identity(self) -> dict[str, Any]:
        return {"client": "gemini_generate_content", "model_id": self.model_id, "endpoint": self.endpoint}

    def _build_generation_config(self, parameters: dict[str, Any]) -> dict[str, Any]:
        gen: dict[str, Any] = {}
        raw_gen = parameters.get("generationConfig") or parameters.get("generation_config")
        if isinstance(raw_gen, dict):
            gen.update(copy.deepcopy(raw_gen))

        if parameters.get("temperature") is not None:
            gen["temperature"] = float(parameters["temperature"])
        for key in ("maxOutputTokens", "max_output_tokens", "max_tokens"):
            if parameters.get(key) is not None:
                gen["maxOutputTokens"] = int(parameters[key])
                break
        for key in ("topP", "top_p"):
            if parameters.get(key) is not None:
                gen["topP"] = float(parameters[key])
                break
        for key in ("topK", "top_k"):
            if parameters.get(key) is not None:
                gen["topK"] = int(parameters[key])
                break
        if parameters.get("seed") is not None:
            gen["seed"] = int(parameters["seed"])
        for key in ("presencePenalty", "presence_penalty"):
            if parameters.get(key) is not None:
                gen["presencePenalty"] = float(parameters[key])
                break
        for key in ("frequencyPenalty", "frequency_penalty"):
            if parameters.get(key) is not None:
                gen["frequencyPenalty"] = float(parameters[key])
                break
        for key in ("candidateCount", "candidate_count"):
            if parameters.get(key) is not None:
                gen["candidateCount"] = int(parameters[key])
                break
        for key in ("stopSequences", "stop_sequences", "stop"):
            if parameters.get(key) is not None:
                stop_val = parameters[key]
                gen["stopSequences"] = [stop_val] if isinstance(stop_val, str) else [str(x) for x in stop_val]
                break

        for key in ("responseMimeType", "response_mime_type"):
            if parameters.get(key) is not None:
                gen["responseMimeType"] = str(parameters[key])
                break
        for key in ("responseJsonSchema", "response_json_schema"):
            if isinstance(parameters.get(key), dict):
                gen["responseJsonSchema"] = copy.deepcopy(parameters[key])
                gen.setdefault("responseMimeType", "application/json")
                break
        for key in ("responseSchema", "response_schema"):
            if isinstance(parameters.get(key), dict):
                gen["responseSchema"] = copy.deepcopy(parameters[key])
                gen.setdefault("responseMimeType", "application/json")
                break

        rf = parameters.get("response_format")
        if isinstance(rf, dict):
            rf_type = rf.get("type")
            if rf_type == "json_object":
                gen.setdefault("responseMimeType", "application/json")
            elif rf_type == "json_schema":
                gen.setdefault("responseMimeType", "application/json")
                js = rf.get("json_schema")
                if isinstance(js, dict) and isinstance(js.get("schema"), dict):
                    gen.setdefault("responseJsonSchema", copy.deepcopy(js["schema"]))

        thinking: dict[str, Any] = dict(self.thinking_config) if self.thinking_config else {}
        raw_thinking = parameters.get("thinkingConfig") or parameters.get("thinking_config")
        if isinstance(raw_thinking, dict):
            thinking.update(_normalize_gemini_thinking_config(raw_thinking))
        top_thinking = _normalize_gemini_thinking_config({
            k: parameters[k]
            for k in (
                "includeThoughts", "include_thoughts",
                "thinkingBudget", "thinking_budget",
                "thinkingLevel", "thinking_level",
            )
            if k in parameters
        })
        thinking.update(top_thinking)
        if thinking:
            gen["thinkingConfig"] = thinking

        return gen

    def complete(self, *, messages: list[dict[str, str]], parameters: dict[str, Any], request_id: str) -> ModelCompletion:
        system_texts: list[str] = []
        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = str(msg.get("content", ""))
            if role == "system":
                if content:
                    system_texts.append(content)
            else:
                gemini_role = "model" if role in {"assistant", "model"} else "user"
                contents.append({"role": gemini_role, "parts": [{"text": content}]})
        if not contents:
            raise ValueError("gemini_generate_content requires at least one non-system message")

        payload: dict[str, Any] = {"contents": contents}
        if system_texts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_texts)}]}
        gen_cfg = self._build_generation_config(parameters)
        if gen_cfg:
            payload["generationConfig"] = gen_cfg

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
        if not isinstance(out, dict):
            raise RuntimeError("invalid Gemini response: expected JSON object")

        prompt_feedback = out.get("promptFeedback")
        if isinstance(prompt_feedback, dict):
            block_reason = prompt_feedback.get("blockReason")
            if block_reason and block_reason != "BLOCK_REASON_UNSPECIFIED":
                raise RuntimeError(f"Gemini prompt blocked: {block_reason}")

        candidates = out.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            raise RuntimeError("invalid Gemini response: expected non-empty candidates[0]")
        cand = candidates[0]
        finish_reason = cand.get("finishReason")
        content_obj = cand.get("content")
        parts = content_obj.get("parts") if isinstance(content_obj, dict) else None
        if not isinstance(parts, list):
            raise RuntimeError(f"invalid Gemini response: missing candidates[0].content.parts (finishReason={finish_reason!r})")

        visible_parts = [
            p["text"]
            for p in parts
            if isinstance(p, dict) and p.get("thought") is not True and isinstance(p.get("text"), str)
        ]
        text = "".join(visible_parts)
        if not visible_parts or (not text and finish_reason not in (None, "STOP", "FINISH_REASON_UNSPECIFIED")):
            raise RuntimeError(f"Gemini candidate returned no visible output text (finishReason={finish_reason!r})")

        raw_usage = out.get("usageMetadata")
        if isinstance(raw_usage, dict):
            um = dict(raw_usage)
            # Protobuf3 JSON omits zero-valued int32 counters (e.g. cachedContentTokenCount=0
            # on a cache miss or thoughtsTokenCount=0 on a non-thinking reply). Populate explicit
            # zeros when usageMetadata is present so per-call breakdown totals remain complete.
            prompt_tokens = (_int_or_none(um.get("promptTokenCount")) or 0) + (
                _int_or_none(um.get("toolUsePromptTokenCount")) or 0
            )
            um["promptTokenCount"] = prompt_tokens
            um["cachedContentTokenCount"] = _int_or_none(um.get("cachedContentTokenCount")) or 0
            um["thoughtsTokenCount"] = _int_or_none(um.get("thoughtsTokenCount")) or 0
            um["candidatesTokenCount"] = _int_or_none(um.get("candidatesTokenCount")) or 0
            usage = normalize_usage(um)
        else:
            usage = {}

        metadata: dict[str, Any] = {
            "response_id": out.get("responseId"),
            "model_version": out.get("modelVersion"),
            "finish_reason": finish_reason,
            **retry_meta,
        }
        return ModelCompletion(text=text, usage=usage, metadata=metadata)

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
        self.pipe = JsonlPipe(self.proc, label="model subprocess", timeout_seconds=self.timeout_s)

    def identity(self) -> dict[str, Any]:
        return {"client": "subprocess_jsonl", "model_id": self.model_id, "command": self.command}

    def complete(self, *, messages: list[dict[str, str]], parameters: dict[str, Any], request_id: str) -> ModelCompletion:
        req = {"model": self.model_id, "messages": messages, "parameters": parameters, "request_id": request_id}
        with self._lock:
            line = self.pipe.exchange(req)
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
            self.pipe.terminate()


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
    if kind == "gemini_generate_content":
        return GeminiGenerateContentClient(
            endpoint=config["endpoint"], model_id=model_id,
            timeout_s=float(config.get("timeout_s", 120)),
            api_key_env=config.get("api_key_env"), headers=dict(config.get("headers") or {}),
            thinking_config=config.get("thinking_config") or config.get("thinkingConfig"),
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
