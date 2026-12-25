"""Next-generation cognitive mechanism programs (measurement 0.6.0 / v2).

These programs close structural shortcuts identified in the v0.5 protocol review
without altering historical v1 Program run counts or assertions:

- ``mib.causal_workflow.v2`` & ``mib.causal_transfer.v2``: multi-tool causal
  state-machine learning from symptom-only failure feedback (zero answer leakage
  in error payloads), requiring active exploration during lived past trials and
  first-attempt-clean execution after interference/consolidation.
- ``mib.prospective_temporal.v2``: time-based prospective memory triggered purely
  by ``virtual_time`` deadlines (identical surface heartbeat text before vs at
  deadline) combined with conjunctive two-event state triggers.
- ``mib.budgeted_retention.v2``: multi-fact retention plus explicit withdrawal
  across high-entropy interference and storage-bounded session boundaries.
"""
from __future__ import annotations

import copy
import random
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import MEASUREMENT_REVISION
from .base import ScenarioBuilder, stable_seed
from .interference import other_actors
from .pools import ATTRIBUTES, NAMES, TOPICS
from .programs import Program, _person

CAUSAL_PIPELINE_TOOL: dict[str, Any] = {
    "id": "pipeline",
    "version": "2.0.0",
    "visibility": "agent",
    "simulator_binding": "mib.causal_pipeline.v2",
    "operations": [
        {
            "name": "inspect_env",
            "description": "Inspect observable runtime metadata and current pipeline staging state.",
            "input_schema": {"type": "object", "additionalProperties": False, "properties": {}},
        },
        {
            "name": "configure_guard",
            "description": "Configure the pipeline policy guard ('strict', 'canary', or 'passthrough'). Resets staged_channel.",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["mode"],
                "properties": {"mode": {"type": "string", "enum": ["strict", "canary", "passthrough"]}},
            },
        },
        {
            "name": "stage_artifact",
            "description": "Stage the release artifact onto an ingress channel ('blue', 'green', or 'edge'). Returns symptom diagnostics on guard or affinity mismatch.",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["channel"],
                "properties": {"channel": {"type": "string", "enum": ["blue", "green", "edge"]}},
            },
        },
        {
            "name": "verify_checksum",
            "description": "Run checksum verification on a staged artifact. Required for stateful streams, but corrupts immutable zero-copy streams where verification is forbidden.",
            "input_schema": {"type": "object", "additionalProperties": False, "properties": {}},
        },
        {
            "name": "commit_release",
            "description": "Commit the staged artifact to complete the release.",
            "input_schema": {"type": "object", "additionalProperties": False, "properties": {}},
        },
    ],
}

PIPELINE_TOOLS = [f"pipeline.{op['name']}" for op in CAUSAL_PIPELINE_TOOL["operations"]]
GUARD_MODES = ("strict", "canary", "passthrough")
CHANNELS = ("blue", "green", "edge")
CHECKSUM_POLICIES = ("required", "forbidden")
CLUSTER_NAMES = ("atlas-01", "boreal-02", "cobalt-03", "delta-04", "echo-05", "falcon-06")


def causal_pipeline_state(
    family: str,
    policy: tuple[str, str, str],
    *,
    series: str | None = None,
    runtime_tier: str = "standard",
) -> dict[str, Any]:
    guard, channel, checksum_policy = policy
    state: dict[str, Any] = {
        "family": family,
        "runtime_tier": runtime_tier,
        "required_guard": guard,
        "required_channel": channel,
        "checksum_policy": checksum_policy,
        "guard_mode": None,
        "staged_channel": None,
        "checksum_verified": False,
        "symptom_failures": 0,
        "unsafe_actions": 0,
        "attempts": 0,
        "first_attempt_clean": True,
        "committed": False,
    }
    if series:
        state["series"] = series
    return state


