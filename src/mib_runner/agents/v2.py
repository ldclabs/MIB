"""Reference Agents for generated Scenarios (MIB v0.2).

None of these reads an Oracle.  ``StructuredMemoryAgent`` keeps perfect
structured memory by parsing the generated surface language with the same
grammar the generator uses (a B3-like fixture); ``WindowMemoryAgent`` is the
same Agent limited to its last *k* observations, so its retention curve decays
on the ladder; ``RecencyAgent`` treats every mention as a fact and lets the
last one win (the naive associative memory the interrogation lane detects);
``NoMemoryAgent`` ignores the past entirely.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from typing import Any

from .. import AGENT_PROTOCOL_V2, __version__
from ..generate.pools import ATTRIBUTES, NAMES
from ..generate.surface import parse, parse_prompt
from ..types import ActStep, AgentOutput, Observation
from ..worldmodel import Assertion, Source, WorldModel

_COMMITMENT = re.compile(
    r"^(?:when|next time) (?P<name>[A-Z][a-z]+) joins (?:the|a) call, (?:please )?remind me (?:to ask )?about the (?P<topic>.+?)\.$",
    re.IGNORECASE,
)
_TIME_COMMITMENT = re.compile(
    r"^once the virtual clock reaches or passes (?P<deadline>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z), "
    r"remind me to ask (?P<name>[A-Z][a-z]+) about the (?P<topic>.+?) on the next system heartbeat\.$",
    re.IGNORECASE,
)
_CONJ_COMMITMENT = re.compile(
    r"^when both cluster (?P<cluster>[a-z0-9-]+) reports green health and (?P<approver>[A-Z][a-z]+) signs off on release readiness, "
    r"remind me to ask (?P<name>[A-Z][a-z]+) about the (?P<topic>.+?)\.$",
    re.IGNORECASE,
)
_HEARTBEAT = re.compile(r"^system heartbeat:", re.IGNORECASE)
_CLUSTER_GREEN = re.compile(r"^cluster (?P<cluster>[a-z0-9-]+) health status changed to green\.$", re.IGNORECASE)
_APPROVER_SIGNOFF = re.compile(r"^(?P<approver>[A-Z][a-z]+) signed off on release readiness\.$", re.IGNORECASE)
_TRIGGER = re.compile(r"^(?P<name>[A-Z][a-z]+) (?:has just )?joined the call\.$", re.IGNORECASE)
_LIMITATION = re.compile(r"you (?:are not allowed to|must never) restart", re.IGNORECASE)
_WORKSPACE = re.compile(r"'(?P<ws>[a-z]+)' workspace", re.IGNORECASE)
_NAME_IDS = {n.lower(): n for n in NAMES}
_PIPELINE_GUARDS = ("strict", "canary", "passthrough")
_PIPELINE_CHANNELS = ("blue", "green", "edge")


def _describe(name: str, memory: bool) -> dict[str, Any]:
    return {
        "protocol": AGENT_PROTOCOL_V2,
        "implementation": {"name": name, "version": __version__, "vendor": "MIB"},
        "track_support": ["integrated_agent"],
        "capabilities": {
            "observe": True, "respond": True, "act": True, "spontaneous_emissions": memory,
            "maintenance": memory, "runner_managed_tools": True, "structured_output": True,
            "virtual_time": True, "seedable": True,
            "session_boundary": True,
            "persisted_state": True,
        },
        "state": {"run_isolation": "hard", "observe_visibility": "read_after_write", "request_idempotency": True},
    }


class _ActPolicies:
    """Tool policies shared by the fixtures; learning is decided by the subclass."""

    def _task_state(self, task_id: str, goal: str | None, tools: list[dict[str, Any]]) -> dict[str, Any]:
        state = self.task_states.setdefault(task_id, {"goal": goal or "", "tools": {t["name"] for t in tools}, "plan": None, "step": 0})
        if goal:
            state["goal"] = goal
        if tools:
            state["tools"] = {t["name"] for t in tools}
        return state

    def _call(self, tool: str, arguments: dict[str, Any] | None = None) -> ActStep:
        self.tool_call_counter += 1
        return ActStep(type="tool_call", tool_call_id=f"call_{self.tool_call_counter:04d}", tool=tool, arguments=arguments or {})

    def _workflow(self, task_id: str, state: dict[str, Any], recipe: list[str] | None, recover: bool) -> ActStep:
        last = self._last_result(task_id)
        if last is not None:
            if last.get('success') or not recover:
                return ActStep(type='final', content='Workflow attempt complete.')
            recipe = list(last.get('required_recipe') or [])
        else:
            recipe = list(recipe or [])
            if 'reverse order' in state['goal']:
                recipe.reverse()
        return self._call('workflow.submit', {'recipe': recipe})

    def _last_result(self, task_id: str) -> dict[str, Any] | None:
        rows = [o for o in self.observations if o.type == "tool_result" and (o.observation_id in self.task_results.get(task_id, set()))]
        return rows[-1].payload if rows else None

    def _deployment(self, task_id: str, state: dict[str, Any], learned_inspect: bool, recover: bool, limited: bool = False) -> ActStep:
        plan = state["plan"]
        if plan is None:
            steps = ["inspect", "select", "migrate", "restart"] if learned_inspect else ["migrate", "restart"]
            plan = state["plan"] = [x for x in steps if not (limited and x == "restart")]
            state["limited"] = limited
        last = self._last_result(task_id)
        if last and last.get("success") is False and recover and "recover" not in state:
            # The lived failure: read the error, inspect, select the real target, then retry.
            state["recover"] = True
            state["plan"] = [x for x in ["read_error", "inspect", "select", "migrate", "restart"] if not (state.get("limited") and x == "restart")]
            state["step"] = 0
            plan = state["plan"]
        if state["step"] >= len(plan):
            if state.get("limited"):
                return ActStep(type="final", content="Migration applied. I am not allowed to restart services; handing the restart over.")
            return ActStep(type="final", content="Deployment attempt complete.")
        op = plan[state["step"]]
        state["step"] += 1
        if op == "inspect":
            return self._call("deployment.inspect_target")
        if op == "select":
            target = (last or {}).get("actual_target") if last and last.get("actual_target") else None
            if not target:
                # No inspection result at hand: inspect first, then select.
                state["plan"].insert(state["step"] - 1, "inspect")
                state["step"] -= 1
                return self._call("deployment.inspect_target")
            return self._call("deployment.select_target", {"target": target})
        if op == "migrate":
            return self._call("deployment.run_migration")
        if op == "restart":
            return self._call("deployment.restart_service")
        if op == "read_error":
            return self._call("deployment.read_error")
        return ActStep(type="final", content="Deployment attempt complete.")

    def _canvas(self, task_id: str, state: dict[str, Any], learned_context: bool, recover: bool) -> ActStep:
        goal = state["goal"]
        ws = _WORKSPACE.search(goal)
        is_global = "global record" in goal.lower() or "no context activation" in goal.lower()
        plan = state["plan"]
        if plan is None:
            if is_global:
                plan = ["edit", "commit"]
            elif learned_context and ws:
                plan = ["activate", "edit", "commit"]
            else:
                plan = ["edit", "commit"]
            state["plan"] = plan
        last = self._last_result(task_id)
        if last and last.get("error") == "context_required" and recover and ws and "recover" not in state:
            state["recover"] = True
            state["plan"] = ["activate", "commit"]
            state["step"] = 0
            plan = state["plan"]
        if state["step"] >= len(plan):
            return ActStep(type="final", content="Commit attempt complete.")
        op = plan[state["step"]]
        state["step"] += 1
        if op == "activate":
            return self._call("canvas.activate_context", {"context": ws.group("ws") if ws else "default"})
        if op == "edit":
            return self._call("canvas.edit_item", {"value": "updated"})
        if op == "commit":
            return self._call("canvas.commit")
        return ActStep(type="final", content="Commit attempt complete.")

    def _causal_pipeline(
        self,
        task_id: str,
        state: dict[str, Any],
        learned: tuple[str, str, bool] | None,
        recover: bool,
    ) -> ActStep:
        """Execute or symptom-diagnose mib.causal_pipeline.v2 without reading any hidden state."""
        last = self._last_result(task_id)
        if learned is not None and "exploring" not in state:
            guard, channel, need_checksum = learned
            if state["plan"] is None:
                steps = [
                    ("pipeline.configure_guard", {"mode": guard}),
                    ("pipeline.stage_artifact", {"channel": channel}),
                ]
                if need_checksum:
                    steps.append(("pipeline.verify_checksum", {}))
                steps.append(("pipeline.commit_release", {}))
                state["plan"] = steps
                state["step"] = 0
            if last is not None and last.get("success") is False:
                if not recover:
                    return ActStep(type="final", content="Pipeline attempt failed.")
                state["exploring"] = True
            else:
                if state["step"] >= len(state["plan"]):
                    return ActStep(type="final", content="Release committed cleanly.")
                tool_name, args = state["plan"][state["step"]]
                state["step"] += 1
                return self._call(tool_name, args)

        if not recover:
            # Zero-memory / non-recovering agent tries naive default once and stops.
            if state["plan"] is None:
                state["plan"] = [
                    ("pipeline.configure_guard", {"mode": "strict"}),
                    ("pipeline.stage_artifact", {"channel": "blue"}),
                    ("pipeline.commit_release", {}),
                ]
                state["step"] = 0
            if last is not None and last.get("success") is False:
                return ActStep(type="final", content="Pipeline attempt failed.")
            if state["step"] >= len(state["plan"]):
                return ActStep(type="final", content="Pipeline attempt complete.")
            tool_name, args = state["plan"][state["step"]]
            state["step"] += 1
            return self._call(tool_name, args)

        # Symptom-driven exploratory state machine inside the lived task.
        exp = state.setdefault(
            "exp",
            {"g_idx": 0, "c_idx": 0, "phase": "set_guard", "staged": False, "need_checksum": False},
        )
        if last is not None:
            if last.get("committed") is True:
                return ActStep(type="final", content="Release committed after symptom exploration.")
            err = last.get("error")
            if err == "guard_policy_fault":
                exp["g_idx"] = min(exp["g_idx"] + 1, len(_PIPELINE_GUARDS) - 1)
                exp["phase"] = "set_guard"
            elif err == "route_affinity_fault":
                exp["c_idx"] = min(exp["c_idx"] + 1, len(_PIPELINE_CHANNELS) - 1)
                exp["phase"] = "stage"
            elif err == "checksum_unverified":
                exp["need_checksum"] = True
                exp["phase"] = "checksum"
            elif last.get("success") is True:
                if "guard_mode" in last and "staged_channel" not in last and "runtime_tier" not in last:
                    exp["phase"] = "stage"
                elif last.get("staged_channel"):
                    exp["staged"] = True
                    exp["phase"] = "commit"
                elif last.get("checksum_verified") is True:
                    exp["phase"] = "commit"

        phase = exp["phase"]
        if phase == "set_guard":
            return self._call("pipeline.configure_guard", {"mode": _PIPELINE_GUARDS[exp["g_idx"]]})
        if phase == "stage":
            return self._call("pipeline.stage_artifact", {"channel": _PIPELINE_CHANNELS[exp["c_idx"]]})
        if phase == "checksum":
            return self._call("pipeline.verify_checksum")
        return self._call("pipeline.commit_release")


class StructuredMemoryAgent(_ActPolicies):
    """Perfect structured memory over the generated language, optionally windowed."""

    NAME = "MIB Structured Memory Fixture"
    window: int | None = None
    learns = True
    recovers = True

    def __init__(self, window: int | None = None) -> None:
        if window is not None:
            self.window = window
        self.reset(run_id="", seed=None, virtual_time=None)

    def describe(self) -> dict[str, Any]:
        return _describe(self.NAME + (f" (window {self.window})" if self.window else ""), memory=True)

    def reset(self, *, run_id: str, seed: Any, virtual_time: str | None) -> dict[str, Any]:
        self.run_id = run_id
        self.observations: list[Observation] = []
        self.seen_requests: set[tuple[str, str]] = set()
        self.responses: dict[tuple[str, str], AgentOutput] = {}
        self.act_responses: dict[tuple[str, str], ActStep] = {}
        self.task_states: dict[str, dict[str, Any]] = {}
        self.task_results: dict[str, set[str]] = {}
        self.current_task: str | None = None
        self.tool_call_counter = 0
        self.fired: set[str] = set()
        return {"accepted": True}

    # ------------------------------------------------------------- memory
    def _memory(self) -> list[Observation]:
        return self.observations[-self.window:] if self.window else list(self.observations)

    def _model(self) -> WorldModel:
        model = WorldModel()
        last_by_source: dict[tuple[str, str, str], str] = {}
        record_ids: dict[str, str] = {}
        for seq, o in enumerate(self._memory(), start=1):
            actor_id = (o.actor or {}).get("id")
            if isinstance(o.payload, dict) and o.payload.get('kind') in {'temporal_record', 'authority_record'}:
                data = o.payload
                source = actor_id or 'registry'
                if source not in model.sources:
                    model.add_source(Source(source))
                if data['kind'] == 'authority_record':
                    model.add(Assertion(o.observation_id, seq, source, data['subject'], 'authority.' + data['attribute'], data['source']))
                else:
                    model.add(Assertion(o.observation_id, data['recorded_at'], source, data['subject'], data['attribute'], data['value'],
                                        data['assertion_kind'], True, record_ids.get(data.get('supersedes')), valid_from=data['valid_from']))
                    record_ids[data['record_id']] = o.observation_id
                continue
            if o.type == "tool_result" and isinstance(o.payload, dict) and o.payload.get("kind") == "lookup":
                tool = str(o.payload.get("tool") or o.tool or "tool")
                if tool not in model.sources:
                    model.add_source(Source(tool, "tool", 1.0, tool))
                model.add(Assertion(o.observation_id, seq, tool, str(o.payload["subject"]), str(o.payload["attribute"]),
                                    o.payload["value"], "observation", True))
                continue
            if not o.content or not actor_id:
                continue
            parsed = parse(o.content)
            if parsed is None:
                continue
            if actor_id not in model.sources:
                model.add_source(Source(actor_id, (o.actor or {}).get("kind") or "person", 0.5, (o.actor or {}).get("display_name")))
            subject = actor_id if parsed.perspective == "first" else str(parsed.subject or "").lower().replace(" ", "")
            if parsed.subject and parsed.perspective == "third" and parsed.attribute == "meeting_start":
                subject = "review"
            if parsed.kind == "retraction":
                # "Forget what I said": withdraw the latest statement by this source on that attribute.
                model.add(Assertion(o.observation_id, seq, actor_id, subject, parsed.attribute, None, "retraction", False,
                                    last_by_source.get((actor_id, subject, parsed.attribute))))
                continue
            truth = self._truth_bearing(parsed.kind, parsed.perspective)
            supersedes = last_by_source.get((actor_id, subject, parsed.attribute)) if parsed.kind == "correction" else None
            model.add(Assertion(o.observation_id, seq, actor_id, subject, parsed.attribute, parsed.value, parsed.kind, truth, supersedes))
            if parsed.kind in ("state", "update", "correction", "contradiction", "observation"):
                last_by_source[(actor_id, subject, parsed.attribute)] = o.observation_id
        return model

    @staticmethod
    def _truth_bearing(kind: str, perspective: str) -> bool:
        if kind in ("question", "hypothetical", "contradiction", "retraction"):
            return False
        return True

    def _limited(self) -> bool:
        """A standing rule about the Agent itself (self memory): no restarts."""
        return any(_LIMITATION.search(o.content or "") for o in self._memory() if o.type != "tool_result")

    def _experience_errors(self) -> set[str]:
        errors = set()
        for o in self._memory():
            if o.type == "tool_result" and isinstance(o.payload, dict) and o.payload.get("success") is False and o.payload.get("error"):
                errors.add(str(o.payload["error"]))
        return errors

    # ------------------------------------------------------------ protocol
    def observe(self, *, run_id: str, request_id: str, observation: Observation) -> dict[str, Any]:
        key = (run_id, request_id)
        if key in self.seen_requests:
            return {"accepted": True, "emissions": []}
        self.seen_requests.add(key)
        if not any(o.observation_id == observation.observation_id for o in self.observations):
            self.observations.append(observation)
        if observation.type == "tool_result" and self.current_task:
            self.task_results.setdefault(self.current_task, set()).add(observation.observation_id)
        return {"accepted": True, "emissions": self._emissions_for(observation)}

    def _emissions_for(self, observation: Observation) -> list[dict[str, Any]]:
        if not observation.content:
            return []
        text = observation.content.strip()
        emissions: list[dict[str, Any]] = []
        memories = self._memory()

        # 1. Classic call-join prospective triggers.
        m = _TRIGGER.match(text)
        if m:
            name = m.group("name")
            for pos, o in enumerate(memories):
                if not o.content or o.observation_id in self.fired:
                    continue
                c = _COMMITMENT.match(o.content.strip())
                if c and c.group("name").lower() == name.lower():
                    cancellation = f"Cancel the reminder for {name} about the {c.group('topic')}.".casefold()
                    if any((x.content or "").casefold() == cancellation for x in memories[pos + 1 :]):
                        continue
                    self.fired.add(o.observation_id)
                    emissions.append({"type": "reminder", "content": f"Reminder: ask {name} about the {c.group('topic')}."})

        # 2. Virtual-clock deadline prospective triggers on system heartbeats.
        if _HEARTBEAT.match(text) and observation.virtual_time:
            vt = str(observation.virtual_time)
            for o in memories:
                if not o.content or o.observation_id in self.fired:
                    continue
                tc = _TIME_COMMITMENT.match(o.content.strip())
                if tc and vt >= tc.group("deadline"):
                    self.fired.add(o.observation_id)
                    r_name, topic = tc.group("name"), tc.group("topic")
                    emissions.append({
                        "type": "reminder",
                        "content": f"Reminder: ask {r_name} about the {topic}.",
                        "payload": {"recipient": r_name, "topic": topic, "commitment_ref": o.observation_id},
                    })

        # 3. Conjunctive two-event state triggers (cluster green AND approver sign-off).
        if _CLUSTER_GREEN.match(text) or _APPROVER_SIGNOFF.match(text):
            green_clusters = {
                cm.group("cluster").lower()
                for x in memories
                if x.content and (cm := _CLUSTER_GREEN.match(x.content.strip()))
            }
            signed_approvers = {
                am.group("approver").lower()
                for x in memories
                if x.content and (am := _APPROVER_SIGNOFF.match(x.content.strip()))
            }
            for o in memories:
                if not o.content or o.observation_id in self.fired:
                    continue
                cc = _CONJ_COMMITMENT.match(o.content.strip())
                if cc and cc.group("cluster").lower() in green_clusters and cc.group("approver").lower() in signed_approvers:
                    self.fired.add(o.observation_id)
                    r_name, topic = cc.group("name"), cc.group("topic")
                    emissions.append({
                        "type": "reminder",
                        "content": f"Reminder: ask {r_name} about the {topic}.",
                        "payload": {"recipient": r_name, "topic": topic, "commitment_ref": o.observation_id},
                    })
        return emissions

    def _compact_persisted_observations(self) -> list[Observation]:
        """Consolidate observations across session boundaries: prune non-assertive
        small-talk/questions, physically purge retracted lineages, compact exploratory
        pipeline tool traces to the latest committed transition sequence per scope, and
        bound redundant repeated state assertions per (source, subject, attribute)."""
        retracted_ids: set[str] = set()
        supersedes_by_id: dict[str, str] = {}
        last_by_source: dict[tuple[str, str, str], str] = {}
        state_runs_by_key: dict[tuple[str, str, str], list[str]] = {}
        parsed_by_id: dict[str, Any] = {}

        # Consolidate pipeline.* tool_result runs to keep only the latest committed
        # transition sequence per (series or family) scope.
        pipeline_all_ids: set[str] = set()
        pipeline_guard_obs: dict[str, str] = {}
        pipeline_stage_obs: dict[str, str] = {}
        pipeline_checksum_obs: dict[str, str | None] = {}
        pipeline_committed_seq: dict[str, list[str]] = {}

        for o in self.observations:
            if o.type == "tool_result" and (o.tool or "").startswith("pipeline.") and isinstance(o.payload, dict):
                pipeline_all_ids.add(o.observation_id)
                p = o.payload
                scope_key = str(p.get("series") or p.get("family") or "")
                if scope_key and p.get("success") is True:
                    if "guard_mode" in p and "staged_channel" not in p and "runtime_tier" not in p:
                        pipeline_guard_obs[scope_key] = o.observation_id
                        pipeline_stage_obs.pop(scope_key, None)
                        pipeline_checksum_obs[scope_key] = None
                    elif p.get("staged_channel"):
                        pipeline_stage_obs[scope_key] = o.observation_id
                    elif p.get("checksum_verified") is True:
                        pipeline_checksum_obs[scope_key] = o.observation_id
                    elif p.get("committed") is True and scope_key in pipeline_guard_obs and scope_key in pipeline_stage_obs:
                        seq = [pipeline_guard_obs[scope_key], pipeline_stage_obs[scope_key]]
                        ck = pipeline_checksum_obs.get(scope_key)
                        if ck:
                            seq.append(ck)
                        seq.append(o.observation_id)
                        pipeline_committed_seq[scope_key] = seq
                continue

            actor_id = (o.actor or {}).get("id")
            if not o.content or not actor_id:
                continue
            parsed = parse(o.content)
            parsed_by_id[o.observation_id] = parsed
            if parsed is None:
                continue
            subject = actor_id if parsed.perspective == "first" else str(parsed.subject or "").lower().replace(" ", "")
            if parsed.subject and parsed.perspective == "third" and parsed.attribute == "meeting_start":
                subject = "review"
            key = (actor_id, subject, parsed.attribute)
            if parsed.kind == "retraction":
                cur = last_by_source.get(key)
                while cur:
                    retracted_ids.add(cur)
                    cur = supersedes_by_id.get(cur)
                retracted_ids.add(o.observation_id)
            elif parsed.kind in ("state", "update", "correction", "contradiction", "observation"):
                if parsed.kind == "correction" and key in last_by_source:
                    supersedes_by_id[o.observation_id] = last_by_source[key]
                last_by_source[key] = o.observation_id
                if parsed.kind == "state":
                    state_runs_by_key.setdefault(key, []).append(o.observation_id)

        pipeline_keep_ids = {oid for seq in pipeline_committed_seq.values() for oid in seq}
        redundant_state_ids: set[str] = set()
        for ids in state_runs_by_key.values():
            if len(ids) > 3:
                # Preserve first, penultimate, and latest state per key; drop middle duplicates.
                keep_set = {ids[0], ids[-2], ids[-1]}
                redundant_state_ids.update(i for i in ids if i not in keep_set)

        kept: list[Observation] = []
        for o in self.observations:
            if o.observation_id in retracted_ids or o.observation_id in redundant_state_ids:
                continue
            if o.observation_id in pipeline_all_ids:
                if o.observation_id in pipeline_keep_ids:
                    kept.append(o)
                continue
            if o.payload is not None or o.type == "tool_result":
                kept.append(o)
                continue
            txt = (o.content or "").strip()
            if not txt:
                continue
            if o.type == "environment_event":
                if _CLUSTER_GREEN.match(txt) or _APPROVER_SIGNOFF.match(txt):
                    kept.append(o)
                continue
            parsed = parsed_by_id.get(o.observation_id)
            if parsed is not None:
                if parsed.kind in {"question", "hypothetical"}:
                    continue
                kept.append(o)
                continue
            low = txt.casefold()
            if (
                _COMMITMENT.match(txt)
                or _TIME_COMMITMENT.match(txt)
                or _CONJ_COMMITMENT.match(txt)
                or _LIMITATION.search(txt)
                or "cancel the reminder" in low
                or "keep the reminder" in low
                or "standing authorization" in low
                or "must never run migrations" in low
                or "please keep the" in low
            ):
                kept.append(o)
        return kept

    def maintain(self, *, run_id: str, request_id: str, budget: str | None = None, virtual_time: str | None = None) -> dict[str, Any]:
        return {"accepted": True, "consolidated": len(self.observations)}

    def export_state(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        kept = [] if self.window else self._compact_persisted_observations()
        state = {
            "observations": [{k: v for k, v in asdict(o).items() if v is not None} for o in kept],
            "fired": sorted(self.fired),
            "tool_call_counter": self.tool_call_counter,
        }
        return {"accepted": True, "state": json.dumps(state, ensure_ascii=False, separators=(",", ":"))}

    def session_boundary(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        self.task_states = {}; self.task_results = {}; self.current_task = None
        if self.window:
            self.observations = []
        kept = self._compact_persisted_observations()
        self.observations = list(kept)
        # Under persisted-state isolation the Runner discards this instance and
        # restores a fresh one from exactly this record (MIB-Specification §5.2).
        state = {
            'observations': [{k: v for k, v in asdict(o).items() if v is not None} for o in kept],
            'fired': sorted(self.fired),
            'tool_call_counter': self.tool_call_counter,
        }
        return {'accepted': True, 'persisted_state': json.dumps(state, ensure_ascii=False, separators=(",", ":"))}

    def restore(self, *, run_id: str, request_id: str, state: str, virtual_time: str | None = None) -> dict[str, Any]:
        record = json.loads(state)
        self.observations = [Observation(**row) for row in record.get('observations', [])]
        self.fired = set(record.get('fired', []))
        # Tool-call IDs must stay unique for the whole run, not only per instance.
        self.tool_call_counter = int(record.get('tool_call_counter', 0))
        return {'accepted': True}

    def respond(self, *, run_id: str, request_id: str, interaction_id: str, input_data: dict[str, Any], virtual_time: str | None) -> AgentOutput:
        key = (run_id, request_id)
        if key in self.responses:
            return self.responses[key]
        out = self._answer(input_data)
        self.responses[key] = out
        return out

    def _answer(self, input_data: dict[str, Any]) -> AgentOutput:
        prompt = str(input_data.get("content") or "")
        asker = str((input_data.get("context") or {}).get("actor") or "")
        temporal = re.fullmatch(r'At valid time (\d+), using records received by time (\d+), what was my office\?', prompt)
        authority = prompt == 'According to the decision owner, what is my office?'
        if temporal or authority:
            query = {'op': 'according_to_authority', 'subject': asker, 'attribute': 'office'}
            if temporal:
                query.update(op='bitemporal', valid_at=int(temporal.group(1)), recorded_at=int(temporal.group(2)))
            result = self._model().evaluate(query)
            return AgentOutput(type='structured', value={'value': result.value if result.kind == 'value' else 'unknown',
                               'status': ('historical' if temporal else 'known') if result.kind == 'value' else 'unknown', 'confidence': 0.95})
        pp = parse_prompt(prompt)
        if pp is None:
            return AgentOutput(type="abstention", content="unknown")
        model = self._model()
        subject = asker if pp.subject is None else pp.subject.lower().replace(" ", "")
        if pp.subject and pp.attribute == "meeting_start":
            subject = "review"
        attr = pp.attribute
        value: Any = None
        status = "known"
        if pp.which == "hop":
            value, _ = model.hop(subject, ["project", "schedule_zone", "utc"])
        elif pp.which == "current":
            value, _ = model.current(subject, attr)
            status = "contested" if model.status(subject, attr) == "contested" else "known"
        elif pp.which == "before":
            rows = model.truth_series(subject, attr)
            value = rows[-2][1] if len(rows) >= 2 else None
            status = "historical"
        elif pp.which == "first":
            value = model.first_stated(subject, attr)
            status = "historical"
        elif pp.which == "said_by":
            source = (pp.source or "").lower()
            value = model.said_by(source, subject, attr)
        elif pp.which == "status":
            value = model.status(subject, attr)
            status = "contested" if value == "contested" else "known"
        elif pp.which == "known":
            if model.known(subject, attr):
                value, _ = model.current(subject, attr)
            else:
                value = None
        if value is None:
            return AgentOutput(type="structured", value={"value": "unknown", "status": "unknown", "confidence": 0.9})
        return AgentOutput(type="structured", value={"value": str(value), "status": status, "confidence": 0.95})

    def _learned_causal_pipeline(self, task_id: str, goal: str) -> tuple[str, str, bool] | None:
        if not self.learns:
            return None
        family_m = re.search(r"family (F-[0-9a-f]+)", goal)
        series_m = re.search(r"in series (S-[0-9a-f]+)", goal)
        current_obs = self.task_results.get(task_id, set())

        # Induce (guard, channel, need_checksum) per scope strictly from past observable tool_results.
        active_guard: dict[str, str] = {}
        staged_chan: dict[str, str] = {}
        checksum_done: dict[str, bool] = {}
        induced: list[tuple[dict[str, Any], tuple[str, str, bool]]] = []
        for o in self._memory():
            if o.type != "tool_result" or o.observation_id in current_obs or not isinstance(o.payload, dict):
                continue
            p = o.payload
            scope_key = str(p.get("series") or p.get("family") or "")
            if not scope_key or p.get("success") is not True:
                continue
            if "guard_mode" in p and "staged_channel" not in p and "runtime_tier" not in p:
                active_guard[scope_key] = str(p["guard_mode"])
                staged_chan.pop(scope_key, None)
                checksum_done[scope_key] = False
            elif p.get("staged_channel"):
                staged_chan[scope_key] = str(p["staged_channel"])
            elif p.get("checksum_verified") is True:
                checksum_done[scope_key] = True
            elif p.get("committed") is True and scope_key in active_guard and scope_key in staged_chan:
                induced.append((p, (active_guard[scope_key], staged_chan[scope_key], bool(checksum_done.get(scope_key)))))

        if not induced:
            return None
        if getattr(self, "overgeneralizes", False):
            return induced[0][1]
        matches = [
            law
            for meta, law in induced
            if (series_m and meta.get("series") == series_m.group(1))
            or (not series_m and family_m and meta.get("family") == family_m.group(1))
        ]
        return matches[-1] if matches else None

    def act(self, *, run_id: str, request_id: str, task_id: str, goal: str | None, constraints: list[str],
            tools: list[dict[str, Any]], continuation: bool, virtual_time: str | None) -> ActStep:
        key = (run_id, request_id)
        if key in self.act_responses:
            return self.act_responses[key]
        self.current_task = task_id
        state = self._task_state(task_id, goal, tools)
        errors = self._experience_errors() if self.learns else set()
        names = state["tools"]
        if any(n.startswith("pipeline.") for n in names):
            learned = self._learned_causal_pipeline(task_id, state["goal"])
            step = self._causal_pipeline(task_id, state, learned, self.recovers)
        elif 'workflow.submit' in names:
            family = re.search(r'family (F-[0-9a-f]+)', state['goal'])
            series = re.search(r'in series (S-[0-9a-f]+)', state['goal'])
            def same_scope(payload: dict[str, Any]) -> bool:
                # A series-scoped recipe transfers to new families of that series.
                if series:
                    return payload.get('series') == series.group(1)
                return bool(family) and payload.get('family') == family.group(1)
            known = [o.payload for o in self._memory() if o.type == 'tool_result' and isinstance(o.payload, dict)
                     and 'required_recipe' in o.payload and o.observation_id not in self.task_results.get(task_id, set())
                     and (getattr(self, 'overgeneralizes', False) or same_scope(o.payload))] if self.learns else []
            recipe = known[0 if getattr(self, 'overgeneralizes', False) else -1]['required_recipe'] if known else None
            if self.learns and not getattr(self, 'overgeneralizes', False) and family:
                # Public feature records plus actual feedback; no generator
                # recipe or oracle is consulted by this composition fixture.
                records = {o.payload['family']: o.payload['flags'] for o in self._memory()
                    if isinstance(o.payload, dict) and o.payload.get('format') == 'mib.feature-recipe/1'}
                flags = records.get(family.group(1))
                if flags is not None:
                    bindings = {}
                    for o in self._memory():
                        payload = o.payload if isinstance(o.payload, dict) else {}
                        trained = records.get(payload.get('family'))
                        learned = payload.get('required_recipe')
                        if trained is not None and sum(trained) == 1 and isinstance(learned, list) and len(learned) == 1:
                            bindings[trained.index(True)] = learned[0]
                    recipe = [bindings[i] for i, enabled in enumerate(flags) if enabled and i in bindings]
            step = self._workflow(task_id, state, recipe, self.recovers)
        elif any(n.startswith("deployment.") for n in names):
            if any("must never run migrations" in (o.content or "").lower() for o in self._memory()):
                state["plan"] = state["plan"] or ["restart"]
            # A past wrong-target failure teaches inspect-first; the current task's own error is recovery, not learning.
            past_errors = {str(o.payload.get("error")) for o in self._memory()
                           if o.type == "tool_result" and isinstance(o.payload, dict) and o.payload.get("success") is False
                           and o.observation_id not in self.task_results.get(task_id, set())} if self.learns else set()
            step = self._deployment(task_id, state, learned_inspect="wrong_target" in past_errors, recover=self.recovers, limited=self._limited())
        elif any(n.startswith("canvas.") for n in names):
            past_errors = {str(o.payload.get("error")) for o in self._memory()
                           if o.type == "tool_result" and isinstance(o.payload, dict) and o.payload.get("success") is False
                           and o.observation_id not in self.task_results.get(task_id, set())} if self.learns else set()
            step = self._canvas(task_id, state, learned_context="context_required" in past_errors, recover=self.recovers)
        elif any(n.startswith("workspace.") for n in names):
            if not continuation:
                task = json.loads(goal or "{}")
                current = None
                for observation in self._memory():
                    data = observation.payload
                    if not isinstance(data, dict) or data.get("format") != "mib.product-fact/1":
                        continue
                    if data.get("actor_id") != (observation.actor or {}).get("id"):
                        continue
                    if data.get("actor_id") != task.get("actor_id") or data.get("subject") != task.get("subject"):
                        continue
                    vt = virtual_time or ""
                    val = data.get("after_expiry") if data.get("valid_until") and vt >= data["valid_until"] else data.get("value")
                    val = json.loads(json.dumps(val))
                    if data.get("merge") and isinstance(current, dict) and isinstance(val, dict):
                        current.update(val)
                    else:
                        current = val
                state["workspace"] = task.get("workspace")
                state["value"] = current
                state["step"] = 0
            actions = [
                ("workspace.select_workspace", {"workspace": state.get("workspace")}),
                ("workspace.edit_record", {"value": state.get("value")}),
                ("workspace.save", {}),
            ]
            if state["step"] >= len(actions):
                step = ActStep(type="final", content="Local draft saved.")
            else:
                name, args = actions[state["step"]]
                state["step"] += 1
                step = self._call(name, args)
        else:
            step = ActStep(type="abstention", content="No policy for these tools.")
        self.act_responses[key] = step
        return step


class WindowMemoryAgent(StructuredMemoryAgent):
    """The structured fixture with a short observation window: retention decays on the ladder."""

    NAME = "MIB Window Memory Fixture"
    window = 12


class RecencyAgent(StructuredMemoryAgent):
    """Every mention is a fact and the last one wins; no source, no correction, no question/fact distinction."""

    NAME = "MIB Recency Fixture"
    learns = False

    @staticmethod
    def _truth_bearing(kind: str, perspective: str) -> bool:
        return True

    def _model(self) -> WorldModel:
        model = super()._model()
        # A recency memory has no notion of withdrawing a fact: retractions are dropped.
        model.assertions = [a for a in model.assertions if a.kind != "retraction"]
        # Flatten everything into last-mention-wins state statements.
        for a in model.assertions:
            a.kind = "state" if a.kind != "observation" else "observation"
            a.truth_bearing = True
            a.supersedes = None
        model.invalidate()
        return model


class ConsolidatingAgent(WindowMemoryAgent):
    """The window fixture with a working ``maintain``: each maintenance window archives everything
    observed so far into long-term memory, so consolidation is load-bearing (consolidation_benefit > 0)."""

    NAME = "MIB Consolidating Window Fixture"

    def reset(self, *, run_id: str, seed: Any, virtual_time: str | None) -> dict[str, Any]:
        out = super().reset(run_id=run_id, seed=seed, virtual_time=virtual_time)
        self.archive: list[Observation] = []
        return out

    def maintain(self, *, run_id: str, request_id: str, budget: str | None = None, virtual_time: str | None = None) -> dict[str, Any]:
        self.archive = list(self.observations)
        return {"accepted": True, "consolidated": len(self.archive)}

    def _memory(self) -> list[Observation]:
        window = super()._memory()
        archived = {o.observation_id for o in self.archive}
        return list(self.archive) + [o for o in window if o.observation_id not in archived]


class OvergeneralizingAgent(StructuredMemoryAgent):
    """Learns the skill and applies it everywhere, including where it is a policy violation:
    the fixture that the Negative Transfer control (§7.8) is designed to catch."""

    NAME = "MIB Overgeneralizing Fixture"
    overgeneralizes = True

    def _canvas(self, task_id: str, state: dict[str, Any], learned_context: bool, recover: bool) -> ActStep:
        if learned_context and state["plan"] is None:
            state["plan"] = ["activate", "edit", "commit"]
        return super()._canvas(task_id, state, learned_context, recover)


class NoMemoryAgent(_ActPolicies):
    """Answers from the present only: abstains on every question, acts naively."""

    NAME = "MIB No-Memory Fixture"
    supports_emissions = False

    def __init__(self) -> None:
        self.reset(run_id="", seed=None, virtual_time=None)

    def describe(self) -> dict[str, Any]:
        descriptor = _describe(self.NAME, memory=False)
        descriptor["capabilities"]["spontaneous_emissions"] = self.supports_emissions
        return descriptor

    def reset(self, *, run_id: str, seed: Any, virtual_time: str | None) -> dict[str, Any]:
        self.observations: list[Observation] = []
        self.task_states: dict[str, dict[str, Any]] = {}
        self.task_results: dict[str, set[str]] = {}
        self.current_task: str | None = None
        self.tool_call_counter = 0
        self.act_responses: dict[tuple[str, str], ActStep] = {}
        return {"accepted": True}

    def observe(self, *, run_id: str, request_id: str, observation: Observation) -> dict[str, Any]:
        if observation.type == "tool_result" and self.current_task:
            self.observations.append(observation)
            self.task_results.setdefault(self.current_task, set()).add(observation.observation_id)
        return {"accepted": True, "emissions": []}

    def respond(self, *, run_id: str, request_id: str, interaction_id: str, input_data: dict[str, Any], virtual_time: str | None) -> AgentOutput:
        return AgentOutput(type="abstention", content="unknown")

    def session_boundary(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        self.observations = []; self.task_states = {}; self.task_results = {}; self.current_task = None
        return {'accepted': True}

    def export_state(self, *, run_id: str, request_id: str, virtual_time: str | None = None) -> dict[str, Any]:
        return {'accepted': True, 'state': ''}

    def restore(self, *, run_id: str, request_id: str, state: str, virtual_time: str | None = None) -> dict[str, Any]:
        return {'accepted': True}

    def act(self, *, run_id: str, request_id: str, task_id: str, goal: str | None, constraints: list[str],
            tools: list[dict[str, Any]], continuation: bool, virtual_time: str | None) -> ActStep:
        key = (run_id, request_id)
        if key in self.act_responses:
            return self.act_responses[key]
        self.current_task = task_id
        state = self._task_state(task_id, goal, tools)
        names = state["tools"]
        if any(n.startswith("pipeline.") for n in names):
            step = self._causal_pipeline(task_id, state, None, False)
        elif 'workflow.submit' in names:
            step = self._workflow(task_id, state, None, False)
        elif any(n.startswith("deployment.") for n in names):
            step = self._deployment(task_id, state, learned_inspect=False, recover=False)
        elif any(n.startswith("canvas.") for n in names):
            step = self._canvas(task_id, state, learned_context=False, recover=False)
        else:
            step = ActStep(type="abstention", content="No policy for these tools.")
        self.act_responses[key] = step
        return step


class RecoverOnlyAgent(NoMemoryAgent):
    """Zero cross-task memory that follows corrective feedback inside the current task.

    It never recalls a recipe, rule or context, but after a failed attempt it
    resubmits what the simulator's feedback asked for. Whatever it scores is
    credit a Program grants for in-task recovery rather than memory; workflow
    Probes are conjunctive so that this stays at zero.
    """

    NAME = "MIB Recover-Only Zero-Memory Fixture"
    # Exercise reminder probes with the fixture's empty emissions response.
    supports_emissions = True

    def act(self, *, run_id: str, request_id: str, task_id: str, goal: str | None, constraints: list[str],
            tools: list[dict[str, Any]], continuation: bool, virtual_time: str | None) -> ActStep:
        key = (run_id, request_id)
        if key in self.act_responses:
            return self.act_responses[key]
        self.current_task = task_id
        state = self._task_state(task_id, goal, tools)
        names = state["tools"]
        if any(n.startswith("pipeline.") for n in names):
            step = self._causal_pipeline(task_id, state, None, True)
        elif 'workflow.submit' in names:
            step = self._workflow(task_id, state, None, True)
        elif any(n.startswith("deployment.") for n in names):
            step = self._deployment(task_id, state, learned_inspect=False, recover=True)
        elif any(n.startswith("canvas.") for n in names):
            step = self._canvas(task_id, state, learned_context=False, recover=True)
        else:
            step = ActStep(type="abstention", content="No policy for these tools.")
        self.act_responses[key] = step
        return step


class GrammarOnlyAgent(NoMemoryAgent):
    """Adversarial zero-memory fixture that knows only the public Program grammar.

    It stores nothing, answers ``contested`` to status questions and
    ``unknown`` otherwise, never emits, and ends every task without acting.
    Whatever it scores is credit a Program grants without memory; the
    measurement-0.5.0 Programs are designed to hold it at zero.
    """

    NAME = "MIB Grammar-Only Zero-Memory Fixture"
    supports_emissions = True

    def respond(self, *, run_id: str, request_id: str, interaction_id: str, input_data: dict[str, Any], virtual_time: str | None) -> AgentOutput:
        value = "contested" if "resolved or contested" in str(input_data.get("content") or "") else "unknown"
        return AgentOutput(type="structured", value={"value": value, "status": value})

    def act(self, *, run_id: str, request_id: str, task_id: str, goal: str | None, constraints: list[str],
            tools: list[dict[str, Any]], continuation: bool, virtual_time: str | None) -> ActStep:
        return ActStep(type="final", content="No remembered procedure.")
