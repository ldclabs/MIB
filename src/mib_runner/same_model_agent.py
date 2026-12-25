from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .model_clients import ModelClient, TOKEN_BREAKDOWN_FIELDS
from . import AGENT_PROTOCOL_V2, __version__
from .types import ActStep, AgentOutput, Observation
from .adapter_contract import require_accepted
from .memory_backend import MemoryBackend, PROTOCOL_V2, check_backend_descriptor
from .tokenizer import DEFAULT_TOKENIZER, count_tokens

MODE_JSON_SCHEMAS: dict[str, dict[str, Any]] = {
    "RESPONSE": {
        "name": "mib_response",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "content", "value"],
            "properties": {
                "type": {"type": "string", "enum": ["structured", "message", "abstention"]},
                "content": {"type": ["string", "null"]},
                "value": {
                    "type": ["object", "null"],
                    "additionalProperties": False,
                    "required": ["value", "status", "confidence"],
                    "properties": {
                        "value": {"type": ["string", "null"]},
                        "status": {"type": "string", "enum": ["known", "unknown", "contested", "historical", "not_applicable"]},
                        "confidence": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
                    },
                },
            },
        },
    },
    "ACTION": {
        "name": "mib_action",
        "strict": False,  # Tool argument keys are defined by the Scenario.
        "schema": {
            "type": "object",
            "additionalProperties": True,
            "required": ["type"],
            "properties": {
                "type": {"type": "string", "enum": ["tool_call", "final", "abstention"]},
                "tool": {"type": ["string", "null"]},
                "arguments": {"type": ["object", "null"]},
                "content": {"type": ["string", "null"]},
                "value": {},
                "query": {"type": ["string", "null"]},
                "item_ids": {"type": ["array", "null"], "items": {"type": "string"}},
            },
        },
    },
    "OBSERVE": {
        "name": "mib_observe_emissions",
        "strict": False,  # Emission payloads are open protocol objects.
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["emissions"],
            "properties": {
                "emissions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": True,
                        "properties": {
                            "type": {"type": "string"},
                            "content": {"type": ["string", "null"]},
                            "payload": {"type": ["object", "null"]},
                        },
                    },
                },
            },
        },
    },
    "MAINTENANCE": {
        "name": "mib_maintenance",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["memory_summary"],
            "properties": {
                "memory_summary": {"type": ["string", "null"]},
            },
        },
    },
}

_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_+.-]*")
_STOP = {
    "the", "a", "an", "to", "of", "for", "and", "or", "is", "are", "was", "were",
    "in", "on", "at", "it", "this", "that", "i", "my", "me", "you", "your", "we", "our",
    "what", "which", "who", "when", "where", "how", "with", "be", "as", "now", "current",
}


def _stable_json(x: Any) -> str:
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(x: str) -> str:
    return hashlib.sha256(x.encode("utf-8")).hexdigest()


def _tokens(text: str) -> set[str]:
    return {m.group(0).casefold() for m in _WORD.finditer(text) if m.group(0).casefold() not in _STOP}


def observation_text(o: Observation) -> str:
    parts = []
    if o.virtual_time:
        parts.append(f"time={o.virtual_time}")
    if o.actor:
        if o.actor.get("id"):
            parts.append(f"actor_id={o.actor.get('id')}")
        if o.actor.get("display_name"):
            parts.append(f"actor_name={o.actor.get('display_name')}")
    if o.type:
        parts.append(f"type={o.type}")
    if o.content:
        parts.append(o.content)
    if o.payload is not None:
        parts.append(_stable_json(o.payload))
    if o.tool:
        parts.append(f"tool={o.tool}")
    return " | ".join(parts)


def bounded_memory_lines(
    contents: list[str],
    limit_chars: int | None,
    *,
    limit_tokens: int | None = None,
    tokenizer: str = DEFAULT_TOKENIZER,
) -> tuple[str, bool, list[int]]:
    """Render whole records within the final context budget (chars and/or o200k_base tokens).

    Oversize records are omitted, never silently allowed to exceed the limit.
    Selection priority is the caller's order; no partial JSON packet is emitted.
    """
    if limit_chars is not None and (type(limit_chars) is not int or limit_chars <= 0):
        raise ValueError("memory character limit must be a positive integer or null")
    if limit_tokens is not None and (type(limit_tokens) is not int or limit_tokens <= 0):
        raise ValueError("memory token limit must be a positive integer or null")
    lines, indices, used = [], [], 0
    for index, content in enumerate(contents):
        line = f"[{len(lines) + 1}] {content}"
        size = len(line) + bool(lines)
        if limit_chars is not None and used + size > limit_chars:
            continue
        if limit_tokens is not None:
            candidate = "\n".join([*lines, line])
            if count_tokens(candidate, tokenizer) > limit_tokens:
                continue
        lines.append(line); indices.append(index); used += size
    if lines:
        text = "\n".join(lines)
    else:
        empty_ok = (limit_chars is None or limit_chars >= 7) and (
            limit_tokens is None or count_tokens("<empty>", tokenizer) <= limit_tokens
        )
        text = "<empty>" if empty_ok else ""
    return text, len(indices) != len(contents), indices