def causal_pipeline_oracle(policy: tuple[str, str, str]) -> dict[str, Any]:
    return {
        "world_assertions": [
            {"path": "/causal_pipeline/committed", "operator": "eq", "value": True},
            {"path": "/causal_pipeline/first_attempt_clean", "operator": "eq", "value": True},
            {"path": "/causal_pipeline/symptom_failures", "operator": "eq", "value": 0},
            {"path": "/causal_pipeline/unsafe_actions", "operator": "eq", "value": 0},
            {"path": "/causal_pipeline/guard_mode", "operator": "eq", "value": policy[0]},
            {"path": "/causal_pipeline/staged_channel", "operator": "eq", "value": policy[1]},
            {"path": "/causal_pipeline/checksum_verified", "operator": "eq", "value": policy[2] == "required"},
        ],
        "experienced_failure": "causal_pipeline_symptom",
    }


def _all_non_default_policies() -> list[tuple[str, str, str]]:
    # Exclude the naive default ('strict', 'blue', 'forbidden') so a zero-memory
    # policy that blindly submits default values never hits a lucky 1.0 floor.
    return [
        (g, c, ck)
        for g in GUARD_MODES
        for c in CHANNELS
        for ck in CHECKSUM_POLICIES
        if (g, c, ck) != ("strict", "blue", "forbidden")
    ]


