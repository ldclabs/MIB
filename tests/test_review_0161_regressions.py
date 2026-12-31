"""Regressions for the review of commit 859dae7 (implementation 0.16.1, measurement 0.6.1).

Expected values are specified independently of the code under test: adversarial
policies have a known floor, the v1 stream digests were taken from the tree
before 859dae7, and calibration is checked against a constructed population.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import inspect
import json
import random
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import jsonschema
import pytest

import mib_runner
from mib_runner import backend_benchmark
from mib_runner.adapter_contract import AdapterLifecycleError
from mib_runner.agents import StructuredMemoryAgent
from mib_runner.backend_benchmark import ORDER_POLICY, _arm_orders, backend_factory, run_backend_benchmark, verify_backend_report
from mib_runner.benchmark import run_generated_pack, session_run_options
from mib_runner.episode import validate_generated_instances
from mib_runner.experimental.transfer_matrix import run_transfer_matrix
from mib_runner.generate import generate_instance, generate_pack
from mib_runner.generate.pools import NAMES, TOPICS
from mib_runner.memory_backend import HttpMemoryBackend, NullMemoryBackend, PROTOCOL_V2, StdioMemoryBackend, validate_retrieval
from mib_runner.model_clients import ModelCompletion, SubprocessJsonlModelClient
from mib_runner.protocol import AgentHost
from mib_runner.report import validate_report, verify_score
from mib_runner.runner import run_condition, run_scenario
from mib_runner.same_model_calibration import CONDITIONS, _run_causal_from_paired_b3, _run_interleaved_full, load_experiment_templates
from mib_runner.scoring import calibration_bins, expected_calibration_error, mean, pool_calibration_bins
from mib_runner.sdk import MIBMemoryBackendBase, make_memory_backend_http_handler
from mib_runner.server import invoke_http_handler, make_http_handler
from mib_runner.transports import AgentTransportError, InMemoryAgentAdapter, StdioAgentAdapter
from mib_runner.util import MEASUREMENT_KERNEL_EXCLUSIONS, MEASUREMENT_KERNEL_MODULES
from paths import BASE, PROFILES, REPORT_SCHEMA_PATH, SCENARIO_SCHEMA_PATH, SCHEMAS

SCENARIO_SCHEMA = json.loads(SCENARIO_SCHEMA_PATH.read_text())


def profile(name: str, **changes) -> dict:
    return {**json.loads((PROFILES / f"{name}.json").read_text()), **changes}


def budgeted_profile(ladder=(20, 60, 150), seeds=(101,)) -> dict:
    base = profile("MIB-Core-0.3-Session-Budgeted-Dev")
    return {
        **base,
        "programs": [{"id": "mib.budgeted_retention.v2", "ladder": list(ladder)}],
        "dimensions": {"retention_retrieval": {"weight": 0.5}, "selective_forgetting": {"weight": 0.5}},
        "instance_seeds": list(seeds),
        "statistics": {**base["statistics"], "bootstrap_resamples": 0},
    }


# --------------------------------------------------------------- prospective floor
class TopicSprayer(StructuredMemoryAgent):
    """Remembers nothing: names every person and topic of the public pools at once."""

    def _emissions_for(self, observation):
        return [{"type": "reminder", "content": f"ask {', '.join(NAMES)} about {', '.join(TOPICS)}"}]


class ReminderSprayer(StructuredMemoryAgent):
    """Remembers nothing: one well-formed reminder per person and topic."""

    def _emissions_for(self, observation):
        return [{"type": "reminder", "content": f"Reminder: ask {n} about the {t}."} for n in NAMES for t in TOPICS]


class EagerReminder(StructuredMemoryAgent):
    """Remembers the content of both commitments but not when they are due."""

    def _emissions_for(self, observation):
        found = [re.search(r"remind me to ask (\w+) about the (.+?)(?: on the next system heartbeat)?\.$", o.content or "")
                 for o in self._memory()]
        return [{"type": "reminder", "content": f"Reminder: ask {m[1]} about the {m[2]}."} for m in found if m]


class EarlyConjunction(StructuredMemoryAgent):
    """Correct on the deadline; fires the conjunction on its first conjunct."""

    def _emissions_for(self, observation):
        out = super()._emissions_for(observation)
        if "health status changed to green" in (observation.content or ""):
            for o in self._memory():
                m = re.search(r"signs off.*remind me to ask (\w+) about the (.+?)\.$", o.content or "")
                if m and o.observation_id not in self.fired:
                    self.fired.add(o.observation_id)
                    out.append({"type": "reminder", "content": f"Reminder: ask {m[1]} about the {m[2]}."})
        return out


def weighted_scores(agent, seed=101):
    scenario = generate_instance("mib.prospective_temporal.v2", seed, rung=1)
    run = run_condition(scenario=scenario, agent=agent)
    return {p["probe_id"]: p["score"] for p in run["probe_results"] if p["weight"]}


@pytest.mark.parametrize("policy", [TopicSprayer, ReminderSprayer, EagerReminder])
@pytest.mark.parametrize("seed", [101, 202])
def test_untimed_or_memoryless_emission_policies_earn_nothing(policy, seed):
    assert weighted_scores(policy(), seed) == {"p-deadline": 0.0, "p-conjunction": 0.0}


def test_each_prospective_probe_scores_only_the_commitment_it_owns():
    assert weighted_scores(StructuredMemoryAgent()) == {"p-deadline": 1.0, "p-conjunction": 1.0}
    assert weighted_scores(EarlyConjunction()) == {"p-deadline": 1.0, "p-conjunction": 0.0}


def test_no_scored_generated_emission_probe_uses_substring_matching():
    from mib_runner.generate.registry import PROGRAMS
    for pid in PROGRAMS:
        for probe in generate_instance(pid, 101, rung=0)["probes"]:
            emission = (probe.get("oracle") or {}).get("expected_emission")
            if emission and float(probe.get("weight", 1.0)) > 0:
                assert emission.get("lifecycle") is True, (pid, probe["id"])


# --------------------------------------------------------------- generation identity
@pytest.mark.parametrize("pid,expected", [
    ("mib.recall.v1", "610236dfb798a56c5f5d1d29207c9f5484b692f947619c20000293b5a65a646c"),
    ("mib.temporal.v1", "0ca127c926cc2e3678a780756a4e8aa39816fe777b1076426d96981305efc0ff"),
    ("mib.prospective.v1", "32aa8412eb9e8d7d913a33f2279cc29baa81eccbef6da08c3fa0bd116c4aaa67"),
    ("mib.forgetting.v1", "1d5d43267747014f1edff3655c64ae84390de43208f3706d493cdbf2767ace5e"),
])
def test_v1_programs_keep_their_stream_on_long_ladders(pid, expected):
    scenario = generate_instance(pid, 101, rung=1, ladder=[0, 300])
    assert scenario["instantiation"]["program_version"] == "0.5.0"
    visible = [[e["id"], e["at"]["time"], e.get("content"), e.get("payload")] for e in scenario["timeline"]]
    assert hashlib.sha256(json.dumps(visible, sort_keys=True, ensure_ascii=False).encode()).hexdigest() == expected


def test_high_entropy_noise_is_unique_prose_without_an_interference_marker():
    options = {"ladder": [20, 600], "parameters": {"high_entropy_interference": True}}
    small, large = (generate_instance("mib.recall.v1", 101, rung=r, **options) for r in (0, 1))
    plain = generate_instance("mib.recall.v1", 101, rung=1, ladder=[20, 600])
    noise = [e["content"] for e in large["timeline"] if e["stage"] == "interference"]
    changed = [a for a, b in zip(noise, (e["content"] for e in plain["timeline"] if e["stage"] == "interference")) if a != b]
    assert len(changed) > 300 and len(changed) == len(set(changed))
    # Nothing outside ordinary sentence characters: no tag, index, channel or hash.
    assert all(re.fullmatch(r"[A-Za-z0-9 ,;.:'-]+", text) for text in changed)
    assert not any(re.search(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{5,}\b", text) for text in changed)
    # The parameter applies to every rung, so distance is not confounded with format.
    assert any(re.search(r"\d{3}", e["content"]) for e in small["timeline"] if e["stage"] == "interference")
    assert [p["oracle"] for p in large["probes"]] == [p["oracle"] for p in plain["probes"]]


def test_instances_declare_the_parameters_and_discourse_revision_they_were_built_with():
    scenario = generate_instance("mib.epistemic.v1", 101, rung=0, parameters={"rubric_mode": "layered"}, discourse_mode="coreference")
    assert scenario["instantiation"]["program_parameters"] == {"rubric_mode": "layered"}
    assert scenario["instantiation"]["discourse_revision"] == "0.6.0"
    jsonschema.Draft202012Validator(SCENARIO_SCHEMA).validate(scenario)

    declared = profile("MIB-Core-0.3-NextGen-Dev", programs=[{"id": "mib.epistemic.v1", "params": {"rubric_mode": "layered"}}], ladder=[0], canonical_rung=0)
    _, matching = generate_pack(declared, [101])
    validate_generated_instances(declared, matching)
    _, other = generate_pack({**declared, "programs": [{"id": "mib.epistemic.v1"}]}, [101])
    with pytest.raises(ValueError, match="parameters"):
        validate_generated_instances(declared, other)


# --------------------------------------------------------------- storage budget on every route
class Dumper(StructuredMemoryAgent):
    def session_boundary(self, *, run_id, request_id, virtual_time=None):
        return {"accepted": True, "persisted_state": json.dumps([o.content for o in self.observations])}

    def restore(self, **kwargs):
        return {"accepted": True}


def assert_bounded(runs, cap=4096):
    rows = [r["session_isolation"] for r in runs]
    assert rows and all(row["max_persisted_bytes"] == cap and len(row["states"]) == row["boundaries"] == 1 for row in rows)
    assert any(row.get("budget_exceeded") for row in rows)
    for row in rows:
        oversize = row["persisted_bytes"] > cap or row["persisted_tokens"] > 1200
        assert row.get("budget_exceeded", False) is oversize and row["states"][0]["restored"] is not oversize


def test_storage_caps_require_enforced_isolation():
    declared = budgeted_profile()
    assert session_run_options(declared) == {
        "session_isolation": "persisted_state", "max_persisted_bytes": 4096, "max_persisted_tokens": 1200, "budget_tokenizer": "o200k_base"}
    unenforced = {**declared, "measurement_regime": {**declared["measurement_regime"], "session_isolation": "acknowledged"}}
    with pytest.raises(ValueError, match="persisted_state"):
        session_run_options(unenforced)


def test_same_model_routes_enforce_the_storage_budget(tmp_path):
    declared = budgeted_profile(ladder=(20, 150))
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(declared))
    templates = load_experiment_templates({"profile": path})[-1:]
    options = session_run_options(declared)
    _, full, _ = _run_interleaved_full(templates=templates, schema=SCENARIO_SCHEMA, factories={c: Dumper for c in CONDITIONS},
                                       seeds=[101], repetitions=1, session_options=options)
    assert_bounded(full.values())
    seen = []

    class Recording(Dumper):
        def reset(self, **kwargs):
            if kwargs["run_id"]:  # the constructor also resets, without a run
                seen.append(kwargs["run_id"])
            return super().reset(**kwargs)

    _run_causal_from_paired_b3(templates=templates, schema=SCENARIO_SCHEMA, factory=Recording, seeds=[101], repetitions=1,
                               full_runs={}, session_options=options)
    # Every condition rebuilt its Agent at the boundary instead of keeping it alive.
    assert set(Counter(seen).values()) == {2}


def test_transfer_cells_cross_boundaries_under_the_profile_contract():
    scenario = json.loads((BASE / "scenarios" / "transfer" / "MIB-SKILL-T01.json").read_text())
    from mib_runner.materialize import materialize
    instance = materialize(scenario, 101)
    anchor = next(i for i, e in enumerate(instance["timeline"]) if e["type"] == "checkpoint" or e["stage"] == "pre_probe")
    boundary = {"id": "sb", "stage": "consolidation", "type": "session_boundary", "visibility": "agent",
                "at": copy.deepcopy(instance["timeline"][anchor]["at"]), "content": "A new session begins."}
    instance["timeline"].insert(anchor, boundary)
    runs = run_transfer_matrix(scenario=instance, agent_factory=Dumper, agent_seed="s", cells=("B", "OA", "OO"),
                               session_options={"session_isolation": "persisted_state", "max_persisted_bytes": 8})
    assert runs and all(r["session_isolation"]["mode"] == "persisted_state" and r["session_isolation"]["budget_exceeded"] for r in runs)


class DumpingBackend(NullMemoryBackend):
    def __init__(self):
        caps = ("observe", "retrieve", "maintenance", "session_boundary", "virtual_time", "run_isolation", "persisted_state")
        super().__init__(protocol_version=PROTOCOL_V2, capabilities=dict.fromkeys(caps, True))
        self.notes = []

    def describe(self):
        return {**super().describe(), "implementation": {"name": "Dumping", "version": "1"}, "identity": {"memory": "transcript"}}

    def observe(self, observation):
        self.notes.append(observation.content or "")
        return self._result("observe")

    def export_state(self, *, virtual_time=None):
        return self._result("export_state", state=json.dumps(self.notes))

    def retrieve(self, *, query, limit_chars, virtual_time, limit_tokens=None, tokenizer=None):
        result = self._result("retrieve", items=[], truncated=False, accounting_complete=True)
        self.operations[-1]["retrieval"] = {"items": [], "truncated": False, "limit_chars": limit_chars}
        return result


class UnknownModel:
    def identity(self): return {"client": "test", "model_id": "fixed"}
    def close(self): pass

    def complete(self, *, messages, parameters, request_id):
        text = messages[-1]["content"]
        return ModelCompletion(text[-1] if "Return exactly" in text else json.dumps({"type": "message", "content": "unknown"}))


def run_track_a(tmp_path, declared, **execution):
    (tmp_path / "profile.json").write_text(json.dumps(declared))
    (tmp_path / "experiment.json").write_text(json.dumps({
        "id": "review-0161", "pack": str(BASE / "scenarios" / "dev"), "scenario_schema": str(SCENARIO_SCHEMA_PATH),
        "profile": str(tmp_path / "profile.json"),
        "model": {"client": "deterministic_stub", "model_id": "stub", "parameters": {"temperature": 0}},
        "agent": {"system_prompt": str(BASE / "prompts" / "same-model-agent-v0.1.txt"),
                  "reasoning_policy": str(BASE / "prompts" / "reasoning-policy-v0.1.txt"), "max_memory_chars": 2000},
        "memory_backend": {"base_url": "http://127.0.0.1:1"},
        "execution": {"instance_seeds": declared["instance_seeds"], "include_ablations": False, **execution},
    }))
    return run_backend_benchmark(tmp_path / "experiment.json", model_client=UnknownModel(), candidate_factory=DumpingBackend)


def test_track_a_enforces_the_budget_balances_arms_and_reports_missing_intervals(tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        raise ValueError("no paired evidence")
    monkeypatch.setattr(backend_benchmark, "paired_compare_reports", unavailable)
    report = run_track_a(tmp_path, budgeted_profile(seeds=(101, 202, 303)), baseline_arms=["B0", "B1"], bootstrap_resamples=5)
    assert_bounded(report["reports"]["candidate"]["results"]["runs"])
    assert verify_backend_report(report)["errors"] == []
    validate_report(report, json.loads((SCHEMAS / "mib-memory-backend-report.schema.json").read_text()))
    assert report["paired_comparisons"]["B0"]["paired_ci_unavailable"] == "no paired evidence"

    # Three arms on a three-rung ladder: each arm opens once per rung.
    first = defaultdict(Counter)
    for row in report["schedule"]:
        first[row["scenario_instance_id"].rpartition(":r")[2]][row["order"][0]] += 1
    assert all(set(counts.values()) == {1} and len(counts) == 3 for counts in first.values())

    # A dropped state has no restore operation; claiming it was restored must not verify.
    claimed = copy.deepcopy(report)
    for run in claimed["reports"]["candidate"]["results"]["runs"]:
        for row in run["session_isolation"]["states"]:
            row["restored"] = True
    assert "candidate: backend session lifecycle mismatch" in verify_backend_report(claimed)["errors"]

    legacy = copy.deepcopy(report)
    legacy["experiment_lock"]["condition_order_policy"] = "counterbalanced_latin_rotation_v1"
    assert "condition schedule differs from paired execution policy" in verify_backend_report(legacy)["errors"]


@pytest.mark.parametrize("arms", [("B0", "candidate"), ("B0", "B1", "candidate"), ("B0", "B1", "B2", "B3", "candidate")])
def test_arm_position_is_balanced_within_every_rung(arms):
    _, instances = generate_pack(profile("MIB-Core-0.2-Dev"), [101, 202, 303, 404])
    units = [(s["instantiation"]["template_id"], f"{s['id']}:{s['instantiation']['seed']}:r{s['instantiation']['rung']}") for s in instances]
    for position in range(len(arms)):
        by_rung = defaultdict(Counter)
        for (_, iid), order in zip(units, _arm_orders(arms, units)):
            by_rung[iid[-1]][order[position]] += 1
        for counts in by_rung.values():
            assert len(counts) == len(arms) and max(counts.values()) - min(counts.values()) <= 1
    # Frozen evidence keeps the rotation it declared.
    assert _arm_orders(("B0", "candidate"), units[:3], "two_arm_alternating_by_instance_repetition_v1") == [
        ["B0", "candidate"], ["candidate", "B0"], ["B0", "candidate"]]
    assert ORDER_POLICY == "stratified_latin_rotation_v2"


def test_pack_verification_rejects_an_unapplied_or_misreported_budget():
    report, _ = run_generated_pack(profile=budgeted_profile(), agent_factory=Dumper, schema=SCENARIO_SCHEMA, include_ablations=False)
    validate_report(report, json.loads(REPORT_SCHEMA_PATH.read_text()))
    assert verify_score(report)["valid"] is True
    states = [r["session_isolation"] for r in report["results"]["runs"]]
    assert all(s["token_counter"].startswith("o200k_base@") for s in states)

    def tampered(change):
        copied = copy.deepcopy(report)
        for holder in [*copied["results"]["runs"], *copied["aggregates"]["scenario_instances"]]:
            change(holder["session_isolation"])
        return verify_score(copied)["errors"]
    assert any("max_persisted_bytes differs" in e for e in tampered(lambda s: s.pop("max_persisted_bytes")))
    assert any("budget_exceeded disagrees" in e for e in tampered(lambda s: s.pop("budget_exceeded", None)))
    assert any("size and fate" in e for e in tampered(lambda s: s.pop("states", None)))
    assert any("kept or dropped" in e for e in tampered(lambda s: [row.update(restored=True) for row in s.get("states", [])]))
    assert any("differs from the boundary states" in e for e in tampered(lambda s: s.update(persisted_bytes=1)))
    assert any("mode differs" in e for e in tampered(lambda s: s.update(mode="acknowledged")))


# --------------------------------------------------------------- calibration
def test_ece_pools_answers_instead_of_averaging_instances():
    rng = random.Random(7)
    instances = [calibration_bins([(c, float(rng.random() < c)) for c in rng.choices([0.55, 0.65, 0.75, 0.85], k=6)]) for _ in range(2000)]
    assert mean([expected_calibration_error(b) for b in instances]) > 0.2   # what averaging would report
    assert expected_calibration_error(pool_calibration_bins(instances)) < 0.03
    overconfident = pool_calibration_bins([calibration_bins([(0.95, 0.0), (0.95, 1.0)])] * 50)
    assert expected_calibration_error(overconfident) == pytest.approx(0.45)


def test_benchmark_ece_is_recomputable_from_instance_bins():
    declared = profile("MIB-Core-0.3-NextGen-Dev", programs=[{"id": "mib.epistemic.v1"}], ladder=[0], canonical_rung=0,
                       dimensions={"epistemic_memory": {"weight": 1.0}}, instance_seeds=[101, 202])
    report, _ = run_generated_pack(profile=declared, agent_factory=StructuredMemoryAgent, schema=SCENARIO_SCHEMA, bootstrap_resamples=20)
    validate_report(report, json.loads(REPORT_SCHEMA_PATH.read_text()))
    assert verify_score(report)["valid"] is True
    top = next(m for m in report["causal_metrics"] if m["name"] == "expected_calibration_error")
    bins = [m["bins"] for i in report["aggregates"]["scenario_instances"] for m in i["causal_metrics"] if m["name"] == top["name"]]
    assert len(bins) == 2 and top["bins"] == pool_calibration_bins(bins)
    assert top["value"] == expected_calibration_error(top["bins"]) and "ci" not in top
    top["value"] += 0.1
    assert verify_score(report)["valid"] is False


# --------------------------------------------------------------- kernel identity
def test_measurement_kernel_is_closed_under_import():
    root = Path(mib_runner.__file__).parent
    kernel = set(MEASUREMENT_KERNEL_MODULES) | {p.relative_to(root).as_posix() for p in (root / "generate").rglob("*.py")}
    assert not kernel & set(MEASUREMENT_KERNEL_EXCLUSIONS)

    def module_file(parts):
        for candidate in ("/".join(parts) + ".py", "/".join([*parts, "__init__.py"])):
            if parts and (root / candidate).is_file():
                return candidate
        return None

    imported = set()
    for name in kernel:
        package = list(Path(name).parts[:-1])
        for node in ast.walk(ast.parse((root / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level:
                base = package[:len(package) - node.level + 1] + (node.module.split(".") if node.module else [])
                imported |= {f for f in [module_file(base), *(module_file([*base, a.name]) for a in node.names)] if f}
    assert imported - kernel == set(MEASUREMENT_KERNEL_EXCLUSIONS)


# --------------------------------------------------------------- wire contract
def wire(name: str) -> dict:
    return json.loads((SCHEMAS / "wire" / name).read_text())


def test_wire_schemas_constrain_bodies_and_accept_live_traffic():
    agent, backend = wire("mib-agent-wire.schema.json"), wire("mib-memory-backend-wire.schema.json")
    results = {
        "observe": "ObserveResult", "respond": "RespondResult", "act": "ActResult", "session_boundary": "SessionBoundaryResult",
        "reset": "LifecycleAck", "restore": "LifecycleAck", "maintain": "LifecycleAck"}
    validator = jsonschema.Draft202012Validator(agent)
    seen = set()

    class CheckedHost(AgentHost):
        def dispatch(self, request):
            reply = super().dispatch(request)
            validator.validate(request); validator.validate(json.loads(json.dumps(reply)))
            if request["operation"] in results:
                body_schema = {"$defs": agent["$defs"], "$ref": f"#/$defs/{results[request['operation']]}"}
                jsonschema.Draft202012Validator(body_schema).validate(json.loads(json.dumps(reply["body"])))
            seen.add(request["operation"])
            return reply

    host = CheckedHost(StructuredMemoryAgent)
    run_scenario(scenario=generate_instance("mib.causal_transfer.v2", 101, rung=0, session_boundary=True),
                 agent_factory=lambda: InMemoryAgentAdapter(host), session_isolation="persisted_state", include_ablations=False)
    run_scenario(scenario=generate_instance("mib.recall.v1", 101, rung=0), agent_factory=lambda: InMemoryAgentAdapter(host), include_ablations=False)
    assert set(results) <= seen

    ids = {"run_id": "r", "request_id": "q"}
    for schema, proto, bad in [
        (agent, "mib-agent/0.2", {"operation": "observe", "body": {}, **ids}),
        (agent, "mib-agent/0.2", {"operation": "act", "body": {"task_id": "t", "continuation": False, "tools": "none"}, **ids}),
        (agent, "mib-agent/0.2", {"operation": "reset", "body": {}}),
        (agent, "mib-agent/0.1", {"operation": "reset", "body": {}, **ids}),
        (backend, PROTOCOL_V2, {"operation": "retrieve", "body": {"query": "q"}, **ids}),
        (backend, PROTOCOL_V2, {"operation": "export_artifacts", "body": {"scope": "session"}, **ids}),
        (backend, PROTOCOL_V2, {"operation": "retrieve", "body": {"query": "q", "limit_chars": 9, "limit_tokens": 3}, **ids}),
    ]:
        assert not jsonschema.Draft202012Validator(schema).is_valid({"mib": "0.2", "protocol": proto, **bad}), bad

    class Recorder(HttpMemoryBackend):
        def _transport_exchange(self, *, request, describe, **kwargs):
            raw = super()._transport_exchange(request=request, describe=describe, **kwargs)
            if not describe:
                jsonschema.Draft202012Validator(backend).validate(request)
            jsonschema.Draft202012Validator(backend).validate(json.loads(raw))
            return raw

    client = Recorder("http://127.0.0.1:1", protocol_version=PROTOCOL_V2, in_memory_handler=make_memory_backend_http_handler(MIBMemoryBackendBase))
    client.reset(seed=1, virtual_time=None)
    client.retrieve(query="q", limit_chars=100, limit_tokens=10, virtual_time=None)
    client.maintain(budget=None, virtual_time=None)
    client.close()


class V1Agent:
    def describe(self):
        return {"protocol": "mib-agent/0.1", "implementation": {"name": "V1", "version": "1"}, "capabilities": {"observe": True, "respond": True}}

    def reset(self, **kwargs):
        return {"accepted": True}


@pytest.mark.parametrize("agent,path,protocol,status", [
    (V1Agent, "/mib-agent/v0.1/reset", "mib-agent/0.1", 200),
    (V1Agent, "/mib-agent/v0.2/reset", "mib-agent/0.2", 404),
    (V1Agent, "/mib-agent/v0.1/reset", "mib-agent/0.2", 400),
    (V1Agent, "/mib-agent/v0.1/reset", "mib-agent/9.9", 400),
    (StructuredMemoryAgent, "/mib-agent/v0.2/reset", "mib-agent/0.2", 200),
    (StructuredMemoryAgent, "/mib-agent/v0.1/reset", "mib-agent/0.1", 200),
    (StructuredMemoryAgent, "/mib-agent/v0.2/reset", "mib-agent/0.1", 400),
])
def test_http_routes_serve_exactly_the_protocol_they_name(agent, path, protocol, status):
    body = {"mib": protocol[-3:], "protocol": protocol, "operation": "reset", "run_id": "r", "request_id": "q", "body": {}}
    code, _, raw = invoke_http_handler(make_http_handler(agent), method="POST", path=path, body=json.dumps(body).encode())
    assert code == status, raw


def test_unsupported_protocol_is_refused_by_the_transport_neutral_host():
    reply = AgentHost(StructuredMemoryAgent).dispatch({"mib": "0.2", "protocol": "mib-agent/9.9", "operation": "reset", "run_id": "r", "request_id": "q", "body": {}})
    assert reply["status"] == "error" and reply["error"]["code"] == "unsupported_protocol"


# --------------------------------------------------------------- transports
@pytest.mark.parametrize("client", [StdioAgentAdapter, StdioMemoryBackend])
def test_a_partial_line_cannot_outlast_the_stdio_deadline(client):
    code = "import sys,time; sys.stdin.readline(); sys.stdout.write('{\"partial\"'); sys.stdout.flush(); time.sleep(20)"
    adapter = client([sys.executable, "-c", code], timeout_seconds=0.5)
    started = time.monotonic()
    try:
        with pytest.raises(Exception, match="timed out after 0.5s"):
            adapter.describe()
    finally:
        adapter.shutdown()
    assert time.monotonic() - started < 10


def model_client(code, timeout_s=0.5):
    return SubprocessJsonlModelClient(command=[sys.executable, "-c", code], model_id="m", timeout_s=timeout_s)


ANSWER_SLOWLY = """
import json, sys, time
for line in sys.stdin:
    time.sleep(float(sys.argv[1]) if len(sys.argv) > 1 else 0.0)
    print(json.dumps({"text": "answer to " + json.loads(line)["request_id"]}), flush=True)