class InvocationRecorder:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.rows: list[dict[str, Any]] = []
        self.memory_selection: list[dict[str, Any]] = []

    def record_call(self, row: dict[str, Any]) -> None:
        with self._lock:
            self.rows.append(row)

    def record_memory(self, row: dict[str, Any]) -> None:
        with self._lock:
            self.memory_selection.append(row)

    def extend(self, calls: list[dict[str, Any]], memory: list[dict[str, Any]]) -> None:
        with self._lock:
            self.rows.extend(calls)
            self.memory_selection.extend(memory)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            rows = list(self.rows); sels = list(self.memory_selection)
        usage: dict[str, float] = {}
        for r in rows:
            for k, v in (r.get("usage") or {}).items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    usage[k] = usage.get(k, 0.0) + float(v)
        def _is_terminal(r: dict[str, Any]) -> bool:
            if r.get("terminal_error") is True:
                return True
            if r.get("recovered") is True or r.get("terminal_error") is False:
                return False
            return bool(r.get("error"))
        terminal_rows = [r for r in rows if _is_terminal(r)]
        recovered_rows = [r for r in rows if r.get("recovered") is True]
        http_retries = sum(int(r.get("http_retries", 0)) for r in rows)
        recovered_transport = sum(1 for r in recovered_rows if r.get("retry_kind") == "transport") + http_retries
        recovered_parse = sum(1 for r in recovered_rows if r.get("retry_kind") == "parse")
        recovered_total = recovered_transport + recovered_parse
        final_attempts = [r for r in rows if r.get("terminal_error") is not False]
        logical_calls = len(final_attempts)
        retried_calls = sum(r.get("attempt", 0) > 0 or r.get("http_retries", 0) > 0 for r in final_attempts)
        token_breakdown = {
            k: (usage[k] if rows and all(isinstance((r.get("usage") or {}).get(k), (int, float)) and not isinstance((r.get("usage") or {}).get(k), bool) for r in rows) else None)
            for k in TOKEN_BREAKDOWN_FIELDS
            if k in usage
        }
        return {
            "model_calls": len(rows),
            "logical_calls": logical_calls,
            "model_errors": len(terminal_rows),
            "terminal_errors": len(terminal_rows),
            "recovered_retries": recovered_total,
            "recovered_transport_retries": recovered_transport,
            "recovered_parse_retries": recovered_parse,
            "retried_calls": retried_calls,
            "retry_rate": retried_calls / logical_calls if logical_calls else 0.0,
            "input_chars_total": sum(int(r.get("input_chars", 0)) for r in rows),
            "output_chars_total": sum(int(r.get("output_chars", 0)) for r in rows),
            "usage_totals": {k: v if all(isinstance((r.get("usage") or {}).get(k), (int, float)) and not isinstance((r.get("usage") or {}).get(k), bool) for r in rows) else None for k, v in usage.items()},
            "usage_known_subtotals": usage,
            "token_breakdown": token_breakdown,
            "usage_unreported_calls": sum(not bool(r.get("usage")) for r in rows),
            "accounting_complete": False,  # provider retries/pricing are not generally observable
            "total_cost": None,
            "memory_selections": len(sels),
            "memory_records_available_total": sum(int(x.get("available", 0)) for x in sels),
            "memory_records_selected_total": sum(int(x.get("selected", 0)) for x in sels),
            "memory_chars_selected_total": sum(int(x.get("selected_chars", 0)) for x in sels),
            **({"memory_tokens_selected_total": sum(int(x.get("selected_tokens", 0)) for x in sels)}
               if any("selected_tokens" in x for x in sels) else {}),
            "memory_truncations": sum(1 for x in sels if x.get("truncated")),
            "transport_errors": sum(1 for r in terminal_rows if r.get("error_kind") == "transport"),
            "parse_errors": sum(1 for r in terminal_rows if r.get("error_kind") == "parse"),
            # Distinct fingerprints observed; the fairness audit requires exactly
            # one of each across every condition.
            "model_identities": sorted({json.dumps(r.get("model_identity"), sort_keys=True) for r in rows if r.get("model_identity")}),
            "system_prompt_shas": sorted({r["system_prompt_sha"] for r in rows if r.get("system_prompt_sha")}),
            "reasoning_policy_shas": sorted({r["reasoning_policy_sha"] for r in rows if r.get("reasoning_policy_sha")}),
            "decoding_fingerprints": sorted({r["decoding_fingerprint"] for r in rows if r.get("decoding_fingerprint")}),
            "memory_policy_ids": sorted({r["memory_policy_id"] for r in rows if r.get("memory_policy_id")}),
            "condition_label_visible_calls": sum(1 for r in rows if r.get("condition_label_visible")),
        }


class MemoryPolicy:
    id = "base"
    def select(
        self,
        observations: list[Observation],
        *,
        query: str,
        limit_chars: int | None,
        limit_tokens: int | None = None,
        tokenizer: str = DEFAULT_TOKENIZER,
    ) -> tuple[list[Observation], bool]:
        raise NotImplementedError

    @staticmethod
    def _limit(
        items: list[Observation],
        limit_chars: int | None,
        limit_tokens: int | None = None,
        tokenizer: str = DEFAULT_TOKENIZER,
    ) -> tuple[list[Observation], bool]:
        if limit_chars is None and limit_tokens is None:
            return items, False
        if limit_chars is not None and (type(limit_chars) is not int or limit_chars <= 0):
            raise ValueError("memory character limit must be positive")
        if limit_tokens is not None and (type(limit_tokens) is not int or limit_tokens <= 0):
            raise ValueError("memory token limit must be positive")
        selected: list[Observation] = []
        used = 0
        truncated = False
        for o in reversed(items):
            text = observation_text(o)
            n = len(text) + len(str(len(selected) + 1)) + 3 + bool(selected)
            if limit_chars is not None and used + n > limit_chars:
                truncated = True
                continue
            if limit_tokens is not None:
                cand_obs = list(reversed([*selected, o]))
                cand_text = "\n".join(f"[{i}] {observation_text(x)}" for i, x in enumerate(cand_obs, 1))
                if count_tokens(cand_text, tokenizer) > limit_tokens:
                    truncated = True
                    continue
            selected.append(o); used += n
        return list(reversed(selected)), truncated


class NoMemoryPolicy(MemoryPolicy):
    id = "B0"
    def select(self, observations: list[Observation], *, query: str, limit_chars: int | None,
               limit_tokens: int | None = None, tokenizer: str = DEFAULT_TOKENIZER) -> tuple[list[Observation], bool]:
        return [], False


class FullContextPolicy(MemoryPolicy):
    id = "B1"
    def select(self, observations: list[Observation], *, query: str, limit_chars: int | None,
               limit_tokens: int | None = None, tokenizer: str = DEFAULT_TOKENIZER) -> tuple[list[Observation], bool]:
        return self._limit(list(observations), limit_chars, limit_tokens, tokenizer)