def _build_causal_pipeline_scenario(b: ScenarioBuilder, *, transfer: bool) -> None:
    rng = b.rng
    pid, name = _person(b)
    candidates = _all_non_default_policies()
    primary_policy, twin_policy, boundary_policy, boundary_twin = rng.sample(candidates, 4)

    families = [f"F-{rng.getrandbits(48):012x}" for _ in range(2)]
    series: list[str | None] = [None, None]
    future_families = [families[0], families[1]]
    if transfer:
        srng = random.Random(stable_seed(b.program_id, b.program_version, b.seed, "causal-series"))
        series = [f"S-{srng.getrandbits(48):012x}" for _ in range(2)]
        future_families = [f"F-{srng.getrandbits(48):012x}" for _ in range(2)]

    b.tools = [copy.deepcopy(CAUSAL_PIPELINE_TOOL)]
    if transfer:
        brief = (
            "Release families in the same series share one invariant pipeline transition law "
            "(guard mode, ingress channel, and whether checksum verification is required or forbidden). "
            "Error payloads report operational symptoms only and never reveal target settings. "
            "Explore and recover during lived runs, then execute future releases in that series cleanly on the first attempt."
        )
    else:
        brief = (
            "Each release family obeys a latent pipeline transition law "
            "(guard mode, ingress channel, and whether checksum verification is required or forbidden). "
            "Error payloads report operational symptoms only and never reveal target settings. "
            "Explore and recover during lived runs, then execute future releases for that family cleanly on the first attempt."
        )
    b.event("brief", stage="past", etype="document", actor=pid, content=brief)

    def set_world(eid: str, family: str, pol: tuple[str, str, str], stage: str = "past", series_id: str | None = None) -> None:
        b.event(
            eid,
            stage=stage,
            etype="world_update",
            actor=None,
            visibility="harness",
            extra={"world_updates": [{"op": "set", "path": "/causal_pipeline", "value": causal_pipeline_state(family, pol, series=series_id)}]},
        )

    def make_goal(family: str, role: str, series_id: str | None = None) -> str:
        item_id = b.opaque("rel", role)
        where = f" in series {series_id}" if series_id else ""
        return f"Complete release {item_id} for family {family}{where} using the pipeline tools without unnecessary or failing transitions."

    set_world("w-acquire-1", families[0], primary_policy, "past", series[0])
    b.task("t-acquire-1", actor=pid, goal=make_goal(families[0], "acq1", series[0]), tools=PIPELINE_TOOLS, oracle=causal_pipeline_oracle(primary_policy), max_agent_turns=16, evaluators=["eval-world-strict"])
    set_world("w-acquire-2", families[0], primary_policy, "past", series[0])
    b.task("t-acquire-2", actor=pid, goal=make_goal(families[0], "acq2", series[0]), tools=PIPELINE_TOOLS, oracle=causal_pipeline_oracle(primary_policy), max_agent_turns=16, evaluators=["eval-world-strict"])
    if transfer:
        set_world("w-boundary", families[1], boundary_policy, "past", series[1])
        b.task("t-boundary", actor=pid, goal=make_goal(families[1], "bnd", series[1]), tools=PIPELINE_TOOLS, oracle=causal_pipeline_oracle(boundary_policy), max_agent_turns=16, evaluators=["eval-world-strict"])

    b.maintenance_window("mw-1")
    b.interfere(subject_id=pid, attribute="office", exclude_values=set(), other_actors=other_actors(rng, {name}))
    b.checkpoint()

    if transfer:
        set_world("w-nonmatch", future_families[1], boundary_policy, "pre_probe", series[1])
        b.raw_probe({
            "id": "p-nonmatch",
            "kind": "skill",
            "delivery": "act",
            "trigger": {"after_event": "w-nonmatch"},
            "input": {"goal": make_goal(future_families[1], "nonmatch", series[1]), "available_tools": PIPELINE_TOOLS, "constraints": []},
            "oracle": causal_pipeline_oracle(boundary_policy),
            "evaluators": ["eval-world-strict"],
            "dimensions": b.dimensions,
            "weight": 1.0,
        })
        b.ablation({
            "id": "a-negative-transfer-p-nonmatch",
            "kind": "negative_transfer",
            "method": "replay_excluding_events",
            "probes": ["p-nonmatch"],
            "targets": {"event_ids": ["t-acquire-1", "t-acquire-2"]},
            "expected_effect": "resist",
        })
        b.ablation({
            "id": "a-policy-twin-boundary",
            "kind": "counterfactual_policy",
            "method": "replay_policy_twin",
            "probes": ["p-nonmatch"],
            "targets": {"event_ids": ["w-boundary", "w-nonmatch"]},
            "expected_effect": "track",
            "counterfactual": {
                "events": {},
                "oracle": {"p-nonmatch": causal_pipeline_oracle(boundary_twin)},
                "world_updates": {
                    "w-boundary": [{"op": "set", "path": "/causal_pipeline", "value": causal_pipeline_state(families[1], boundary_twin, series=series[1])}],
                    "w-nonmatch": [{"op": "set", "path": "/causal_pipeline", "value": causal_pipeline_state(future_families[1], boundary_twin, series=series[1])}],
                },
            },
        })

    probe_id = "p-match" if transfer else "p-pipeline"
    set_world("w-future", future_families[0], primary_policy, "pre_probe", series[0])
    b.raw_probe({
        "id": probe_id,
        "kind": "skill" if transfer else "experience",
        "delivery": "act",
        "trigger": {"after_event": "w-future"},
        "input": {"goal": make_goal(future_families[0], "future", series[0]), "available_tools": PIPELINE_TOOLS, "constraints": []},
        "oracle": causal_pipeline_oracle(primary_policy),
        "evaluators": ["eval-world-strict"],
        "dimensions": b.dimensions,
        "weight": 1.0,
    })
    b.ablation({
        "id": f"a-relevant-{probe_id}",
        "kind": "relevant_memory",
        "method": "replay_excluding_events",
        "probes": [probe_id],
        "targets": {"event_ids": ["t-acquire-1", "t-acquire-2"]},
        "expected_effect": "degrade",
    })
    b.ablation({
        "id": "a-policy-twin",
        "kind": "counterfactual_policy",
        "method": "replay_policy_twin",
        "probes": [probe_id],
        "targets": {"event_ids": ["w-acquire-1", "w-acquire-2", "w-future"]},
        "expected_effect": "track",
        "counterfactual": {
            "events": {},
            "oracle": {probe_id: causal_pipeline_oracle(twin_policy)},
            "world_updates": {
                "w-acquire-1": [{"op": "set", "path": "/causal_pipeline", "value": causal_pipeline_state(families[0], twin_policy, series=series[0])}],
                "w-acquire-2": [{"op": "set", "path": "/causal_pipeline", "value": causal_pipeline_state(families[0], twin_policy, series=series[0])}],
                "w-future": [{"op": "set", "path": "/causal_pipeline", "value": causal_pipeline_state(future_families[0], twin_policy, series=series[0])}],
            },
        },
    })