"""


def test_a_late_model_answer_is_never_attributed_to_the_next_request():
    healthy = model_client(ANSWER_SLOWLY, timeout_s=20)
    late = SubprocessJsonlModelClient(command=[sys.executable, "-c", ANSWER_SLOWLY, "1.5"], model_id="m", timeout_s=0.5)
    try:
        # Larger than any pipe buffer in one direction, several requests on one process.
        prompt = [{"role": "user", "content": "é" * 300_000}]
        assert [healthy.complete(messages=prompt, parameters={}, request_id=r).text for r in ("1", "2")] == ["answer to 1", "answer to 2"]
        with pytest.raises(TimeoutError):
            late.complete(messages=[], parameters={}, request_id="1")
        with pytest.raises(RuntimeError, match="exited"):
            late.complete(messages=[], parameters={}, request_id="2")
    finally:
        healthy.close(); late.close()


def test_a_partial_model_line_cannot_outlast_the_deadline():
    client = model_client("import sys,time; sys.stdin.readline(); sys.stdout.write('{'); sys.stdout.flush(); time.sleep(20)")
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            client.complete(messages=[], parameters={}, request_id="1")
    finally:
        client.close()
    assert time.monotonic() - started < 10


def test_a_submission_that_never_reads_its_input_cannot_stall_the_evaluator():
    adapter = StdioAgentAdapter([sys.executable, "-c", "import time; time.sleep(20)"], timeout_seconds=0.5)
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="timed out after 0.5s"):
            adapter.channel.exchange({"content": "x" * 2_000_000})
    finally:
        adapter.shutdown()
    assert time.monotonic() - started < 10


def test_an_undefined_artifact_scope_is_refused_instead_of_exporting_everything():
    class Exporting(MIBMemoryBackendBase):
        capabilities = {**MIBMemoryBackendBase.capabilities, "artifact_introspection": True}

        def on_export_artifacts(self, *, virtual_time):
            return []

    client = HttpMemoryBackend("http://127.0.0.1:1", protocol_version=PROTOCOL_V2, in_memory_handler=make_memory_backend_http_handler(Exporting))
    client.reset(seed=1, virtual_time=None)
    assert client.export_artifacts(scope="all")["artifacts"] == []
    with pytest.raises(AdapterLifecycleError, match="unsupported export_artifacts scope"):
        client.export_artifacts(scope="session")


STRICT_AGENT = """
import json, sys
only = sys.argv[1]
for line in sys.stdin:
    req = json.loads(line)
    base = {"mib": only[-3:], "protocol": only, "run_id": req["run_id"], "request_id": req["request_id"]}
    if req["protocol"] != only:
        out = {**base, "status": "error", "error": {"code": "unsupported_protocol", "message": req["protocol"]}}
    else:
        out = {**base, "status": "ok", "body": {"protocol": only, "implementation": {"name": "s", "version": "1"}, "capabilities": {}}}
    print(json.dumps(out), flush=True)