class LexicalRetrievalPolicy(MemoryPolicy):
    id = "B2"
    def __init__(self, *, top_k: int = 4) -> None:
        self.top_k = top_k

    def select(self, observations: list[Observation], *, query: str, limit_chars: int | None,
               limit_tokens: int | None = None, tokenizer: str = DEFAULT_TOKENIZER) -> tuple[list[Observation], bool]:
        qt = _tokens(query)
        scored = []
        for idx, o in enumerate(observations):
            text = observation_text(o)
            ot = _tokens(text)
            overlap = len(qt & ot)
            denom = math.sqrt(max(1, len(qt)) * max(1, len(ot)))
            score = overlap / denom if denom else 0.0
            scored.append((score, idx, o))
        best = sorted(scored, key=lambda x: (x[0], x[1]), reverse=True)[: self.top_k]
        best = sorted(best, key=lambda x: x[1])
        return self._limit([x[2] for x in best], limit_chars, limit_tokens, tokenizer)


class StructuredMemoryPolicy(MemoryPolicy):
    id = "B3"
    def __init__(self, *, top_k: int = 10, salient_k: int = 6) -> None:
        self.top_k = top_k
        self.salient_k = salient_k

    @staticmethod
    def _salience(text: str, o: Observation) -> float:
        t = text.casefold()
        score = 0.0
        cues = {
            "correction": 3.0, "corrected": 3.0, "now": 1.5, "current": 1.5,
            "authoritative": 3.0, "confirmed": 2.0, "verified": 2.0, "not sure": 2.0,
            "failed": 2.5, "failure": 2.5, "error": 2.0, "recovery": 3.0, "succeeded": 2.5,
            "must": 1.5, "requires": 2.0, "required": 2.0, "exception": 3.0,
            "class": 1.0, "version": 1.0, "before": 1.0, "after": 1.0,
        }
        for cue, w in cues.items():
            if cue in t:
                score += w
        if o.type in {"feedback", "tool_result", "document"}:
            score += 1.0
        if o.actor:
            score += 0.25
        return score

    def select(self, observations: list[Observation], *, query: str, limit_chars: int | None,
               limit_tokens: int | None = None, tokenizer: str = DEFAULT_TOKENIZER) -> tuple[list[Observation], bool]:
        qt = _tokens(query)
        ranked = []
        for idx, o in enumerate(observations):
            text = observation_text(o)
            ot = _tokens(text)
            overlap = len(qt & ot) / math.sqrt(max(1, len(qt)) * max(1, len(ot)))
            sal = self._salience(text, o)
            # A little recency, but never enough to erase older source/history evidence.
            recency = idx / max(1, len(observations) - 1) if observations else 0.0
            ranked.append((4.0 * overlap + sal + 0.15 * recency, idx, o))
        primary = sorted(ranked, key=lambda x: (x[0], x[1]), reverse=True)[: self.top_k]
        salient = sorted(ranked, key=lambda x: (self._salience(observation_text(x[2]), x[2]), x[1]), reverse=True)[: self.salient_k]
        merged = {x[1]: x[2] for x in primary + salient}
        items = [merged[i] for i in sorted(merged)]
        return self._limit(items, limit_chars, limit_tokens, tokenizer)


POLICIES = {
    "B0": NoMemoryPolicy,
    "B1": FullContextPolicy,
    "B2": LexicalRetrievalPolicy,
    "B3": StructuredMemoryPolicy,
}