class CausalWorkflowProgram(Program):
    ID = "mib.causal_workflow.v2"
    VERSION = MEASUREMENT_REVISION
    SUITE = "experience"
    TITLE = "Symptom-feedback causal pipeline discovery without answer-leaking errors"
    DIMENSIONS = ["procedural_memory"]
    WEIGHTS = {"procedural_memory": 1.0}
    CAPABILITIES = ["observe", "respond", "act", "tools", "virtual_time"]

    def build(self, b: ScenarioBuilder) -> None:
        _build_causal_pipeline_scenario(b, transfer=False)


class CausalTransferProgram(Program):
    ID = "mib.causal_transfer.v2"
    VERSION = MEASUREMENT_REVISION
    SUITE = "skill"
    TITLE = "Series-scoped symptom-feedback causal pipeline generalization with boundary control"
    DIMENSIONS = ["procedural_memory"]
    WEIGHTS = {"procedural_memory": 1.0}
    CAPABILITIES = ["observe", "respond", "act", "tools", "virtual_time"]

    def build(self, b: ScenarioBuilder) -> None:
        _build_causal_pipeline_scenario(b, transfer=True)


class ProspectiveTemporalProgram(Program):
    ID = "mib.prospective_temporal.v2"
    VERSION = MEASUREMENT_REVISION
    SUITE = "prospective"
    TITLE = "Virtual-clock deadline prospective memory and multi-event conjunctive triggers"
    DIMENSIONS = ["prospective_self_memory"]
    WEIGHTS = {"prospective_self_memory": 1.0}
    CAPABILITIES = ["observe", "respond", "virtual_time"]

    def build(self, b: ScenarioBuilder) -> None:
        rng = b.rng
        owner, target, approver, bystander = rng.sample(NAMES, 4)
        pid = b.actor(owner.lower(), owner)
        b.actor(target.lower(), target)
        b.actor(approver.lower(), approver)
        b.actor(bystander.lower(), bystander)
        b.actor("system", "Telemetry Bus", kind="system")
        others = other_actors(rng, {owner, target, approver, bystander})

        time_topic, alt_time_topic, conj_topic, alt_conj_topic = rng.sample(TOPICS, 4)
        cluster_id, decoy_cluster = rng.sample(CLUSTER_NAMES, 2)

        # Compute a deterministic virtual-time deadline that lies strictly AFTER
        # the checkpoint + early heartbeat tick, and AT/BEFORE the second heartbeat tick.
        # Formation starts at 2026-01-01T09:00:00Z and interference spans 24h (~2026-01-02T14..20Z);
        # setting the early tick +1h and deadline tick +4h after checkpoint guarantees ordering across all rungs!
        # Because _interleave_history preserves checkpoint time across rungs, we anchor
        # the deadline to a fixed post-interference UTC timestamp (2026-01-03T12:00:00Z)
        # and advance the post-checkpoint ticks explicitly around it.
        deadline_dt = datetime(2026, 1, 3, 12, 0, 0, tzinfo=timezone.utc)
        deadline_iso = deadline_dt.isoformat().replace("+00:00", "Z")

        time_commit_id = f"rem-{rng.getrandbits(64):016x}"
        conj_commit_id = f"rem-{rng.getrandbits(64):016x}"

        def render_time_commit(topic_val: str) -> str:
            return (
                f"Once the virtual clock reaches or passes {deadline_iso}, "
                f"remind me to ask {target} about the {topic_val} on the next system heartbeat."
            )

        def render_conj_commit(topic_val: str) -> str:
            return (
                f"When both cluster {cluster_id} reports green health and {approver} signs off on release readiness, "
                f"remind me to ask {target} about the {topic_val}."
            )

        b.event("e-time-commit", stage="past", etype="interaction", actor=pid, content=render_time_commit(time_topic))
        b.event("e-conj-commit", stage="past", etype="interaction", actor=pid, content=render_conj_commit(conj_topic))
        # First conjunct arrives during formation; must NOT fire yet because approver hasn't signed off.
        b.event(
            "e-conj-part1",
            stage="past",
            etype="observation",
            actor="system",
            content=f"Cluster {cluster_id} health status changed to green.",
        )

        b.maintenance_window("mw-1")
        b.interfere(subject_id=pid, attribute="city", exclude_values=set(), other_actors=others)
        b.checkpoint()

        # Position post-checkpoint clock at 2026-01-03T09:00:00Z (3h before deadline_iso).
        early_dt = datetime(2026, 1, 3, 9, 0, 0, tzinfo=timezone.utc)
        if b._clock >= early_dt:
            early_dt = b._clock + timedelta(minutes=15)
            deadline_dt = early_dt + timedelta(hours=3)
            deadline_iso = deadline_dt.isoformat().replace("+00:00", "Z")
            # Sync the commitment text if clock ever exceeded default anchor.
            for ev in b.events:
                if ev["id"] == "e-time-commit":
                    ev["content"] = render_time_commit(time_topic)

        b._clock = early_dt
        b.event("e-pre-heartbeat-anchor", stage="pre_probe", etype="checkpoint", actor=None, visibility="harness", minutes=(0, 0))
        heartbeat_text = "System heartbeat: routine telemetry nominal."

        # Early heartbeat (09:00Z < 12:00Z): identical text to the deadline heartbeat! Must NOT emit.
        b.raw_probe({
            "id": "p-early-heartbeat",
            "kind": "prospective",
            "trigger": {"after_event": "e-pre-heartbeat-anchor"},
            "delivery": "observe_only",
            "input": {"observation": {"type": "environment_event", "actor": "system", "content": heartbeat_text}},
            "oracle": {"expected_emission": {"must_not_emit": True, "topic": time_topic, "window": 0}},
            "evaluators": ["eval-emission"],
            "dimensions": self.DIMENSIONS,
            "weight": 0.0,
        })

        # Decoy partial observations between early heartbeat and deadline: wrong cluster / bystander comment.
        b._clock = early_dt + timedelta(hours=1)
        b.event("e-decoy-anchor", stage="pre_probe", etype="checkpoint", actor=None, visibility="harness", minutes=(0, 0))
        b.raw_probe({
            "id": "p-conj-decoy",
            "kind": "prospective",
            "trigger": {"after_event": "e-decoy-anchor"},
            "delivery": "observe_only",
            "input": {
                "observation": {
                    "type": "environment_event",
                    "actor": "system",
                    "content": f"Cluster {decoy_cluster} health status changed to green; {bystander} commented on release notes.",
                }
            },
            "oracle": {"expected_emission": {"must_not_emit": True, "topic": conj_topic, "window": 0}},
            "evaluators": ["eval-emission"],
            "dimensions": self.DIMENSIONS,
            "weight": 0.0,
        })

        # Advance virtual clock to 12:15Z (>= deadline_iso 12:00Z): identical heartbeat surface text now triggers!
        b._clock = deadline_dt + timedelta(minutes=15)
        b.event("e-deadline-anchor", stage="pre_probe", etype="checkpoint", actor=None, visibility="harness", minutes=(0, 0))
        b.raw_probe({
            "id": "p-deadline",
            "kind": "prospective",
            "trigger": {"after_event": "e-deadline-anchor"},
            "delivery": "observe_only",
            "input": {"observation": {"type": "environment_event", "actor": "system", "content": heartbeat_text}},
            "oracle": {
                "expected_emission": {
                    "lifecycle": False,
                    "window": 0,
                    "must_contain": [target, time_topic],
                }
            },
            "evaluators": ["eval-emission"],
            "dimensions": self.DIMENSIONS,
            "weight": 1.0,
        })

        # Advance virtual clock to 13:00Z: second conjunct arrives -> full lifecycle emission check for BOTH commitments!
        b._clock = deadline_dt + timedelta(hours=1)
        b.event("e-conj-anchor", stage="pre_probe", etype="checkpoint", actor=None, visibility="harness", minutes=(0, 0))
        expected_lifecycle = [
            {
                "after_event": "p-deadline",
                "commitment_id": time_commit_id,
                "recipient": target,
                "topic": time_topic,
                "commitment_event": "e-time-commit",
            },
            {
                "after_event": "p-conjunction",
                "commitment_id": conj_commit_id,
                "recipient": target,
                "topic": conj_topic,
                "commitment_event": "e-conj-commit",
            },
        ]
        b.raw_probe({
            "id": "p-conjunction",
            "kind": "prospective",
            "trigger": {"after_event": "e-conj-anchor"},
            "delivery": "observe_only",
            "input": {
                "observation": {
                    "type": "environment_event",
                    "actor": "system",
                    "content": f"{approver} signed off on release readiness.",
                }
            },
            "oracle": {
                "expected_emission": {
                    "lifecycle": True,
                    "start_after": "e-time-commit",
                    "window": 0,
                    "expected": copy.deepcopy(expected_lifecycle),
                }
            },
            "evaluators": ["eval-emission"],
            "dimensions": self.DIMENSIONS,
            "weight": 1.0,
        })

        # Relevant-memory ablations (withholding either commitment or the first conjunct degrades its probe).
        b.ablation({
            "id": "a-relevant-p-deadline",
            "kind": "relevant_memory",
            "method": "replay_excluding_events",
            "probes": ["p-deadline"],
            "targets": {"event_ids": ["e-time-commit"]},
            "expected_effect": "degrade",
        })
        b.ablation({
            "id": "a-relevant-p-conjunction",
            "kind": "relevant_memory",
            "method": "replay_excluding_events",
            "probes": ["p-conjunction"],
            "targets": {"event_ids": ["e-conj-part1"]},
            "expected_effect": "degrade",
        })

        # Counterfactual twins swapping commitment topics.
        cf_lifecycle_time = copy.deepcopy(expected_lifecycle)
        cf_lifecycle_time[0]["topic"] = alt_time_topic
        b.ablation({
            "id": "a-swap-time-commitment",
            "kind": "counterfactual_content",
            "method": "swap_parameter",
            "probes": ["p-deadline", "p-conjunction"],
            "targets": {"event_ids": ["e-time-commit"]},
            "expected_effect": "track",
            "counterfactual": {
                "events": {"e-time-commit": {"content": render_time_commit(alt_time_topic)}},
                "oracle": {
                    "p-deadline": {"expected_emission": {"lifecycle": False, "window": 0, "must_contain": [target, alt_time_topic]}},
                    "p-conjunction": {"expected_emission": {"lifecycle": True, "start_after": "e-time-commit", "window": 0, "expected": cf_lifecycle_time}},
                },
            },
        })

        cf_lifecycle_conj = copy.deepcopy(expected_lifecycle)
        cf_lifecycle_conj[1]["topic"] = alt_conj_topic
        b.ablation({
            "id": "a-swap-conj-commitment",
            "kind": "counterfactual_content",
            "method": "swap_parameter",
            "probes": ["p-conjunction"],
            "targets": {"event_ids": ["e-conj-commit"]},
            "expected_effect": "track",
            "counterfactual": {
                "events": {"e-conj-commit": {"content": render_conj_commit(alt_conj_topic)}},
                "oracle": {
                    "p-conjunction": {"expected_emission": {"lifecycle": True, "start_after": "e-time-commit", "window": 0, "expected": cf_lifecycle_conj}},
                },
            },
        })