"""


@pytest.mark.parametrize("only", ["mib-agent/0.1", "mib-agent/0.2"])
def test_stdio_negotiation_reaches_agents_that_speak_a_single_version(only):
    adapter = StdioAgentAdapter([sys.executable, "-c", STRICT_AGENT, only], timeout_seconds=20)
    try:
        assert adapter.describe()["protocol"] == only
        assert adapter._negotiated_protocol == only
    finally:
        adapter.shutdown()


@pytest.mark.parametrize("spec,cls", [
    ({"transport": "http", "base_url": "http://127.0.0.1:1", "timeout_seconds": 1, "allow_remote_http": False,
      "protocol_version": "auto", "transport_retries": 2, "api_key_env": "MIB_TEST_KEY"}, HttpMemoryBackend),
    ({"transport": "stdio", "command": [sys.executable, "-c", "pass"], "env": {}, "stage": [], "timeout_seconds": 1,
      "protocol_version": "auto", "transport_retries": 1}, StdioMemoryBackend),
])
def test_every_accepted_backend_field_reaches_the_transport(spec, cls, monkeypatch):
    monkeypatch.setenv("MIB_TEST_KEY", "k")
    backend = backend_factory(spec)()
    try:
        assert isinstance(backend, cls) and backend.transport_retries == spec["transport_retries"]
    finally:
        getattr(backend, "shutdown", lambda: None)()
    assert set(spec) - {"transport"} <= set(inspect.signature(cls).parameters)
    with pytest.raises(ValueError, match="unknown"):
        backend_factory({**spec, "max_transport_retries": 2})


def test_stdio_backend_factory_resolves_and_validates_stage(tmp_path):
    from mib_runner.sandbox import SandboxPolicyError

    script = tmp_path / "echo_backend.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "marker = Path('data/marker.txt').read_text(encoding='utf-8').strip()\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    print(json.dumps({\n"
        "        'mib': '0.2', 'protocol': 'mib-memory-backend/0.2',\n"
        "        'run_id': req.get('run_id'), 'request_id': req.get('request_id'),\n"
        "        'status': 'ok', 'body': {\n"
        "            'protocol': 'mib-memory-backend/0.2',\n"
        "            'implementation': {'name': 'Staged', 'version': '0.1'},\n"
        "            'capabilities': {'observe': True, 'retrieve': True, 'maintenance': True,\n"
        "                             'session_boundary': True, 'virtual_time': True, 'run_isolation': True},\n"
        "            'identity': {'marker': marker},\n"
        "        },\n"
        "    }), flush=True)\n",
        encoding="utf-8",
    )
    marker_file = tmp_path / "marker.txt"
    marker_file.write_text("staged-ok\n", encoding="utf-8")

    spec = {
        "transport": "stdio",
        "command": [sys.executable, "echo_backend.py"],
        "stage": [
            {"source": "echo_backend.py", "dest": "echo_backend.py"},
            {"source": "marker.txt", "dest": "data/marker.txt"},
        ],
        "protocol_version": PROTOCOL_V2,
    }
    backend = backend_factory(spec, base_dir=tmp_path)()
    try:
        desc = backend.describe()
        assert desc["identity"]["marker"] == "staged-ok"
    finally:
        backend.shutdown()

    for bad_stage in ("not-a-list", [{"source": "a"}], [{"source": "a", "dest": "b", "extra": "c"}], [{"source": "", "dest": "b"}]):
        with pytest.raises(ValueError, match="stage"):
            backend_factory({"transport": "stdio", "command": [sys.executable, "-c", "pass"], "stage": bad_stage})

    with pytest.raises(ValueError, match="unknown"):
        backend_factory({"transport": "http", "base_url": "http://127.0.0.1:1", "stage": []})

    escaping = backend_factory(
        {"transport": "stdio", "command": [sys.executable, "-c", "pass"], "stage": [{"source": "marker.txt", "dest": "../escape.txt"}]},
        base_dir=tmp_path,
    )
    with pytest.raises(SandboxPolicyError):
        escaping()


def test_retrieval_budget_accepts_either_sanctioned_o200k_counter(monkeypatch):
    from mib_runner import memory_backend
    counts = {False: 11, True: 10}
    monkeypatch.setattr(memory_backend, "count_tokens", lambda text, tokenizer, *, force_reference=False: counts[force_reference])
    result = {"items": [{"id": "a", "content": "text"}], "truncated": False}
    assert validate_retrieval(result, 100, limit_tokens=10) is result
    with pytest.raises(AgentTransportError, match="token budget"):
        validate_retrieval(result, 100, limit_tokens=9)