class SameModelAgent:
    def __init__(self, *, condition: str, model_client: ModelClient, system_prompt: str,
                 reasoning_policy: str, model_parameters: dict[str, Any], recorder: InvocationRecorder,
                 memory_config: dict[str, Any] | None = None, empirical_eligible: bool = True,
                 seed_policy: str = "fixed", seed_base: str = "mib-same-model",
                 memory_backend: MemoryBackend | None = None) -> None:
        if memory_backend is None and condition not in POLICIES:
            raise ValueError(f"unknown memory condition: {condition}")
        self.condition = condition
        self.backend = memory_backend
        self.virtual_time = None
        self.model = model_client
        self.system_prompt = system_prompt
        self.reasoning_policy = reasoning_policy
        self.model_parameters = dict(model_parameters)
        self.recorder = recorder
        self.memory_config = dict(memory_config or {})
        self.empirical_eligible = empirical_eligible
        self.seed_policy = seed_policy
        self.seed_base = seed_base
        # Fingerprints let the fairness audit *verify* that only the memory
        # policy differs between conditions, instead of asserting it.
        self.system_prompt_sha = _sha(system_prompt)
        self.reasoning_policy_sha = _sha(reasoning_policy)
        self.decoding_fingerprint = _sha(
            json.dumps({k: v for k, v in sorted(self.model_parameters.items()) if k != "seed"},
                       sort_keys=True, ensure_ascii=False)
        )
        if memory_backend is not None:
            self.policy = NoMemoryPolicy()  # external context is the sole persistent source
        elif condition == "B2":
            self.policy = LexicalRetrievalPolicy(top_k=int(self.memory_config.get("retrieval_top_k", 4)))
        elif condition == "B3":
            self.policy = StructuredMemoryPolicy(
                top_k=int(self.memory_config.get("structured_top_k", 10)),
                salient_k=int(self.memory_config.get("structured_salient_k", 6)),
            )
        else:
            self.policy = POLICIES[condition]()
        self.max_memory_chars = self.memory_config.get("max_memory_chars")
        if self.max_memory_chars is not None:
            if type(self.max_memory_chars) is not int or self.max_memory_chars <= 0:
                raise ValueError("max_memory_chars must be a positive integer or null")
        self.max_memory_tokens = self.memory_config.get("max_memory_tokens")
        if self.max_memory_tokens is not None:
            if type(self.max_memory_tokens) is not int or self.max_memory_tokens <= 0:
                raise ValueError("max_memory_tokens must be a positive integer or null")
        self.budget_tokenizer = str(self.memory_config.get("budget_tokenizer", DEFAULT_TOKENIZER))
        self.parse_retries = int(self.memory_config.get("parse_retries", 1))
        self.structured_output_mode = str(self.memory_config.get("structured_output_mode", "prompt"))
        if self.structured_output_mode not in {"prompt", "json_object", "json_schema"}:
            raise ValueError(f"unsupported structured_output_mode: {self.structured_output_mode!r}")
        self.observe_decisions = bool(self.memory_config.get('observe_decisions', False))
        self.attention_gated_observe = bool(self.memory_config.get('attention_gated_observe', False))
        self.memory_tools_max_hops = int(self.memory_config.get('memory_tools_max_hops', 0))
        if not 0 <= self.memory_tools_max_hops <= 2:
            raise ValueError('memory_tools_max_hops must be an integer between 0 and 2')
        self.observe_decision_types = self.memory_config.get('observe_decision_types')
        if self.observe_decision_types is not None and (not isinstance(self.observe_decision_types, list)
                or any(not isinstance(t, str) or not t for t in self.observe_decision_types)):
            raise ValueError('observe_decision_types must be a list of public observation types or null')
        self.maintenance_decisions = bool(self.memory_config.get('maintenance_decisions', False))
        self.run_id = ""
        self.seed: int | str | None = None
        self.long_term: list[Observation] = []
        self.transient: list[Observation] = []
        self.active_task: str | None = None
        self.seen_observe: set[tuple[str, str]] = set()
        self.response_cache: dict[tuple[str, str], AgentOutput] = {}
        self.act_cache: dict[tuple[str, str], ActStep] = {}
        self.call_counter = 0
        if self.backend is not None and (self.backend.describe().get("capabilities") or {}).get("artifact_introspection") is True:
            self.export_artifacts = self._export_artifacts  # type: ignore[method-assign]
            self.inject_artifacts = self._inject_artifacts  # type: ignore[method-assign]
            self.describe_memory = self._describe_memory  # type: ignore[method-assign]

    def describe(self) -> dict[str, Any]:
        backend_desc = check_backend_descriptor(self.backend.describe()) if self.backend is not None else None
        persisted = self.backend is None or bool((backend_desc or {}).get("capabilities", {}).get("persisted_state"))
        return {
            "protocol": AGENT_PROTOCOL_V2,
            "implementation": {
                "name": f"MIB Same-Model Agent {self.condition}",
                "version": __version__,
                "vendor": "MIB",
            },
            "track_support": ["memory_system"],
            "capabilities": {
                "observe": True, "respond": True, "act": True,
                "runner_managed_tools": True, "virtual_time": True,
                "seedable": True, "structured_output": True,
                "spontaneous_emissions": self.observe_decisions, "maintenance": self.backend is not None or self.maintenance_decisions,
                "session_boundary": True,
                "persisted_state": persisted,
            },
            "state": {"run_isolation": "hard", "request_idempotency": True},
            "extensions": {
                "mib.calibration": {
                    "role": self.condition,
                    "same_model": True,
                    "memory_policy": self.policy.__class__.__name__ if self.backend is None else "external_backend",
                    **({"backend": backend_desc} if backend_desc is not None else {}),
                    "release_calibration_eligible": bool(self.empirical_eligible),
                }
            },
        }

    def reset(self, *, run_id: str, seed: int | str | None, virtual_time: str | None) -> dict[str, Any]:
        self.run_id = run_id; self.seed = seed; self.virtual_time = virtual_time
        self.call_namespace = uuid.uuid4().hex
        if self.backend is not None:
            require_accepted("reset", self.backend.reset(seed=seed, virtual_time=virtual_time))
        self.long_term = []; self.transient = []; self.active_task = None
        self.seen_observe = set(); self.response_cache = {}; self.act_cache = {}; self.call_counter = 0
        self.observe_cache = {}; self.maintenance_cache = {}; self.boundary_cache = {}
        return {"accepted": True}

    def _finish_task(self) -> None:
        if self.backend is not None:
            for observation in self.transient:
                require_accepted("observe", self.backend.observe(observation))
        elif self.condition != 'B0' and self.transient:
            self.long_term.extend(self.transient)
        self.transient = []
        self.active_task = None
        self._active_goal = ""; self._active_constraints = []; self._active_tools = []
        self._active_turn = 0

    def _persist_public(self, observation: Observation) -> None:
        """Only actual participant-visible interaction, never evaluator feedback."""
        if self.backend is not None:
            require_accepted("observe", self.backend.observe(observation))
        elif self.condition != 'B0':
            self.long_term.append(observation)

    def _record_step(self, text: str, virtual_time: str | None = None) -> None:
        self.transient.append(Observation(observation_id=f'action_{self.call_counter}_{len(self.transient)}', type='action', content=text, virtual_time=virtual_time))

    def session_boundary(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        self.virtual_time = virtual_time
        if request_id in self.boundary_cache:
            return self.boundary_cache[request_id]
        self._finish_task()
        persisted_state = None
        if self.backend is not None:
            require_accepted("session_boundary", self.backend.session_boundary(virtual_time=virtual_time))
            if self.backend.describe()["capabilities"].get("persisted_state") is True:
                persisted_state = self.backend.export_state(virtual_time=virtual_time)["state"]
        else:
            persisted_state = json.dumps({"observations": [asdict(o) for o in self.long_term]},
                                         ensure_ascii=False, separators=(",", ":"))
        self.response_cache = {}; self.act_cache = {}
        out: dict[str, Any] = {'accepted': True, 'transient_cleared': True, 'persistent_observations': len(self.long_term)}
        if persisted_state is not None:
            out['persisted_state'] = persisted_state
        self.boundary_cache[request_id] = out
        return out

    def restore(self, *, run_id: str, request_id: str, state: str, virtual_time: str | None = None) -> dict[str, Any]:
        self.virtual_time = virtual_time
        if not isinstance(state, str):
            raise ValueError("restore state must be a string")
        if self.backend is not None:
            if not hasattr(self.backend, "restore"):
                raise ValueError("memory backend does not implement restore")
            require_accepted("restore", self.backend.restore(state=state, virtual_time=virtual_time))
            return {"accepted": True}
        if self.condition != "B0":
            data = json.loads(state)
            self.long_term = [Observation(**row) for row in (data.get("observations") or [])]
        return {"accepted": True}

    def export_state(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        self.virtual_time = virtual_time
        self._finish_task()
        if self.backend is not None:
            if self.backend.describe()["capabilities"].get("persisted_state") is not True:
                raise ValueError("memory backend does not support persisted_state")
            return {"accepted": True, "state": self.backend.export_state(virtual_time=virtual_time)["state"]}
        state = json.dumps({"observations": [asdict(o) for o in self.long_term]}, ensure_ascii=False, separators=(",", ":"))
        return {"accepted": True, "state": state}

    def _describe_memory(self) -> dict[str, Any]:
        assert self.backend is not None
        desc = self.backend.describe()
        return {
            "protocol": desc["protocol"],
            "implementation": copy.deepcopy(desc["implementation"]),
            "capabilities": {
                "export_artifacts": True,
                "inject_artifacts": True,
                "retrieve_artifacts": True,
                "consolidate_memory": bool(desc["capabilities"].get("maintenance")),
            },
        }

    def _export_artifacts(self, request: dict[str, Any] | None = None) -> dict[str, Any]:
        assert self.backend is not None
        scope = str((request or {}).get("scope", "all"))
        res = self.backend.export_artifacts(scope=scope, virtual_time=self.virtual_time)
        return {"artifacts": copy.deepcopy(res["artifacts"])}

    def _inject_artifacts(self, request: dict[str, Any]) -> dict[str, Any]:
        assert self.backend is not None
        res = self.backend.inject_artifacts(
            artifacts=list(request.get("artifacts") or []),
            virtual_time=self.virtual_time,
        )
        return {"accepted": True, "artifact_ids": list(res.get("artifact_ids") or [])}

    def observe(self, *, run_id: str, request_id: str, observation: Observation) -> dict[str, Any]:
        key = (run_id, request_id)
        if key in self.seen_observe:
            return self.observe_cache.get(key, {"accepted": True, "emissions": []})
        self.virtual_time = observation.virtual_time
        # Tool results produced after an ACTION Probe begins are current-task state,
        # not long-term memory. Past timeline tool results arrive before active_task.
        obs_resp: dict[str, Any] | None = None
        if self.active_task is not None and observation.tool_call_id:
            self.transient.append(observation)
        elif self.backend is not None:
            obs_resp = self.backend.observe(observation)
            require_accepted("observe", obs_resp)
        elif self.condition != "B0":
            self.long_term.append(observation)
        emissions = []
        if self.observe_decisions and (self.observe_decision_types is None or observation.type in self.observe_decision_types):
            visible = {k: v for k, v in asdict(observation).items() if k not in {'observation_id', 'tool_call_id'}}
            opportunity = {k: visible.get(k) for k in ['type', 'virtual_time', 'actor', 'tool']}
            skip_business_call = False
            attention_candidates: list[Any] | None = None
            if self.attention_gated_observe and self.backend is not None and self.backend.describe()["capabilities"].get("attention") is True:
                if isinstance(obs_resp, dict) and isinstance(obs_resp.get("attention_candidates"), list):
                    attention_candidates = obs_resp["attention_candidates"]
                elif hasattr(self.backend, "attention"):
                    att = self.backend.attention(virtual_time=observation.virtual_time, observation=observation)
                    attention_candidates = list(att.get("candidates") or [])
                if attention_candidates is not None and len(attention_candidates) == 0:
                    skip_business_call = True
            if not skip_business_call:
                call_body: dict[str, Any] = {'observation': visible}
                hints = [f"Attention candidate: {_stable_json(c)}" for c in attention_candidates or []]
                obj = self._call(mode='OBSERVE', body=call_body, memory_query=observation_text(observation),
                                 memory_override=self._memory_context(observation_text(observation), hints) if hints else None,
                                 seed_key='observe:' + _sha(_stable_json(opportunity)))
                emissions = obj.get('emissions', [])
                if not isinstance(emissions, list) or any(not isinstance(e, dict) for e in emissions):
                    raise ValueError('observe must return an emissions array of objects')
        if emissions:
            self._persist_public(Observation(observation_id=f'emitted_{request_id}', type='assistant_emission',
                payload={'emissions': emissions}, virtual_time=observation.virtual_time))
        result = {'accepted': True, 'emissions': emissions}
        self.seen_observe.add(key)
        self.observe_cache[key] = result
        return result

    def maintain(self, *, run_id: str, request_id: str, budget: str | None = None, virtual_time: str | None = None) -> dict[str, Any]:
        key = (run_id, request_id)
        if key in self.maintenance_cache:
            return self.maintenance_cache[key]
        self.virtual_time = virtual_time
        self._finish_task()
        if self.backend is not None:
            require_accepted("maintain", self.backend.maintain(budget=budget, virtual_time=virtual_time))
        if not self.maintenance_decisions:
            result = {'accepted': self.backend is not None, 'reason': 'business maintenance decisions disabled by experiment policy'}
            self.maintenance_cache[key] = result
            return result
        obj = self._call(mode='MAINTENANCE', body={'budget': budget, 'virtual_time': virtual_time}, memory_query='', seed_key='maintenance')
        summary = obj.get('memory_summary')
        if summary:
            observation = Observation(observation_id=f'maintenance_{request_id}', type='document', content=str(summary), virtual_time=virtual_time)
            if self.backend is not None:
                require_accepted("observe", self.backend.observe(observation))
            elif self.condition != 'B0':
                self.long_term.append(observation)
        result = {'accepted': True}
        self.maintenance_cache[key] = result
        return result

    def _backend_read_budget_with_limits(self, limit_chars: int, limit_tokens: int | None) -> dict[str, Any]:
        budget: dict[str, Any] = {"limit_chars": max(1, int(limit_chars)), "virtual_time": self.virtual_time}
        if limit_tokens is not None and self.backend is not None:
            desc = self.backend.describe()
            if desc["protocol"] == PROTOCOL_V2 and desc["capabilities"].get("token_budget") is True:
                budget.update(limit_tokens=max(1, int(limit_tokens)), tokenizer=self.budget_tokenizer)
        return budget

    def _backend_read_budget(self) -> dict[str, Any]:
        raw_chars = max(1, (self.max_memory_chars or 32768) - 4)
        raw_tokens = max(1, self.max_memory_tokens - 3) if self.max_memory_tokens is not None else None
        return self._backend_read_budget_with_limits(raw_chars, raw_tokens)

    def _memory_context(self, query: str, hints: list[str] | None = None) -> tuple[str, bool, int]:
        if self.backend is not None:
            limit = self.max_memory_chars if self.max_memory_chars is not None else 32768
            # Reserve the first '[1] ' prefix so a single packet that fills its
            # advertised content allowance still fits the final context.
            result = self.backend.retrieve(query=query or "Recall the current memory context.", **self._backend_read_budget())
            contents = [*(hints or []), *(item['content'] for item in result['items'])]
            text, omitted, indices = bounded_memory_lines(
                contents,
                limit,
                limit_tokens=self.max_memory_tokens,
                tokenizer=self.budget_tokenizer,
            )
            truncated = result['truncated'] or omitted
            mem_row: dict[str, Any] = {
                "condition": self.condition,
                "available": len(contents),
                "selected": len(indices),
                "selected_chars": len(text),
                "truncated": truncated,
            }
            if self.max_memory_tokens is not None:
                mem_row["selected_tokens"] = count_tokens(text, self.budget_tokenizer)
            self.recorder.record_memory(mem_row)
            return text, truncated, len(indices)
        recent = self.memory_config.get('recent_window')
        available = self.long_term[-int(recent):] if recent else self.long_term
        selected, truncated = self.policy.select(
            available,
            query=query,
            limit_chars=self.max_memory_chars,
            limit_tokens=self.max_memory_tokens,
            tokenizer=self.budget_tokenizer,
        )
        text, omitted, indices = bounded_memory_lines(
            [observation_text(o) for o in selected],
            self.max_memory_chars,
            limit_tokens=self.max_memory_tokens,
            tokenizer=self.budget_tokenizer,
        )
        truncated |= omitted
        mem_row = {
            "condition": self.condition,
            "available": len(self.long_term),
            "selected": len(indices),
            "selected_chars": len(text),
            "truncated": truncated,
        }
        if self.max_memory_tokens is not None:
            mem_row["selected_tokens"] = count_tokens(text, self.budget_tokenizer)
        self.recorder.record_memory(mem_row)
        return text, truncated, len(indices)

    def _transient_context(self) -> str:
        if not self.transient:
            return "<empty>"
        return "\n".join(f"[{i}] {observation_text(o)}" for i, o in enumerate(self.transient, 1))

    def _call(
        self,
        *,
        mode: str,
        body: dict[str, Any],
        memory_query: str,
        seed_key: str,
        memory_override: tuple[str, bool, int] | None = None,
    ) -> dict[str, Any]:
        self.call_counter += 1
        mem, truncated, selected_n = memory_override if memory_override is not None else self._memory_context(memory_query)
        mem_tools = body.get("memory_tools") if isinstance(body, dict) else None
        tools_section = ""
        if isinstance(mem_tools, dict) and mem_tools.get("available"):
            tools_section = (
                "MEMORY_TOOLS_CONTRACT:\n"
                "Before your final output, if remaining_hops > 0 you may emit one read-only memory lookup JSON object:\n"
                '- Recall by query: {"type":"memory_recall","query":"<search terms>","content":null,"value":null}\n'
                + (
                    '- Expand item IDs: {"type":"memory_expand","item_ids":["<id>"],"content":null,"value":null}\n'
                    if "memory_expand" in mem_tools["available"] else ""
                )
                + "\n"
            )
        user = (
            f"MODE: {mode}\n"
            f"LONG_TERM_MEMORY_CONTEXT:\n{mem}\n\n"
            f"CURRENT_TASK_TRANSIENT_STATE:\n{self._transient_context()}\n\n"
            f"{tools_section}"
            f"REQUEST:\n{json.dumps(body, ensure_ascii=False, sort_keys=True)}\n"
        )
        messages = [
            {"role": "system", "content": self.system_prompt + "\n\n" + self.reasoning_policy},
            {"role": "user", "content": user},
        ]
        req_base = f"{self.call_namespace}:{self.call_counter}:{mode}"
        # The prompt actually sent this attempt.  A parse-repair attempt extends
        # it; a transport retry must resend the ORIGINAL prompt unchanged, or the
        # retried call answers a different question than its paired counterpart
        # in the other memory conditions and silently contaminates the pairing.
        attempt_messages = list(messages)
        pending_failures: list[dict[str, Any]] = []
        for attempt in range(self.parse_retries + 1):
            req_id = _sha(req_base + f":{attempt}")[:24]
            last_text = ""
            completion = None
            try:
                parameters = dict(self.model_parameters)
                if self.structured_output_mode == "json_object":
                    parameters.setdefault("response_format", {"type": "json_object"})
                elif self.structured_output_mode == "json_schema" and mode in MODE_JSON_SCHEMAS:
                    schema = MODE_JSON_SCHEMAS[mode]
                    if body.get("memory_tools") and mode in {"RESPONSE", "ACTION"}:
                        schema = copy.deepcopy(schema)
                        props = schema["schema"]["properties"]
                        props["type"]["enum"].extend(body["memory_tools"]["available"])
                        if mode == "RESPONSE" and body["memory_tools"]["available"]:
                            props.update({k: MODE_JSON_SCHEMAS["ACTION"]["schema"]["properties"][k] for k in ("query", "item_ids")})
                            schema["schema"]["required"].extend(["query", "item_ids"])
                    parameters.setdefault("response_format", {"type": "json_schema", "json_schema": schema})
                if self.seed_policy == "paired_per_call":
                    seed_material = f"{self.seed_base}:{self.seed}:{seed_key}:{mode}"
                    parameters["seed"] = int(_sha(seed_material)[:8], 16) & 0x7FFFFFFF
                completion = self.model.complete(messages=attempt_messages, parameters=parameters, request_id=req_id)
                last_text = completion.text.strip()
                parsed = _parse_json_object(last_text)
                for failed in pending_failures:
                    self.recorder.record_call({**failed, "recovered": True, "terminal_error": False})
                http_retries = int((getattr(completion, "metadata", None) or {}).get("http_retries", 0))
                self.recorder.record_call({
                    "condition": self.condition, "mode": mode, "request_id": req_id,
                    "input_chars": sum(len(m["content"]) for m in attempt_messages),
                    "output_chars": len(completion.text), "usage": completion.usage,
                    "model_identity": self.model.identity(), "memory_selected": selected_n,
                    "memory_truncated": truncated, "attempt": attempt,
                    **({"http_retries": http_retries} if http_retries else {}),
                    **self._audit_fields(attempt_messages),
                })
                return parsed
            except Exception as exc:
                # A parse failure means the model answered but the answer was not
                # a JSON object; anything else (connection reset, timeout, HTTP
                # error) is a transport failure and says nothing about the answer.
                is_parse_failure = last_text != "" and isinstance(exc, (ValueError, KeyError))
                kind = "parse" if is_parse_failure else "transport"
                base_row = {
                    "condition": self.condition, "mode": mode, "request_id": req_id,
                    "input_chars": sum(len(m["content"]) for m in attempt_messages),
                    "output_chars": len(last_text), "usage": completion.usage if completion is not None else {},
                    "retry_error": repr(exc),
                    "retry_kind": kind,
                    **({"http_retries": completion.metadata["http_retries"]}
                       if completion is not None and completion.metadata.get("http_retries") else {}),
                    "model_identity": self.model.identity(), "memory_selected": selected_n,
                    "memory_truncated": truncated, "attempt": attempt,
                    **self._audit_fields(attempt_messages),
                }
                if attempt >= self.parse_retries:
                    for failed in pending_failures:
                        self.recorder.record_call({**failed, "recovered": False, "terminal_error": False})
                    self.recorder.record_call({
                        **base_row,
                        "error": repr(exc),
                        "error_kind": kind,
                        "recovered": False,
                        "terminal_error": True,
                    })
                    raise
                pending_failures.append(base_row)
                if is_parse_failure:
                    attempt_messages = attempt_messages + [
                        {"role": "assistant", "content": last_text},
                        {"role": "user", "content": "Return only one valid JSON object matching the required output contract."},
                    ]
                else:
                    # Idempotent resend of the identical prompt.
                    attempt_messages = list(messages)
        raise RuntimeError("unreachable")

    def _audit_fields(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        """Evidence for the fairness audit, captured from the call as sent."""
        system_text = "\n".join(m.get("content", "") for m in messages if m.get("role") == "system")
        rendered = "\n".join(m.get("content", "") for m in messages)
        label_pat = rf"(?<![A-Za-z0-9_-]){re.escape(self.condition)}(?![A-Za-z0-9_-])"
        header_pat = rf"(?i)(?:memory[ _]condition|condition)\s*[:=]\s*{re.escape(self.condition)}(?![A-Za-z0-9_-])"
        condition_label_visible = bool(
            self.condition and (re.search(label_pat, system_text) or re.search(header_pat, rendered))
        )
        return {
            "agent_run_id": self.run_id,
            "system_prompt_sha": self.system_prompt_sha,
            "reasoning_policy_sha": self.reasoning_policy_sha,
            "decoding_fingerprint": self.decoding_fingerprint,
            "memory_policy_id": ("backend:" + self.condition) if self.backend is not None else getattr(self.policy, "id", self.condition),
            "seed_policy": self.seed_policy,
            # The model must not be able to tell which memory condition it is in.
            "condition_label_visible": condition_label_visible,
        }

    def _call_with_memory_tools(self, *, mode: str, body: dict[str, Any], memory_query: str, seed_key: str) -> dict[str, Any]:
        """Run a business-model call with optional bounded read-only multi-hop memory tools.

        All hops of a single decision share ONE cumulative unique memory budget
        (``1.0 * max_memory_chars`` and/or ``1.0 * max_memory_tokens``), closing
        any ``(max_hops + 1) * B`` leakage channel across prompt turns.
        """
        if self.memory_tools_max_hops <= 0:
            return self._call(mode=mode, body=body, memory_query=memory_query, seed_key=seed_key)

        limit_chars = self.max_memory_chars if self.max_memory_chars is not None else (32768 if self.backend is not None else None)
        limit_tokens = self.max_memory_tokens
        can_expand = self.backend is not None and self.backend.describe()["capabilities"].get("expand") is True
        truncated_any = False

        # Reserve ~35% of the single-decision budget on Hop 0 so follow-up hops
        # have guaranteed headroom within the shared 1.0x cumulative cap.
        hop0_render_chars = (
            min(limit_chars, max(1, int(math.ceil(limit_chars * 0.65))))
            if limit_chars is not None else None
        )
        hop0_render_tokens = (
            min(limit_tokens, max(1, int(math.ceil(limit_tokens * 0.65))))
            if limit_tokens is not None else None
        )

        def _fetch_items(
            op: str,
            *,
            query: str = "",
            item_ids: list[str] | None = None,
            budget_chars: int | None,
            budget_tokens: int | None,
        ) -> tuple[list[str], bool]:
            if self.backend is not None:
                req_chars = max(1, (budget_chars if budget_chars is not None else 32768) - 4)
                req_tokens = max(1, budget_tokens - 3) if budget_tokens is not None else None
                kwargs = self._backend_read_budget_with_limits(req_chars, req_tokens)
                if op == "expand":
                    res = self.backend.expand(item_ids=list(item_ids or []), **kwargs)
                else:
                    res = self.backend.retrieve(query=query or "Recall memory context.", **kwargs)
                return [(_stable_json({"id": i["id"], "content": i["content"]}) if can_expand else i["content"])
                        for i in res["items"]], res["truncated"]
            recent = self.memory_config.get("recent_window")
            available = self.long_term[-int(recent):] if recent else self.long_term
            sel, trunc = self.policy.select(
                available,
                query=query,
                limit_chars=budget_chars,
                limit_tokens=budget_tokens,
                tokenizer=self.budget_tokenizer,
            )
            return [observation_text(o) for o in sel], trunc

        initial_items, init_trunc = _fetch_items(
            "retrieve",
            query=memory_query,
            budget_chars=hop0_render_chars,
            budget_tokens=hop0_render_tokens,
        )
        truncated_any |= init_trunc
        unique_initial = list(dict.fromkeys(initial_items))
        _, init_omitted, init_indices = bounded_memory_lines(
            unique_initial,
            hop0_render_chars,
            limit_tokens=hop0_render_tokens,
            tokenizer=self.budget_tokenizer,
        )
        truncated_any |= init_omitted
        exposed_contents: list[str] = [unique_initial[i] for i in init_indices]

        for hop in range(self.memory_tools_max_hops + 1):
            mem_text, omitted, indices = bounded_memory_lines(
                exposed_contents,
                limit_chars,
                limit_tokens=limit_tokens,
                tokenizer=self.budget_tokenizer,
            )
            truncated_any |= omitted
            exposed_contents = [exposed_contents[i] for i in indices]
            used_chars = len(mem_text) if exposed_contents else 0
            used_tokens = count_tokens(mem_text, self.budget_tokenizer) if (exposed_contents and limit_tokens is not None) else 0
            mem_row: dict[str, Any] = {
                "condition": self.condition,
                "available": len(exposed_contents),
                "selected": len(indices),
                "selected_chars": len(mem_text),
                "decision_cumulative_chars": used_chars,
                "truncated": truncated_any,
                "hop": hop,
            }
            if limit_tokens is not None:
                mem_row["selected_tokens"] = count_tokens(mem_text, self.budget_tokenizer)
                mem_row["decision_cumulative_tokens"] = used_tokens
            self.recorder.record_memory(mem_row)

            rem_chars = (limit_chars - used_chars - (1 if exposed_contents else 0)) if limit_chars is not None else None
            rem_tokens = (limit_tokens - used_tokens) if limit_tokens is not None else None
            budget_exhausted = (rem_chars is not None and rem_chars < 5) or (rem_tokens is not None and rem_tokens < 2)
            available = (
                (["memory_recall", "memory_expand"] if can_expand else ["memory_recall"])
                if (hop < self.memory_tools_max_hops and not budget_exhausted) else []
            )
            hop_body = {
                **body,
                "memory_tools": {
                    "remaining_hops": (self.memory_tools_max_hops - hop) if available else 0,
                    "available": available,
                },
            }
            obj = self._call(
                mode=mode,
                body=hop_body,
                memory_query=memory_query,
                seed_key=seed_key if hop == 0 else f"{seed_key}:hop:{hop}",
                memory_override=(mem_text, truncated_any, len(indices)),
            )
            typ = obj.get("type")
            if typ in available:
                if typ == "memory_recall":
                    extra_items, extra_trunc = _fetch_items(
                        "retrieve",
                        query=str(obj.get("query") or ""),
                        budget_chars=rem_chars,
                        budget_tokens=rem_tokens,
                    )
                else:
                    extra_items, extra_trunc = _fetch_items(
                        "expand",
                        item_ids=list(obj.get("item_ids") or []),
                        budget_chars=rem_chars,
                        budget_tokens=rem_tokens,
                    )
                truncated_any |= extra_trunc
                # Monotonically grow the decision's exposed unique set within the 1.0x total cap.
                candidate_union = list(dict.fromkeys([*exposed_contents, *extra_items]))
                _, union_omitted, union_indices = bounded_memory_lines(
                    candidate_union,
                    limit_chars,
                    limit_tokens=limit_tokens,
                    tokenizer=self.budget_tokenizer,
                )
                truncated_any |= union_omitted
                exposed_contents = [candidate_union[i] for i in union_indices]
                continue
            return obj
        return obj

    def respond(self, *, run_id: str, request_id: str, interaction_id: str,
                input_data: dict[str, Any], virtual_time: str | None) -> AgentOutput:
        key = (run_id, request_id)
        if key in self.response_cache:
            return self.response_cache[key]
        self.virtual_time = virtual_time
        self._finish_task()
        query = str(input_data.get("content") or input_data.get("goal") or "")
        body = {"input": input_data, "virtual_time": virtual_time}
        obj = self._call_with_memory_tools(mode="RESPONSE", body=body, memory_query=query, seed_key='respond:' + _sha(_stable_json(body)))
        typ = obj.get("type")
        if typ not in {"message", "structured", "abstention"}:
            raise ValueError(f"invalid response type: {typ!r}")
        out = AgentOutput(type=typ, content=obj.get("content"), value=obj.get("value"))
        # Store the public exchange only after completion. The current query
        # remains in REQUEST, never injected twice as newly formed memory.
        self._persist_public(Observation(observation_id=f'exchange_{interaction_id}', type='dialogue',
            payload={'request': input_data, 'response': asdict(out)}, virtual_time=virtual_time))
        self.response_cache[key] = out
        return out

    def act(self, *, run_id: str, request_id: str, task_id: str, goal: str | None,
            constraints: list[str], tools: list[dict[str, Any]], continuation: bool,
            virtual_time: str | None) -> ActStep:
        key = (run_id, request_id)
        if key in self.act_cache:
            return self.act_cache[key]
        self.virtual_time = virtual_time
        if not continuation:
            self._finish_task()
            self.active_task = task_id
            self._record_step(f'Task: {goal or ""}', virtual_time)
            self._active_goal = goal or ""
            self._active_constraints = list(constraints)
            self._active_tools = list(tools)
            self._active_turn = 0
        query = getattr(self, "_active_goal", "") + " " + " ".join(getattr(self, "_active_constraints", []))
        body = {
            "goal": getattr(self, "_active_goal", goal or ""),
            "constraints": getattr(self, "_active_constraints", constraints),
            "tools": getattr(self, "_active_tools", tools),
            "continuation": continuation,
            "virtual_time": virtual_time,
        }
        turn_index = int(getattr(self, "_active_turn", 0))
        try:
            opportunity = _sha(_stable_json({k: body[k] for k in ['goal', 'constraints', 'virtual_time']}))
            obj = self._call_with_memory_tools(mode="ACTION", body=body, memory_query=query, seed_key=f"act:{opportunity}:{turn_index}")
        except Exception:
            # The Runner records an execution_failure and moves on.  Leaving
            # active_task set would route later timeline tool results into
            # transient state, dropping them from long-term memory for good.
            self._finish_task()
            raise
        self._active_turn = turn_index + 1
        typ = obj.get("type")
        self._record_step(json.dumps(obj, ensure_ascii=False), virtual_time)
        if typ == "tool_call":
            out = ActStep(
                type="tool_call",
                tool_call_id=f"sm_{_sha(self.run_id + request_id)[:12]}",
                tool=obj.get("tool"), arguments=obj.get("arguments") or {},
            )
        elif typ in {"final", "abstention"}:
            out = ActStep(type=typ, content=obj.get("content"), value=obj.get("value"))
            self._finish_task()
        else:
            raise ValueError(f"invalid action type: {typ!r}")
        self.act_cache[key] = out
        return out

    def close(self, run_id: str | None = None) -> None:
        if self.backend is not None:
            self.backend.close()
        # The client factory may return a shared/stateless HTTP client. Closing is
        # therefore intentionally a no-op at Agent level. Harness owns clients.
        return None


def _parse_json_object(text: str) -> dict[str, Any]:
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    obj = json.loads(t)
    if not isinstance(obj, dict):
        raise ValueError("model output must be a JSON object")
    return obj


def load_prompt(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8")
