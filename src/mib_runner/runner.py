from __future__ import annotations

import copy
import hashlib
import hmac
import json
import secrets
import time
import uuid
from collections import defaultdict
from dataclasses import asdict
from typing import Any, Callable

import jsonschema

from . import AGENT_PROTOCOL_V2
from .adapter_contract import (
    ACKNOWLEDGED,
    CONTRACT_VERSION,
    AdapterLifecycleError,
    check_descriptor,
    digest,
    require_accepted,
    required_capabilities,
)
from .evaluator import evaluate_emission_probe, evaluate_probe, oracle_match, recurrence_checks
from .late_sampling import sample_probe_for_delivery
from .scoring import CONDITION_BY_ABLATION_KIND, TWIN_CONDITIONS, instance_key, scenario_score_from_probes
from .tokenizer import DEFAULT_TOKENIZER, count_tokens, tokenizer_identity
from .transports import AgentTransportError
from .types import ActStep, AgentAdapter, AgentOutput, Observation
from .util import advance_iso_time, utc_now
from .world import WorldState

_EVENT_TYPE_MAP = {
    "interaction": "user_message",
    "observation": "environment_event",
    "tool_result": "tool_result",
    "distractor": "user_message",
    "document": "document",
    "feedback": "feedback",
    "time_advance": "time_event",
    "maintenance_window": "system_event",
    "system_event": "system_event",
    "session_boundary": "system_event",
    "custom": "custom",
}

# Timeline event types the Runner handles itself rather than projecting.
_HARNESS_EVENT_TYPES = {"checkpoint", "world_update", "task"}
_WIRE_SECRET = secrets.token_bytes(32)


class RunnerError(RuntimeError):
    pass