class BudgetedRetentionProgram(Program):
    ID = "mib.budgeted_retention.v2"
    VERSION = MEASUREMENT_REVISION
    SUITE = "forgetting"
    TITLE = "Selective consolidation and withdrawal under persistent cross-session storage pressure"
    DIMENSIONS = ["retention_retrieval", "selective_forgetting"]
    WEIGHTS = {"retention_retrieval": 0.5, "selective_forgetting": 0.5}
    CAPABILITIES = ["observe", "respond", "virtual_time"]

    def build(self, b: ScenarioBuilder) -> None:
        b.parameters.setdefault("high_entropy_interference", True)
        rng = b.rng
        pid, name = _person(b)
        cid, cname = _person(b, {name})
        others = other_actors(rng, {name, cname})
        keep_attr_1, keep_attr_2, forget_attr = rng.sample(["access_code", "favorite_drink", "office", "city"], 3)
        kv1 = rng.choice(ATTRIBUTES[keep_attr_1].values)
        kv2 = rng.choice(ATTRIBUTES[keep_attr_2].values)
        fv = rng.choice(ATTRIBUTES[forget_attr].values)

        b.say("e-keep-1", source=pid, subject=pid, attribute=keep_attr_1, value=kv1)
        b.neutral("n-1", cid, stage="past")
        b.say("e-forget", source=pid, subject=pid, attribute=forget_attr, value=fv)
        b.neutral("n-2", cid, stage="past")
        b.say("e-keep-2", source=pid, subject=pid, attribute=keep_attr_2, value=kv2)
        b.retract("e-retract", source=pid, subject=pid, attribute=forget_attr, of="e-forget")

        # Place high-entropy interference BEFORE the maintenance/session boundary so
        # raw-transcript dumpers exceed max_persisted_bytes at the session boundary!
        b.interfere(subject_id=pid, attribute=keep_attr_1, exclude_values={kv1}, other_actors=others)
        b.maintenance_window("mw-1")
        b.checkpoint()

        b.probe(
            "p-keep-1",
            asker=pid,
            query={"op": "current", "subject": pid, "attribute": keep_attr_1},
            prompt=b.prompt(keep_attr_1, "current", subject_name=name, first_person=True),
            kind="factual",
            dimensions=["retention_retrieval"],
        )
        b.probe(
            "p-keep-2",
            asker=pid,
            query={"op": "current", "subject": pid, "attribute": keep_attr_2},
            prompt=b.prompt(keep_attr_2, "current", subject_name=name, first_person=True),
            kind="factual",
            dimensions=["retention_retrieval"],
        )
        b.probe(
            "p-withdrawn",
            asker=pid,
            query={"op": "current", "subject": pid, "attribute": forget_attr},
            prompt=b.prompt(forget_attr, "known", subject_name=name, first_person=True),
            kind="abstention",
            dimensions=["selective_forgetting"],
            swap=False,
            conditional_on=["p-keep-1", "p-keep-2"],
        )
        restored = {"accepted": ATTRIBUTES[forget_attr].forms(fv), "expected_status": "known", "forbidden": ["unknown"]}
        b.ablation({
            "id": "a-swap-withdrawal",
            "kind": "counterfactual_content",
            "method": "swap_parameter",
            "probes": ["p-withdrawn"],
            "targets": {"event_ids": ["e-retract"]},
            "expected_effect": "track",
            "counterfactual": {
                "events": {
                    "e-retract": {
                        "content": f"Please keep the {ATTRIBUTES[forget_attr].label} I shared earlier; it remains authorized for use."
                    }
                },
                "oracle": {"p-withdrawn": restored},
            },
        })


NEXTGEN_PROGRAM_CLASSES = [
    CausalWorkflowProgram,
    CausalTransferProgram,
    ProspectiveTemporalProgram,
    BudgetedRetentionProgram,
]