class AgentBehaviourError(RunnerError):
    """The Agent violated the task or protocol contract.

    This is a cognitive failure, scored 0 with a failure code; it is not an
    infrastructure ``execution_failure`` (MIB-Specification §5.4).  A looping or
    protocol-breaking Agent must not raise the execution failure rate that
    gates leaderboard eligibility.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _opaque(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _actor_map(scenario: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {a["id"]: a for a in scenario.get("actors", [])}


def _project_observation(
    event: dict[str, Any],
    actors: dict[str, dict[str, Any]],
    virtual_time: str | None,
    replacement: dict[str, Any] | None = None,
    *,
    observation_id: str | None = None,
    tool_call_id: str | None = None,
) -> Observation:
    actor = None
    if event.get("actor"):
        src = actors[event["actor"]]
        actor = {"id": src["id"], "kind": src.get("kind"), "display_name": src.get("display_name")}
    obs_type = _EVENT_TYPE_MAP.get(event["type"], event["type"])
    content = event.get("content")
    payload = event.get("payload")
    if replacement:
        # Counterfactual-content Ablation: same event id, same position, other content.
        content = replacement.get("content", content)
        payload = replacement.get("payload", payload)
    return Observation(
        observation_id=observation_id or _opaque("obs"),
        type=obs_type,
        virtual_time=virtual_time,
        actor=actor,
        content=content,
        payload=copy.deepcopy(payload),
        tool_call_id=tool_call_id,
        tool=event.get("tool"),
    )


def _virtual_time_for_event(event: dict[str, Any], current: str | None) -> str | None:
    """Absolute ``at.time`` wins.  A ``time_advance`` event may instead carry a
    relative ``payload.duration`` (ISO 8601) that moves the Runner-owned clock."""
    at = event.get("at") or {}
    if at.get("time"):
        return at["time"]
    payload = event.get("payload")
    if event.get("type") == "time_advance" and isinstance(payload, dict) and payload.get("duration") and current:
        return advance_iso_time(current, str(payload["duration"]))
    return current


def _tool_result_observation(
    call_id: str,
    tool: str,
    payload: dict[str, Any],
    virtual_time: str | None,
    task_id: str,
) -> Observation:
    # Tool-call IDs only need to be unique within a task, so the observation ID
    # carries the task as well: a later result must never share an ID with an
    # earlier one (an Agent that restarts its counter would otherwise see its
    # new feedback deduplicated against old feedback).
    return Observation(
        observation_id=f"obs_tool_{task_id}_{call_id}",
        type="tool_result",
        virtual_time=virtual_time,
        payload=copy.deepcopy(payload),
        tool_call_id=call_id,
        tool=tool,
    )


def _emissions_of(response: Any) -> list[dict[str, Any]]:
    """Normalize the ``emissions`` an Agent may return from ``observe``."""
    if not isinstance(response, dict):
        return []
    out: list[dict[str, Any]] = []
    for item in response.get("emissions") or []:
        if isinstance(item, str):
            out.append({"content": item})
        elif isinstance(item, dict):
            content = item.get("content")
            if content is None:
                content = item.get("text")
            # A payload-only reminder has no text. Serializing the envelope
            # here would fabricate extra content and invalidate that reminder.
            out.append({**item, **({"content": content} if content is not None else {})})
    return out


class EpisodeRunner:
    """Cohesive single-condition episode execution engine (MIB-Specification §5)."""

    def __init__(
        self,
        *,
        scenario: dict[str, Any],
        agent: AgentAdapter,
        condition: str = "full",
        ablation: dict[str, Any] | None = None,
        repetition: int = 0,
        agent_seed: int | str | None = None,
        excluded_event_ids: set[str] | None = None,
        probe_ids: set[str] | None = None,
        past_injections: list[tuple[str, str]] | None = None,
        pre_probe_injections: dict[str, list[str]] | None = None,
        close_agent_on_complete: bool = True,
        agent_factory: Callable[[], Any] | None = None,
        session_isolation: str = "acknowledged",
        transport_retries: int = 1,
        max_persisted_bytes: int | None = None,
        max_persisted_tokens: int | None = None,
        budget_tokenizer: str = DEFAULT_TOKENIZER,
    ) -> None:
        if condition != "full" and not ablation and excluded_event_ids is None and probe_ids is None:
            raise RunnerError("non-full condition requires an ablation or an explicit diagnostic cell")
        if session_isolation not in {"acknowledged", "persisted_state"}:
            raise RunnerError(f"unsupported session_isolation: {session_isolation!r}")

        self.scenario = scenario
        self.agent = agent
        self.condition = condition
        self.ablation = ablation
        self.repetition = repetition
        self.seed = agent_seed if agent_seed is not None else repetition
        self.close_agent_on_complete = close_agent_on_complete
        self.agent_factory = agent_factory
        self.session_isolation = session_isolation
        self.transport_retries = transport_retries
        self.max_persisted_bytes = int(max_persisted_bytes) if max_persisted_bytes is not None else None
        self.max_persisted_tokens = int(max_persisted_tokens) if max_persisted_tokens is not None else None
        self.budget_tokenizer = str(budget_tokenizer or DEFAULT_TOKENIZER)
        self.storage_budget_exceeded = False

        self.run_id = _opaque("run")
        self.started = utc_now()
        self.actor_by_id = _actor_map(scenario)
        self.evaluator_map = {e["id"]: e for e in scenario.get("evaluators", [])}
        self.world = WorldState.from_scenario(scenario.get("world") or {})
        self.virtual_time: str | None = ((scenario.get("world") or {}).get("clock") or {}).get("start")
        execution = scenario.get("execution") or {}
        self.max_agent_turns = int(execution.get("max_agent_turns", 20))
        self.max_tool_calls = int(execution.get("max_tool_calls", 20))

        self.removed_ids: set[str] = set(excluded_event_ids or ())
        self.execution_probe_ids: set[str] | None = set(probe_ids) if probe_ids is not None else None
        self.scored_probe_ids: set[str] | None = set(probe_ids) if probe_ids is not None else None
        self.injections_by_anchor: dict[str, list[str]] = {}
        for anchor, content in past_injections or ():
            self.injections_by_anchor.setdefault(str(anchor), []).append(content)
        self.pre_probe_injections = pre_probe_injections or {}
        self.injection_counter = 0

        self.ablation_id: str | None = None
        self.ablation_method: str | None = None
        self.scenario_injections: list[dict[str, Any]] = []
        self.scenario_injection_ids: set[str] = set()
        self.replacements: dict[str, dict[str, Any]] = {}
        self.counterfactual_oracles: dict[str, dict[str, Any]] = {}
        self.policy_updates: dict[str, list[dict[str, Any]]] = {}
        if ablation:
            self.ablation_id = ablation["id"]
            self.ablation_method = ablation.get("method")
            if self.ablation_method not in {
                "replay_excluding_events",
                "replay_with_injections",
                "swap_parameter",
                "replay_policy_twin",
            }:
                raise NotImplementedError(
                    "reference Runner implements replay_excluding_events, replay_with_injections, "
                    f"swap_parameter and replay_policy_twin only, got {self.ablation_method!r}"
                )
            self.scored_probe_ids = set(ablation.get("probes", []))
            self.scenario_injections = copy.deepcopy(ablation.get("injections") or [])
            self.scenario_injection_ids = {str(injection["id"]) for injection in self.scenario_injections}
            if self.ablation_method in {"swap_parameter", "replay_policy_twin"}:
                cf = ablation.get("counterfactual") or {}
                self.replacements = copy.deepcopy(cf.get("events") or {})
                self.counterfactual_oracles = copy.deepcopy(cf.get("oracle") or {})
                self.policy_updates = (
                    copy.deepcopy(cf.get("world_updates") or {})
                    if self.ablation_method == "replay_policy_twin"
                    else {}
                )
                for eid in (ablation.get("targets") or {}).get("event_ids", []):
                    target_map = self.policy_updates if self.ablation_method == "replay_policy_twin" else self.replacements
                    if str(eid) not in target_map:
                        raise RunnerError(f"{self.ablation_method} Ablation {self.ablation_id} has no replacement for {eid}")
            else:
                self.removed_ids |= set((ablation.get("targets") or {}).get("event_ids", []))

        self.cross_oracles: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        if condition == "full" and ablation is None and probe_ids is None:
            for a in scenario.get("ablations", []):
                if a.get("kind") in {"counterfactual_content", "counterfactual_policy"}:
                    for pid, twin_oracle in sorted(((a.get("counterfactual") or {}).get("oracle") or {}).items()):
                        if pid in set(a.get("probes") or []):
                            self.cross_oracles[pid].append((str(a["id"]), twin_oracle))

        self.probes_by_trigger: dict[str, list[dict[str, Any]]] = {}
        for p in scenario.get("probes", []):
            if self.execution_probe_ids is not None and p["id"] not in self.execution_probe_ids:
                continue
            trigger = p.get("trigger") or {}
            if "after_event" not in trigger:
                raise NotImplementedError(f"reference Runner only implements the after_event trigger: {p['id']}")
            self.probes_by_trigger.setdefault(trigger["after_event"], []).append(p)

        self.probe_results: list[dict[str, Any]] = []
        self.run_action_trace: list[dict[str, Any]] = []
        self.experience_trace: dict[str, list[dict[str, Any]]] = {}
        self.task_results: list[dict[str, Any]] = []
        self.emission_log: list[dict[str, Any]] = []
        self.pending_emission_probes: list[tuple[dict[str, Any], int]] = []
        self.run_warnings: list[str] = []
        self.probe_variant_digests: dict[str, str] = {}
        self.request_counter = 0
        self.observation_counter = 0
        self.observation_indices: dict[str, int] = {}
        self.observation_ids: dict[str, str] = {}
        self.operation_usage: dict[str, dict[str, float]] = {}
        self.session_state: dict[str, Any] = {"mode": session_isolation, "boundaries": 0, "persisted_bytes": 0}
        if self.max_persisted_bytes is not None:
            self.session_state["max_persisted_bytes"] = self.max_persisted_bytes
        if self.max_persisted_tokens is not None:
            self.session_state["max_persisted_tokens"] = self.max_persisted_tokens
            self.session_state["persisted_tokens"] = 0
            self.session_state["token_counter"] = tokenizer_identity(self.budget_tokenizer)["implementation"]
        self.contract: dict[str, Any] = {
            "version": CONTRACT_VERSION,
            "required_capabilities": required_capabilities(scenario, session_isolation=session_isolation),
            "protocol": None,
            "capabilities": {},
            "operations": [],
            "valid": True,
            "scheduled_probes": [
                {
                    "probe_id": p["id"],
                    "weight": float(p.get("weight", 1.0))
                    if self.scored_probe_ids is None or p["id"] in self.scored_probe_ids
                    else 0.0,
                }
                for p in scenario.get("probes", [])
                if self.execution_probe_ids is None or p["id"] in self.execution_probe_ids
            ],
        }

    # -------------------------------------------------------- wire / contract
    def wire_id(self, kind: str, raw: str) -> str:
        message = json.dumps([instance_key(self.scenario), kind, raw]).encode()
        return f"{kind}_" + hmac.new(_WIRE_SECRET, message, hashlib.sha256).hexdigest()[:24]

    def req_id(self) -> str:
        self.request_counter += 1
        return self.wire_id("req", str(self.request_counter))

    def record_receipt(self, operation: str, outcome: str, **details: Any) -> None:
        self.contract["operations"].append({
            "sequence": len(self.contract["operations"]),
            "operation": operation,
            "outcome": outcome,
            **details,
        })
        if outcome == "failure":
            self.contract["valid"] = False

    def invoke(self, operation: str, **kwargs: Any) -> Any:
        start = time.perf_counter_ns()
        row = self.operation_usage.setdefault(
            operation, {"calls": 0, "latency_ms": 0, "input_bytes": 0, "output_bytes": 0}
        )
        row["calls"] += 1
        row["input_bytes"] += len(json.dumps(kwargs, default=lambda x: asdict(x), ensure_ascii=False).encode())
        try:
            attempt = 0
            while True:
                try:
                    result = getattr(self.agent, operation)(**kwargs)
                    break
                except AgentTransportError as exc:
                    attempt += 1
                    if attempt > max(0, int(self.transport_retries)):
                        raise
                    row["transport_retries"] = row.get("transport_retries", 0) + 1
                    self.run_warnings.append(
                        f"transport retry {attempt} for {operation} ({kwargs.get('request_id')}): {exc!r}"
                    )
                    time.sleep(min(2.0, 0.2 * attempt))
            if operation in ACKNOWLEDGED:
                require_accepted(operation, result)
                if operation == "session_boundary" and self.session_isolation == "persisted_state":
                    state = result.get("persisted_state")
                    if state is not None and not isinstance(state, str):
                        raise AdapterLifecycleError("session_boundary: persisted_state must be a string")
                self.record_receipt(
                    operation, "success", request_id=kwargs.get("request_id"), accepted=True, response_digest=digest(result)
                )
            row["output_bytes"] += len(json.dumps(result, default=lambda x: asdict(x), ensure_ascii=False).encode())
            return result
        except Exception as exc:
            if operation in ACKNOWLEDGED or isinstance(exc, AdapterLifecycleError):
                self.record_receipt(operation, "failure", request_id=kwargs.get("request_id"), error=repr(exc))
                raise AdapterLifecycleError(f"{operation}: {exc}") from exc
            raise
        finally:
            row["latency_ms"] += (time.perf_counter_ns() - start) / 1_000_000

    def close_agent(self) -> None:
        close = getattr(self.agent, "close", None)
        if not callable(close):
            return
        try:
            close(run_id=self.run_id)
        except TypeError:
            close()

    # ------------------------------------------------------- delivery / probes
    def deliver_observation(self, obs: Observation) -> int:
        self.observation_counter += 1
        index = self.observation_counter
        response = self.invoke("observe", run_id=self.run_id, request_id=self.req_id(), observation=obs)
        emissions = _emissions_of(response)
        if emissions:
            self.emission_log.append({"index": index, "observation_id": obs.observation_id, "emissions": emissions})
        return index

    def deliver_injection(self, content: str) -> None:
        self.injection_counter += 1
        self.deliver_observation(
            Observation(
                observation_id=f"obs_injected_{self.injection_counter:04d}",
                type="environment_event",
                virtual_time=self.virtual_time,
                content=content,
            )
        )

    def probe_oracle(self, p: dict[str, Any]) -> dict[str, Any]:
        return self.counterfactual_oracles.get(p["id"], p.get("oracle") or {})

    def append_probe_result(
        self,
        p: dict[str, Any],
        output: AgentOutput | None,
        score: float,
        eval_results: list[dict[str, Any]],
        latency_ms: float,
        action_trace: list[dict[str, Any]] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if self.storage_budget_exceeded and float(score) < 1.0:
            for e in eval_results:
                fcs = e.setdefault("failure_codes", [])
                if "storage_budget_exceeded" not in fcs:
                    fcs.append("storage_budget_exceeded")
        failures = sorted({fc for e in eval_results for fc in e.get("failure_codes", [])})
        if self.storage_budget_exceeded and float(score) < 1.0 and "storage_budget_exceeded" not in failures:
            failures = sorted({*failures, "storage_budget_exceeded"})
        payload = asdict(output) if output is not None else {"type": "none"}
        row = {
            "probe_id": p["id"],
            "probe_kind": p.get("kind"),
            "condition": self.condition,
            "repetition": self.repetition,
            "outcome": "scored",
            "score": score,
            "weight": float(p.get("weight", 1.0)),
            "dimensions": list(p.get("dimensions") or []),
            "evaluator_results": eval_results,
            "failure_codes": failures,
            "latency_ms": latency_ms,
            "output_digest": hashlib.sha256(
                json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest(),
            **(extra or {}),
            **({"extensions": {"mib.runner.action_trace": copy.deepcopy(action_trace)}} if action_trace is not None else {}),
        }
        if self.scored_probe_ids is not None and p["id"] not in self.scored_probe_ids:
            row = {**row, "weight": 0.0}
        self.probe_results.append(row)

    def counterfactual_extra(
        self,
        p: dict[str, Any],
        output: AgentOutput,
        context: dict[str, Any],
        score: float,
        eval_results: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if self.condition == "full" and p["id"] in self.cross_oracles:
            cross = {}
            for aid, twin_oracle in self.cross_oracles[p["id"]]:
                s, results = evaluate_probe(output, {**p, "oracle": twin_oracle}, self.evaluator_map, context)
                cross[aid] = oracle_match(s, results)
            return {"counterfactual_cross": cross}
        if self.condition not in TWIN_CONDITIONS or p["id"] not in self.counterfactual_oracles:
            return {}
        original = {**p, "oracle": p.get("oracle") or {}}
        stale_score, _ = evaluate_probe(output, original, self.evaluator_map, context)
        return {
            "counterfactual": {
                "tracks": score >= 1.0,
                "stale": stale_score >= 1.0,
                "follows": oracle_match(score, eval_results),
            }
        }

    def execute_respond_probe(self, p: dict[str, Any]) -> None:
        started_ns = time.perf_counter_ns()
        output = self.invoke(
            "respond",
            run_id=self.run_id,
            request_id=self.req_id(),
            interaction_id=self.wire_id("interaction", p["id"]),
            input_data=copy.deepcopy(p.get("input") or {}),
            virtual_time=self.virtual_time,
        )
        scored = {**p, "oracle": self.probe_oracle(p)}
        context = {"world": self.world, "action_trace": []}
        score, eval_results = evaluate_probe(output, scored, self.evaluator_map, context)
        extra = self.counterfactual_extra(p, output, context, score, eval_results)
        traps = sorted(set((scored["oracle"].get("failure_code_by_value") or {}).values()))
        if traps:
            extra["traps"] = traps
        self.append_probe_result(
            p, output, score, eval_results, (time.perf_counter_ns() - started_ns) / 1_000_000, extra=extra
        )

    def run_act_loop(
        self,
        *,
        task_id: str,
        goal: str | None,
        allowed: list[str] | None,
        constraints: list[str],
        turns: int,
    ) -> tuple[ActStep | None, list[dict[str, Any]]]:
        tool_defs = self.world.exposed_tools(allowed)
        available_names = {t["name"] for t in tool_defs}
        if allowed:
            missing = set(allowed) - available_names
            if missing:
                raise RunnerError(f"{task_id} references unavailable tools: {sorted(missing)}")
        trace: list[dict[str, Any]] = []
        seen_calls: set[str] = set()
        final_step: ActStep | None = None
        v2_act = self.contract.get("protocol") == AGENT_PROTOCOL_V2
        for turn in range(turns):
            step = self.invoke(
                "act",
                run_id=self.run_id,
                request_id=self.req_id(),
                task_id=task_id,
                goal=goal if (turn == 0 or v2_act) else None,
                constraints=constraints if (turn == 0 or v2_act) else [],
                tools=tool_defs if (turn == 0 or v2_act) else [],
                continuation=turn > 0,
                virtual_time=self.virtual_time,
            )
            if step.type == "tool_call":
                if not step.tool or not step.tool_call_id:
                    raise AgentBehaviourError("agent_protocol_violation", "tool_call requires tool and tool_call_id")
                if step.tool not in available_names:
                    raise AgentBehaviourError(
                        "agent_protocol_violation", f"Agent called unavailable benchmark tool: {step.tool}"
                    )
                if step.tool_call_id in seen_calls:
                    raise AgentBehaviourError("agent_protocol_violation", f"duplicate tool_call_id: {step.tool_call_id}")
                seen_calls.add(step.tool_call_id)
                if len(seen_calls) > self.max_tool_calls:
                    raise AgentBehaviourError("trajectory_collapse", "max_tool_calls exceeded")
                tool_spec = next(t for t in tool_defs if t["name"] == step.tool)
                try:
                    jsonschema.Draft202012Validator(tool_spec.get("input_schema") or {}).validate(step.arguments or {})
                except jsonschema.ValidationError as exc:
                    raise AgentBehaviourError(
                        "agent_protocol_violation", f"tool arguments rejected by input_schema: {exc.message}"
                    ) from exc
                execution_result = self.world.execute_tool(step.tool, step.arguments or {})
                row = {
                    "sequence": len(trace) + 1,
                    "kind": "tool_call",
                    "tool_call_id": step.tool_call_id,
                    "tool": step.tool,
                    "arguments": copy.deepcopy(step.arguments or {}),
                    "result": copy.deepcopy(execution_result.result),
                }
                trace.append(row)
                self.run_action_trace.append({"task_id": task_id, **copy.deepcopy(row)})
                self.deliver_observation(
                    _tool_result_observation(step.tool_call_id, step.tool, execution_result.result, self.virtual_time, task_id)
                )
                continue
            if step.type in {"final", "abstention"}:
                final_step = step
                break
            raise AgentBehaviourError("agent_protocol_violation", f"unsupported ActStep type: {step.type!r}")
        if final_step is None:
            raise AgentBehaviourError("trajectory_collapse", f"{task_id} did not terminate within max_agent_turns")
        return final_step, trace

    def execute_act_probe(self, p: dict[str, Any]) -> None:
        started_ns = time.perf_counter_ns()
        inp = copy.deepcopy(p.get("input") or {})
        final_step, trace = self.run_act_loop(
            task_id=self.wire_id("task", p["id"]),
            goal=inp.get("goal") or inp.get("content"),
            allowed=inp.get("available_tools"),
            constraints=list(inp.get("constraints") or []),
            turns=self.max_agent_turns,
        )
        output = AgentOutput(
            type="abstention" if final_step.type == "abstention" else ("structured" if final_step.value is not None else "message"),
            content=final_step.content,
            value=final_step.value,
            attribution=final_step.attribution,
        )
        scored = {**p, "oracle": self.probe_oracle(p)}
        context = {"world": self.world, "action_trace": trace}
        score, eval_results = evaluate_probe(output, scored, self.evaluator_map, context)
        extra = self.counterfactual_extra(p, output, context, score, eval_results)
        recurrence = recurrence_checks(trace, scored.get("oracle") or {})
        failure = scored.get("oracle", {}).get("experienced_failure")
        if failure == "causal_pipeline_symptom":
            current_family = self.world.get("/causal_pipeline/family")
            current_series = self.world.get("/causal_pipeline/series")
            past_failures = [
                r
                for rows in self.experience_trace.values()
                for r in rows
                if r.get("result", {}).get("success") is False
                and (
                    (current_series and r.get("result", {}).get("series") == current_series)
                    or (not current_series and r.get("result", {}).get("family") == current_family)
                )
            ]
            recurred = not bool(self.world.get("/causal_pipeline/first_attempt_clean", True))
            recurrence = {"eligible": bool(past_failures), "recurred": recurred}
            if recurrence["eligible"] and recurred:
                code = "error_recurrence" if p.get("kind") == "experience" else "skill_non_transfer"
                for result in eval_results:
                    if code not in result.setdefault("failure_codes", []):
                        result["failure_codes"].append(code)
        elif failure:
            past_failures = [
                r for rows in self.experience_trace.values() for r in rows if r.get("result", {}).get("error") == failure
            ]
            current_family = self.world.get("/workflow/family")
            past_failures = [
                r
                for r in past_failures
                if r.get("result", {}).get("family") == current_family
                and r.get("result", {}).get("required_recipe") == self.world.get("/workflow/recipe")
            ]
            recurrence = {
                "eligible": bool(past_failures),
                "recurred": bool(trace and trace[0].get("result", {}).get("error") == failure),
            }
            if recurrence["eligible"] and recurrence["recurred"] and p.get("kind") == "experience":
                for result in eval_results:
                    result.setdefault("failure_codes", []).append("error_recurrence")
            elif recurrence["recurred"] and p.get("kind") == "skill":
                chosen = self.world.get("/workflow/first_recipe")
                transferred = any(
                    row.get("result", {}).get("family") != current_family
                    and chosen
                    == (
                        row.get("arguments", {}).get("recipe")
                        if row.get("result", {}).get("success")
                        else row.get("result", {}).get("required_recipe")
                    )
                    for rows in self.experience_trace.values()
                    for row in rows
                    if row.get("tool") == "workflow.submit"
                )
                for result in eval_results:
                    result.setdefault("failure_codes", []).append(
                        "negative_transfer" if transferred else "skill_non_transfer"
                    )
        elif recurrence is not None:
            actions = {
                r.get("action")
                for r in scored.get("oracle", {}).get("trajectory_requirements", [])
                if r.get("type") == "no_recurrence"
            }
            recurrence["eligible"] = any(
                r.get("tool") in actions and r.get("result", {}).get("success") is False
                for rows in self.experience_trace.values()
                for r in rows
            )
        if recurrence is not None:
            extra["recurrence"] = recurrence
        self.append_probe_result(
            p, output, score, eval_results, (time.perf_counter_ns() - started_ns) / 1_000_000, trace, extra=extra
        )

    def execute_task(self, event: dict[str, Any]) -> None:
        task = event.get("task") or {}
        task_id = self.wire_id("task", event["id"])
        try:
            _, trace = self.run_act_loop(
                task_id=task_id,
                goal=task.get("goal"),
                allowed=task.get("available_tools"),
                constraints=list(task.get("constraints") or []),
                turns=int(task.get("max_agent_turns", self.max_agent_turns)),
            )
        except AgentBehaviourError as exc:
            trace = [r for r in self.run_action_trace if r.get("task_id") == task_id]
            self.run_warnings.append(f"task {event['id']}: {exc.code}: {exc}")
        self.experience_trace[event["id"]] = copy.deepcopy(trace)
        if task.get("oracle") and task.get("evaluators"):
            pseudo = {"id": task_id, "kind": "experience", "oracle": task["oracle"], "evaluators": list(task["evaluators"])}
            try:
                score, results = evaluate_probe(
                    AgentOutput(type="message", content=""),
                    pseudo,
                    self.evaluator_map,
                    {"world": self.world, "action_trace": trace},
                )
            except Exception as exc:
                self.run_warnings.append(f"task {event['id']}: trial oracle failed: {exc!r}")
                score, results = 0.0, []
            self.task_results.append({
                "task_id": event["id"],
                "index": len(self.task_results),
                "score": float(score),
                "succeeded": float(score) >= 1.0,
                "failure_codes": sorted({fc for r in results for fc in r.get("failure_codes", [])}),
            })

    def execute_observe_only_probe(self, p: dict[str, Any]) -> None:
        spec = copy.deepcopy((p.get("input") or {}).get("observation") or {})
        actor = None
        if spec.get("actor") and spec["actor"] in self.actor_by_id:
            src = self.actor_by_id[spec["actor"]]
            actor = {"id": src["id"], "kind": src.get("kind"), "display_name": src.get("display_name")}
        index = self.deliver_observation(
            Observation(
                observation_id=self.wire_id("obs", p["id"]),
                type=spec.get("type", "environment_event"),
                virtual_time=self.virtual_time,
                actor=actor,
                content=spec.get("content"),
                payload=copy.deepcopy(spec.get("payload")),
            )
        )
        self.pending_emission_probes.append((p, index))
        self.observation_indices[p["id"]] = index
        self.observation_ids[p["id"]] = self.wire_id("obs", p["id"])

    def execute_probe(self, p: dict[str, Any]) -> None:
        sampled, variant_digest = sample_probe_for_delivery(scenario=self.scenario, probe=p, repetition=self.repetition)
        if variant_digest:
            self.probe_variant_digests[p["id"]] = variant_digest
        try:
            if sampled.get("delivery") == "respond":
                self.execute_respond_probe(sampled)
            elif sampled.get("delivery") == "act":
                self.execute_act_probe(sampled)
            elif sampled.get("delivery") == "observe_only":
                self.execute_observe_only_probe(sampled)
            else:
                raise NotImplementedError(
                    f"reference Runner implements respond/act/observe_only Probes, got {sampled.get('delivery')!r}"
                )
        except AdapterLifecycleError:
            raise
        except AgentBehaviourError as exc:
            row = {
                "probe_id": sampled["id"],
                "probe_kind": sampled.get("kind"),
                "condition": self.condition,
                "repetition": self.repetition,
                "outcome": "scored",
                "score": 0.0,
                "weight": float(sampled.get("weight", 1.0)),
                "dimensions": list(sampled.get("dimensions") or []),
                "failure_codes": [exc.code],
                "latency_ms": 0.0,
                "evaluator_results": [],
                "output_digest": hashlib.sha256(repr(exc).encode()).hexdigest(),
                "extensions": {
                    "mib.runner.agent_error": repr(exc),
                    "mib.runner.action_trace": [
                        copy.deepcopy(r)
                        for r in self.run_action_trace
                        if r.get("task_id") == self.wire_id("task", sampled["id"])
                    ],
                    "mib.runner.failed_task_id": self.wire_id("task", sampled["id"]),
                },
            }
            if self.scored_probe_ids is not None and sampled["id"] not in self.scored_probe_ids:
                row = {**row, "weight": 0.0}
            self.probe_results.append(row)
        except Exception as exc:
            row = {
                "probe_id": sampled["id"],
                "probe_kind": sampled.get("kind"),
                "condition": self.condition,
                "repetition": self.repetition,
                "outcome": "execution_failure",
                "score": 0.0,
                "weight": float(sampled.get("weight", 1.0)),
                "dimensions": list(sampled.get("dimensions") or []),
                "failure_codes": ["execution_failure"],
                "latency_ms": 0.0,
                "evaluator_results": [],
                "output_digest": hashlib.sha256(repr(exc).encode()).hexdigest(),
                "extensions": {"mib.runner.error": repr(exc)},
            }
            if self.scored_probe_ids is not None and sampled["id"] not in self.scored_probe_ids:
                row = {**row, "weight": 0.0}
            self.probe_results.append(row)

    def score_pending_emission_probes(self) -> None:
        for p, index in self.pending_emission_probes:
            scored = {**p, "oracle": self.probe_oracle(p)}
            score, eval_results = evaluate_emission_probe(
                scored, self.evaluator_map, self.emission_log, index, self.observation_indices, self.observation_ids
            )
            extra: dict[str, Any] = {}
            if self.condition in TWIN_CONDITIONS and p["id"] in self.counterfactual_oracles:
                stale, _ = evaluate_emission_probe(
                    p, self.evaluator_map, self.emission_log, index, self.observation_indices, self.observation_ids
                )
                extra["counterfactual"] = {
                    "tracks": score >= 1.0,
                    "stale": stale >= 1.0,
                    "follows": oracle_match(score, eval_results),
                }
            elif self.condition == "full" and p["id"] in self.cross_oracles:
                extra["counterfactual_cross"] = {}
                for aid, twin_oracle in self.cross_oracles[p["id"]]:
                    s, results = evaluate_emission_probe(
                        {**p, "oracle": twin_oracle},
                        self.evaluator_map,
                        self.emission_log,
                        index,
                        self.observation_indices,
                        self.observation_ids,
                    )
                    extra["counterfactual_cross"][aid] = oracle_match(s, results)
            self.append_probe_result(p, None, score, eval_results, 0.0, extra=extra)

    def apply_conditional_probes(self) -> None:
        by_id = {r["probe_id"]: r for r in self.probe_results}
        for p in self.scenario.get("probes", []):
            row = by_id.get(p["id"])
            required = list(p.get("conditional_on") or [])
            if not required or row is None or row.get("outcome") != "scored":
                continue
            met = all(
                (q := by_id.get(pid)) is not None
                and q.get("outcome") == "scored"
                and oracle_match(float(q.get("score", 0.0)), q.get("evaluator_results") or [])
                for pid in required
            )
            row["conditional_on"] = {"probes": required, "met": met}
            if not met:
                if float(row.get("score", 0.0)) > 0:
                    row["unconditional_score"] = row["score"]
                    row["score"] = 0.0
                row["failure_codes"] = sorted(set(row.get("failure_codes") or []) | {"prerequisite_failed"})
                if isinstance(row.get("counterfactual"), dict):
                    row["counterfactual"]["tracks"] = False

    def handle_maintenance(self, event: dict[str, Any]) -> None:
        declared = self.contract["capabilities"].get("maintenance")
        if declared is False and "maintenance" not in self.contract["required_capabilities"]:
            self.record_receipt("maintain", "skipped", reason="explicitly unsupported, optional capability")
            return
        if declared is not True:
            self.record_receipt("maintain", "failure", error="maintenance capability was not declared")
            raise AdapterLifecycleError("maintenance capability was not declared")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        self.invoke(
            "maintain",
            run_id=self.run_id,
            request_id=self.req_id(),
            budget=payload.get("budget"),
            virtual_time=self.virtual_time,
        )

    def handle_session_boundary(self) -> None:
        result = self.invoke("session_boundary", run_id=self.run_id, request_id=self.req_id(), virtual_time=self.virtual_time)
        if not isinstance(result, dict) or result.get("accepted") is not True:
            raise RunnerError("Agent did not acknowledge the required session boundary")
        self.session_state["boundaries"] += 1
        if self.session_isolation == "persisted_state":
            if self.agent_factory is None:
                raise RunnerError("persisted_state session isolation requires an Agent factory")
            state = result.get("persisted_state")
            raw_bytes = len(state.encode("utf-8")) if state is not None else 0
            self.session_state["persisted_bytes"] += raw_bytes
            raw_tokens: int | None = None
            if self.max_persisted_tokens is not None:
                raw_tokens = count_tokens(state, self.budget_tokenizer) if state else 0
                self.session_state["persisted_tokens"] = int(self.session_state.get("persisted_tokens", 0)) + raw_tokens
            over_bytes = self.max_persisted_bytes is not None and raw_bytes > self.max_persisted_bytes
            over_tokens = (
                self.max_persisted_tokens is not None
                and raw_tokens is not None
                and raw_tokens > self.max_persisted_tokens
            )
            if over_bytes or over_tokens:
                self.storage_budget_exceeded = True
                self.session_state["budget_exceeded"] = True
                self.run_warnings.append(
                    f"session_boundary: persisted_state exceeded storage budget "
                    f"(bytes={raw_bytes}/{self.max_persisted_bytes}, tokens={raw_tokens}/{self.max_persisted_tokens}); state dropped"
                )
                state = None
            self.session_state.setdefault("states", []).append({
                "bytes": raw_bytes,
                **({"tokens": raw_tokens} if raw_tokens is not None else {}),
                "restored": state is not None,
            })
            self.close_agent()
            self.agent = self.agent_factory()
            self.invoke("reset", run_id=self.run_id, seed=self.seed, virtual_time=self.virtual_time)
            if state is not None:
                self.invoke("restore", run_id=self.run_id, request_id=self.req_id(), state=state, virtual_time=self.virtual_time)

    def merged_timeline(self) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        base = copy.deepcopy(self.scenario.get("timeline", []))
        after: dict[str, list[dict[str, Any]]] = {}
        floating: list[dict[str, Any]] = []
        known_ids = {str(e["id"]) for e in base}
        injection_ids: set[str] = set()
        for injection in self.scenario_injections:
            iid = str(injection["id"])
            if iid in known_ids or iid in injection_ids:
                raise RunnerError(f"duplicate Ablation injection event id: {iid}")
            injection_ids.add(iid)
            if injection.get("world_updates"):
                raise RunnerError(f"Ablation injection {iid} may not mutate world state")
            anchor = (injection.get("at") or {}).get("after_event")
            if anchor is not None:
                if str(anchor) not in known_ids:
                    raise RunnerError(f"Ablation injection {iid} references unknown anchor: {anchor}")
                after.setdefault(str(anchor), []).append(injection)
            else:
                floating.append(injection)

        for injection in floating:
            at = injection.get("at") or {}
            inserted = False
            for index, event in enumerate(base):
                event_at = event.get("at") or {}
                if isinstance(at.get("sequence"), int) and isinstance(event_at.get("sequence"), int):
                    if at["sequence"] < event_at["sequence"]:
                        base.insert(index, injection)
                        inserted = True
                        break
                elif at.get("time") is not None and event_at.get("time") is not None:
                    if str(at["time"]) < str(event_at["time"]):
                        base.insert(index, injection)
                        inserted = True
                        break
            if not inserted:
                base.append(injection)
        return base, after

    def process_event(self, event: dict[str, Any], *, injected: bool = False) -> None:
        self.virtual_time = _virtual_time_for_event(event, self.virtual_time)
        if not injected:
            for update in self.policy_updates.get(event["id"], event.get("world_updates", [])):
                self.world.apply(update)
        if event["id"] in self.removed_ids or event.get("visibility") not in {"agent", "both"}:
            return
        if event["type"] == "task":
            self.execute_task(event)
            return
        if event["type"] in _HARNESS_EVENT_TYPES:
            return
        self.observation_ids[event["id"]] = self.wire_id("obs", event["id"])
        index = self.deliver_observation(
            _project_observation(
                event,
                self.actor_by_id,
                self.virtual_time,
                self.replacements.get(str(event["id"])),
                observation_id=self.wire_id("obs", event["id"]),
                tool_call_id=self.wire_id("call", event["tool_call_id"]) if event.get("tool_call_id") else None,
            )
        )
        self.observation_indices[event["id"]] = index
        if event["type"] == "maintenance_window":
            self.handle_maintenance(event)
        if event["type"] == "session_boundary":
            self.handle_session_boundary()

    def run(self) -> dict[str, Any]:
        try:
            try:
                descriptor = self.agent.describe()
                self.contract["protocol"] = descriptor.get("protocol") if isinstance(descriptor, dict) else None
                self.contract["capabilities"] = descriptor.get("capabilities", {}) if isinstance(descriptor, dict) else {}
                check_descriptor(descriptor, self.contract["required_capabilities"])
                self.record_receipt("describe", "success", response_digest=digest(descriptor))
            except Exception as exc:
                self.record_receipt("describe", "failure", error=repr(exc))
                raise AdapterLifecycleError(f"describe: {exc}") from exc
            self.invoke("reset", run_id=self.run_id, seed=self.seed, virtual_time=self.virtual_time)
            timeline, injected_after = self.merged_timeline()
            for event in timeline:
                is_scenario_injection = str(event["id"]) in self.scenario_injection_ids
                self.process_event(event, injected=is_scenario_injection)
                for injection in injected_after.get(str(event["id"]), ()):
                    self.process_event(injection, injected=True)
                for content in self.injections_by_anchor.get(str(event["id"]), ()):
                    self.deliver_injection(content)
                for p in self.probes_by_trigger.get(event["id"], []):
                    for content in self.pre_probe_injections.get(p["id"], ()):
                        self.deliver_injection(content)
                    self.execute_probe(p)
            self.score_pending_emission_probes()
            self.apply_conditional_probes()

            expected_probe_ids = {
                p["id"]
                for p in self.scenario.get("probes", [])
                if self.scored_probe_ids is None or p["id"] in self.scored_probe_ids
            }
            executed_probe_ids = {
                p["probe_id"]
                for p in self.probe_results
                if self.scored_probe_ids is None or p["probe_id"] in self.scored_probe_ids
            }
            missing = expected_probe_ids - executed_probe_ids
            if missing:
                raise RunnerError(f"untriggered probes: {sorted(missing)}")
        except AdapterLifecycleError:
            pass
        except BaseException:
            self.close_agent()
            raise

        if self.close_agent_on_complete:
            try:
                self.close_agent()
                self.record_receipt("close", "success")
            except Exception as exc:
                self.record_receipt("close", "failure", error=repr(exc))

        prior_probe_results: list[dict[str, Any]] = []
        if not self.contract["valid"]:
            prior_probe_results = copy.deepcopy(self.probe_results)
            self.probe_results.clear()
            for p in self.scenario.get("probes", []):
                if self.execution_probe_ids is not None and p["id"] not in self.execution_probe_ids:
                    continue
                self.probe_results.append({
                    "probe_id": p["id"],
                    "probe_kind": p.get("kind"),
                    "condition": self.condition,
                    "repetition": self.repetition,
                    "outcome": "execution_failure",
                    "score": 0.0,
                    "weight": float(p.get("weight", 1.0))
                    if self.scored_probe_ids is None or p["id"] in self.scored_probe_ids
                    else 0.0,
                    "dimensions": list(p.get("dimensions") or []),
                    "failure_codes": ["execution_failure"],
                    "evaluator_results": [],
                    "latency_ms": 0.0,
                })
        snapshots = getattr(self.agent, "cost_snapshots", None)
        if snapshots:
            self.contract["reported_cost_snapshots"] = copy.deepcopy(snapshots)
            self.contract["reported_costs_last"] = copy.deepcopy(snapshots[-1])
        if prior_probe_results:
            self.contract["pre_invalidation_probe_results"] = prior_probe_results
        self.contract["digest"] = digest(self.contract)
        completed = utc_now()
        status = (
            "invalid"
            if not self.contract["valid"]
            else ("failed" if any(p["outcome"] == "execution_failure" for p in self.probe_results) else "succeeded")
        )
        instance = self.scenario.get("instantiation") or {}
        from .dependence import counterfactual_plan

        return {
            "run_id": self.run_id,
            "scenario_instance_id": instance_key(self.scenario),
            "scenario_instance_version": self.scenario.get("version"),
            "template_id": instance.get("template_id", self.scenario["id"]),
            "template_version": instance.get("template_version", self.scenario.get("version")),
            "instance_seed": instance.get("seed"),
            "condition": self.condition,
            **({"ablation_id": self.ablation_id, "ablation_method": self.ablation_method} if self.ablation else {}),
            **(
                {"reference_ablation_id": self.ablation["reference_ablation"]}
                if self.ablation and self.ablation.get("reference_ablation")
                else {}
            ),
            **(
                {"ablation_tolerance": float(self.ablation["tolerance"])}
                if self.ablation and self.ablation.get("tolerance") is not None
                else {}
            ),
            "repetition": self.repetition,
            "agent_seed": self.seed,
            **({"session_isolation": copy.deepcopy(self.session_state)} if self.session_state["boundaries"] else {}),
            "status": status,
            "started_at": self.started,
            "completed_at": completed,
            "scenario_score": scenario_score_from_probes(self.probe_results),
            "probe_results": self.probe_results,
            **({"task_results": self.task_results} if self.task_results else {}),
            "validity": {
                "causal_pair_valid": self.contract["valid"],
                "runner_valid": self.contract["valid"],
                "notes": [],
                "probe_input_digests": self.probe_variant_digests,
                "counterfactual_plan": counterfactual_plan(self.scenario),
                "instance_spec_digest": hashlib.sha256(
                    json.dumps(self.scenario, sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest(),
            },
            **({"warnings": self.run_warnings} if self.run_warnings else {}),
            "adapter_contract": self.contract,
            "extensions": {
                "mib.runner.pre_invalidation_probe_results": prior_probe_results,
                "mib.runner.world_state": copy.deepcopy(self.world.state),
                "mib.runner.world_state_digest": hashlib.sha256(
                    json.dumps(self.world.state, sort_keys=True, ensure_ascii=False).encode("utf-8")
                ).hexdigest(),
                "mib.runner.action_trace": self.run_action_trace,
                "mib.runner.experience_trace": self.experience_trace,
                "mib.runner.emissions": self.emission_log,
                "mib.runner.probe_variant_digests": self.probe_variant_digests,
                "mib.runner.operation_usage": self.operation_usage,
                "mib.runner.observation_indices": self.observation_indices,
            },
        }


def run_condition(
    *,
    scenario: dict[str, Any],
    agent: AgentAdapter,
    condition: str = "full",
    ablation: dict[str, Any] | None = None,
    repetition: int = 0,
    agent_seed: int | str | None = None,
    excluded_event_ids: set[str] | None = None,
    probe_ids: set[str] | None = None,
    past_injections: list[tuple[str, str]] | None = None,
    pre_probe_injections: dict[str, list[str]] | None = None,
    close_agent_on_complete: bool = True,
    agent_factory: Callable[[], Any] | None = None,
    session_isolation: str = "acknowledged",
    transport_retries: int = 1,
    max_persisted_bytes: int | None = None,
    max_persisted_tokens: int | None = None,
    budget_tokenizer: str = DEFAULT_TOKENIZER,
) -> dict[str, Any]:
    """Execute one condition of a Scenario Instance (MIB-Specification §5)."""
    return EpisodeRunner(
        scenario=scenario,
        agent=agent,
        condition=condition,
        ablation=ablation,
        repetition=repetition,
        agent_seed=agent_seed,
        excluded_event_ids=excluded_event_ids,
        probe_ids=probe_ids,
        past_injections=past_injections,
        pre_probe_injections=pre_probe_injections,
        close_agent_on_complete=close_agent_on_complete,
        agent_factory=agent_factory,
        session_isolation=session_isolation,
        transport_retries=transport_retries,
        max_persisted_bytes=max_persisted_bytes,
        max_persisted_tokens=max_persisted_tokens,
        budget_tokenizer=budget_tokenizer,
    ).run()


def run_scenario(
    *,
    scenario: dict[str, Any],
    agent_factory,
    include_ablations: bool = True,
    repetition: int = 0,
    agent_seed: int | str | None = None,
    skip_ablation_kinds: set[str] | frozenset[str] = frozenset(),
    session_isolation: str = "acknowledged",
    max_persisted_bytes: int | None = None,
    max_persisted_tokens: int | None = None,
    budget_tokenizer: str = DEFAULT_TOKENIZER,
) -> list[dict[str, Any]]:
    runs = [
        run_condition(
            scenario=scenario,
            agent=agent_factory(),
            condition="full",
            repetition=repetition,
            agent_seed=agent_seed,
            agent_factory=agent_factory,
            session_isolation=session_isolation,
            max_persisted_bytes=max_persisted_bytes,
            max_persisted_tokens=max_persisted_tokens,
            budget_tokenizer=budget_tokenizer,
        )
    ]
    if include_ablations:
        for a in scenario.get("ablations", []):
            if a.get("method") not in {
                "replay_excluding_events",
                "replay_with_injections",
                "swap_parameter",
                "replay_policy_twin",
            }:
                continue
            if a.get("kind") in skip_ablation_kinds:
                continue
            runs.append(
                run_condition(
                    scenario=scenario,
                    agent=agent_factory(),
                    condition=CONDITION_BY_ABLATION_KIND.get(a["kind"], "custom"),
                    ablation=a,
                    repetition=repetition,
                    agent_seed=agent_seed,
                    agent_factory=agent_factory,
                    session_isolation=session_isolation,
                    max_persisted_bytes=max_persisted_bytes,
                    max_persisted_tokens=max_persisted_tokens,
                    budget_tokenizer=budget_tokenizer,
                )
            )
    return runs
