"""Comprehensive regression suite for MIB v0.16.0 / measurement 0.6.0 refactoring:
- Wire JSON Schemas (mib-agent/0.2 & mib-memory-backend/0.2)
- Agent v0.2 auto-negotiation, persisted_state preflight, stateless act continuation
- StdioMemoryBackend, MemoryBackendHost idempotency/token clipping, AO artifact introspection
- Single-decision 1.0x cumulative unique multi-hop memory budget cap
- measurement_kernel_digest decoupling & historical report verification compatibility
- Multi-Arm Track A backend_benchmark (0.3.0: B0..B3 + candidate + AO transfer diagnostics)
- Cross-interference long-range coreference & high-entropy anti-deduplication interference
- Symptom-feedback causal pipeline (mib.causal_pipeline.v2), virtual-clock/conjunctive prospective
  memory (mib.prospective_temporal.v2), and persistent storage budgets (max_persisted_bytes/tokens)
- Layered epistemic rubric, decoupled value/status/Brier/10-bin ECE, and log_retention_auc
"""
from __future__ import annotations

import copy
import json
import sys
from dataclasses import asdict
from pathlib import Path

import jsonschema
import pytest

from mib_runner import AGENT_PROTOCOL_V1, AGENT_PROTOCOL_V2, MEASUREMENT_REVISION, PACK_REPORT_VERSION, __version__
from mib_runner.agents import (
    GrammarOnlyAgent,
    NoMemoryAgent,
    OvergeneralizingAgent,
    RecoverOnlyAgent,
    StructuredMemoryAgent,
)
from mib_runner.backend_benchmark import REPORT_VERSION as BACKEND_REPORT_VERSION
from mib_runner.backend_benchmark import run_backend_benchmark, verify_backend_report
from mib_runner.benchmark import run_generated_pack
from mib_runner.experimental.memory_adapter import supports_memory_adapter
from mib_runner.generate import generate_instance
from mib_runner.memory_backend import PROTOCOL_V2, StdioMemoryBackend
from mib_runner.model_clients import ModelCompletion
from mib_runner.report import validate_report, verify_score
from mib_runner.runner import run_condition, run_scenario
from mib_runner.same_model_agent import InvocationRecorder, SameModelAgent
from mib_runner.sdk import MIBAgentBase, mib_agent, structured_answer
from mib_runner.server import invoke_http_handler, make_http_handler
from mib_runner.transports import HttpAgentAdapter, InMemoryAgentAdapter
from mib_runner.types import ActStep, AgentOutput, Observation
from mib_runner.util import measurement_kernel_digest
from mib_runner.validation import validate_scenario
from paths import BASE, EXAMPLES, PROFILES, REPORT_SCHEMA_PATH, SCENARIO_SCHEMA_PATH, SCHEMAS


def test_version_constants_and_wire_schemas_validate_envelopes():
    assert __version__ == "0.16.1"
    assert MEASUREMENT_REVISION == "0.6.1"
    assert PACK_REPORT_VERSION == "0.7.1"
    assert BACKEND_REPORT_VERSION == "0.3.1"

    agent_wire = json.loads((SCHEMAS / "wire" / "mib-agent-wire.schema.json").read_text())
    backend_wire = json.loads((SCHEMAS / "wire" / "mib-memory-backend-wire.schema.json").read_text())
    jsonschema.Draft202012Validator.check_schema(agent_wire)
    jsonschema.Draft202012Validator.check_schema(backend_wire)

    agent_validator = jsonschema.Draft202012Validator(agent_wire)
    backend_validator = jsonschema.Draft202012Validator(backend_wire)

    agent_validator.validate({
        "mib": "0.2",
        "protocol": "mib-agent/0.2",
        "run_id": "run_1",
        "request_id": "req_1",
        "operation": "export_state",
        "virtual_time": "2026-01-01T09:00:00Z",
        "body": {},
    })
    agent_validator.validate({
        "mib": "0.2",
        "protocol": "mib-agent/0.2",
        "run_id": "run_1",
        "request_id": "req_1",
        "status": "ok",
        "body": {"accepted": True, "state": '{"k":"v"}'},
    })
    backend_validator.validate({
        "mib": "0.2",
        "protocol": "mib-memory-backend/0.2",
        "run_id": "brun_1",
        "request_id": "breq_1",
        "operation": "export_artifacts",
        "virtual_time": None,
        "body": {"scope": "all"},
    })
    backend_validator.validate({
        "mib": "0.2",
        "protocol": "mib-memory-backend/0.2",
        "run_id": "brun_1",
        "request_id": "breq_1",
        "status": "ok",
        "body": {
            "artifacts": [{"artifact_id": "a1", "artifact_type": "skill", "content": "Inspect target first."}],
            "cost_scope": "cumulative_run",
            "costs": {"receipts": [], "unreported_stages": [], "accounting_complete": False},
        },
    })
    with pytest.raises(jsonschema.ValidationError):
        agent_validator.validate({"mib": "0.2", "protocol": "mib-agent/9.9", "status": "ok", "body": {}})


def test_agent_v02_negotiation_persisted_state_preflight_and_stateless_act_continuation():
    seen_continuations: list[dict] = []

    @mib_agent(
        name="V2PersistedAgent",
        version="0.2.0",
        capabilities={"persisted_state": True},
    )
    class V2PersistedAgent(MIBAgentBase):
        def reset(self, *, run_id, seed, virtual_time):
            super().reset(run_id=run_id, seed=seed, virtual_time=virtual_time)
            self.facts: list[str] = []
            self.step = 0
            return {"accepted": True}

        def observe(self, *, run_id, request_id, observation):
            if observation.content:
                self.facts.append(observation.content)
            return {"accepted": True, "emissions": []}

        def export_state(self, *, run_id, request_id, virtual_time=None):
            return {"accepted": True, "state": json.dumps({"facts": self.facts})}

        def restore(self, *, run_id, request_id, state, virtual_time=None):
            self.facts = list(json.loads(state).get("facts") or [])
            return {"accepted": True}

        def respond(self, *, run_id, request_id, interaction_id, input_data, virtual_time):
            for f in reversed(self.facts):
                if "ORCHID" in f:
                    return structured_answer("ORCHID-77", status="known", confidence=0.95)
            return structured_answer(None, status="unknown", confidence=0.8)

        def act(self, *, run_id, request_id, task_id, goal, constraints, tools, continuation, virtual_time):
            if continuation:
                seen_continuations.append({"goal": goal, "tools": [t["name"] for t in tools]})
                return ActStep(type="final", content="done")
            return ActStep(type="tool_call", tool_call_id="c1", tool=tools[0]["name"], arguments={})

    v2_handler = make_http_handler(V2PersistedAgent)
    st, _, raw = invoke_http_handler(v2_handler, method="GET", path="/mib-agent/v0.2/describe")
    assert st == 200 and json.loads(raw)["body"]["protocol"] == AGENT_PROTOCOL_V2

    # A v0.1-only agent MUST return 404 on /mib-agent/v0.2/describe so auto-negotiation falls back.
    class V1OnlyAgent:
        def describe(self):
            return {
                "protocol": AGENT_PROTOCOL_V1,
                "implementation": {"name": "LegacyV1", "version": "0.1.0"},
                "capabilities": {"observe": True, "respond": True},
            }

        def reset(self, **kwargs):
            return {"accepted": True}

    v1_handler = make_http_handler(V1OnlyAgent)
    st_v2, _, _ = invoke_http_handler(v1_handler, method="GET", path="/mib-agent/v0.2/describe")
    st_v1, _, raw_v1 = invoke_http_handler(v1_handler, method="GET", path="/mib-agent/v0.1/describe")
    assert st_v2 == 404
    assert st_v1 == 200 and json.loads(raw_v1)["body"]["protocol"] == AGENT_PROTOCOL_V1

    # Persisted-state preflight rejects v0.2 agent when capabilities.persisted_state is False.
    @mib_agent(name="StatelessV2", capabilities={"persisted_state": False})
    class StatelessV2(MIBAgentBase):
        pass

    session_inst = generate_instance("mib.recall.v1", 101, rung=0, session_boundary=True)
    failed_run = run_condition(
        scenario=session_inst,
        agent=InMemoryAgentAdapter(StatelessV2),
        agent_factory=lambda: InMemoryAgentAdapter(StatelessV2),
        session_isolation="persisted_state",
    )
    assert failed_run["status"] == "invalid"
    assert "persisted_state" in failed_run["adapter_contract"]["required_capabilities"]

    # V2PersistedAgent exports/restores across session boundary and receives full continuation context on act.
    act_inst = generate_instance("mib.prospective.v1", 101, rung=0)
    # Enable emissions capability so prospective scenario runs cleanly.
    V2PersistedAgent.mib_capabilities = {**V2PersistedAgent.mib_capabilities, "spontaneous_emissions": True}
    run_condition(
        scenario=act_inst,
        agent=InMemoryAgentAdapter(V2PersistedAgent),
        agent_factory=lambda: InMemoryAgentAdapter(V2PersistedAgent),
    )
    assert seen_continuations and seen_continuations[0]["goal"] and seen_continuations[0]["tools"]


def test_stdio_memory_backend_idempotency_clipping_and_ao_introspection(tmp_path):
    server_script = tmp_path / "stdio_mem_server.py"
    server_script.write_text(
        """
import json
from mib_runner.sdk import MIBMemoryBackendBase, serve_memory_backend_stdio

class FixtureStdioBackend(MIBMemoryBackendBase):
    backend_name = "FixtureStdioBackend"
    capabilities = {
        **MIBMemoryBackendBase.capabilities,
        "expand": True,
        "persisted_state": True,
        "token_budget": True,
        "artifact_introspection": True,
    }
    def on_reset(self, *, seed, virtual_time):
        self.items = []
        self.artifacts = []
    def on_observe(self, observation, *, virtual_time):
        txt = observation.get("content") or ""
        if txt:
            self.items.append(txt)
            self.artifacts.append({
                "artifact_id": f"art_{len(self.artifacts)}",
                "artifact_type": "skill",
                "content": txt,
                "metadata": {"source_event_ids": [observation.get("observation_id", "")]},
            })
        return None
    def on_retrieve(self, *, query, limit_chars, limit_tokens, tokenizer, virtual_time):
        # Deliberately return unclipped items so MemoryBackendHost enforces budget clipping!
        return [{"id": f"id_{i}", "content": x} for i, x in enumerate(self.items)], False
    def on_expand(self, *, item_ids, limit_chars, limit_tokens, tokenizer, virtual_time):
        return [{"id": "exp_0", "content": "Expanded detail."}], False
    def on_export_state(self, *, virtual_time):
        return json.dumps({"items": self.items, "artifacts": self.artifacts})
    def on_restore(self, *, state, virtual_time):
        data = json.loads(state)
        self.items = list(data.get("items") or [])
        self.artifacts = list(data.get("artifacts") or [])
    def on_export_artifacts(self, *, virtual_time=None):
        return list(self.artifacts)
    def on_inject_artifacts(self, *, artifacts, virtual_time=None):
        self.artifacts.extend(artifacts)
        return [a["artifact_id"] for a in artifacts]

if __name__ == "__main__":
    raise SystemExit(serve_memory_backend_stdio(FixtureStdioBackend))
""",
        encoding="utf-8",
    )

    backend = StdioMemoryBackend(
        [sys.executable, "stdio_mem_server.py"],
        stage=[
            {"source": str(server_script), "dest": "stdio_mem_server.py"},
            {"source": str(BASE / "src"), "dest": "src"},
        ],
        env={"PYTHONPATH": "src"},
        protocol_version="auto",
    )
    try:
        desc = backend.describe()
        assert desc["protocol"] == PROTOCOL_V2
        assert desc["capabilities"]["artifact_introspection"] is True

        backend.reset(seed=42, virtual_time="2026-01-01T09:00:00Z")
        backend.observe(Observation("o1", "user_message", content="First note " + ("alpha " * 15)))
        backend.observe(Observation("o2", "user_message", content="Second note " + ("beta " * 15)))

        # Host automatically clips to token & char budgets without raising oversize errors!
        ret = backend.retrieve(query="note", limit_chars=120, limit_tokens=20, tokenizer="o200k_base", virtual_time=None)
        assert len(ret["items"]) == 1 and ret["truncated"] is True

        arts = backend.export_artifacts(scope="all")
        assert len(arts["artifacts"]) == 2
        inj = backend.inject_artifacts(artifacts=[{"artifact_id": "inj_1", "artifact_type": "skill", "content": "Rule X"}])
        assert inj["artifact_ids"] == ["inj_1"]
        assert len(backend.export_artifacts()["artifacts"]) == 3

        # SameModelAgent exposes export_artifacts ONLY when backend declares artifact_introspection!
        class StubM:
            def identity(self): return {"client": "test", "model_id": "s"}
            def complete(self, **kwargs): return ModelCompletion('{"type":"message","content":"ok"}')
            def close(self): pass

        sm_with_ao = SameModelAgent(
            condition="MIB_BACKEND_CANDIDATE",
            model_client=StubM(),
            system_prompt="s",
            reasoning_policy="r",
            model_parameters={},
            recorder=InvocationRecorder(),
            memory_backend=backend,
        )
        sm_b3 = SameModelAgent(
            condition="B3",
            model_client=StubM(),
            system_prompt="s",
            reasoning_policy="r",
            model_parameters={},
            recorder=InvocationRecorder(),
        )
        assert supports_memory_adapter(sm_with_ao) is True
        assert supports_memory_adapter(sm_b3) is False
    finally:
        backend.close()


def test_single_decision_cumulative_multihop_budget_closes_multiplier_loophole():
    from mib_runner.memory_backend import NullMemoryBackend
    from mib_runner.tokenizer import count_tokens

    class GreedyBackend(NullMemoryBackend):
        def __init__(self):
            super().__init__(
                protocol_version=PROTOCOL_V2,
                capabilities={
                    "observe": True, "retrieve": True, "maintenance": True,
                    "session_boundary": True, "virtual_time": True, "run_isolation": True,
                    "expand": True, "token_budget": True,
                },
            )
            self.hop_calls = 0

        def retrieve(self, *, query, limit_chars, limit_tokens=None, tokenizer="o200k_base", virtual_time=None):
            self.hop_calls += 1
            payload = f"hop{self.hop_calls}-" + ("memorydata " * 40)
            clipped = payload[: max(1, limit_chars - 30)]
            while limit_tokens is not None and count_tokens(clipped, tokenizer) > limit_tokens and len(clipped) > 1:
                clipped = clipped[:-5]
            return self._result("retrieve", items=[{"id": f"n{self.hop_calls}", "content": clipped}], truncated=True)

        def expand(self, *, item_ids, limit_chars, limit_tokens=None, tokenizer="o200k_base", virtual_time=None):
            self.hop_calls += 1
            payload = f"exp{self.hop_calls}-" + ("graphfact " * 40)
            clipped = payload[: max(1, limit_chars - 30)]
            while limit_tokens is not None and count_tokens(clipped, tokenizer) > limit_tokens and len(clipped) > 1:
                clipped = clipped[:-5]
            return self._result("expand", items=[{"id": f"e{self.hop_calls}", "content": clipped}], truncated=True)

    class GreedyHopModel:
        def __init__(self):
            self.prompts: list[str] = []

        def identity(self): return {"client": "test", "model_id": "greedy"}

        def complete(self, *, messages, parameters, request_id):
            user_prompt = messages[-1]["content"]
            self.prompts.append(user_prompt)
            if '"memory_expand"' in user_prompt and len(self.prompts) == 1:
                return ModelCompletion(json.dumps({"type": "memory_expand", "item_ids": ["n1"]}))
            if '"memory_recall"' in user_prompt and len(self.prompts) == 2:
                return ModelCompletion(json.dumps({"type": "memory_recall", "query": "more"}))
            return ModelCompletion(json.dumps({"type": "message", "content": "done"}))

        def close(self): pass

    rec = InvocationRecorder()
    model = GreedyHopModel()
    agent = SameModelAgent(
        condition="MIB_BACKEND_CANDIDATE",
        model_client=model,
        system_prompt="s",
        reasoning_policy="r",
        model_parameters={"temperature": 0},
        recorder=rec,
        memory_backend=GreedyBackend(),
        memory_config={"max_memory_chars": 260, "max_memory_tokens": 75, "memory_tools_max_hops": 2},
    )
    agent.reset(run_id="r", seed=1, virtual_time=None)
    out = agent.respond(run_id="r", request_id="q", interaction_id="i", input_data={"content": "Question?"}, virtual_time=None)
    assert out.content == "done"

    # Across ALL hops of this single decision, the union of exposed memory lines never exceeds 1.0x budget!
    unique_lines: list[str] = []
    for p in model.prompts:
        block = p.split("LONG_TERM_MEMORY_CONTEXT:\n")[1].split("\n\nCURRENT_TASK_TRANSIENT_STATE:")[0]
        if block and block != "<empty>":
            for line in block.splitlines():
                raw = line.split("] ", 1)[1] if "] " in line else line
                if raw not in unique_lines:
                    unique_lines.append(raw)
    rendered_union = "\n".join(f"[{i}] {c}" for i, c in enumerate(unique_lines, 1))
    assert len(rendered_union) <= 260
    assert count_tokens(rendered_union, "o200k_base") <= 75
    assert all(row["decision_cumulative_chars"] <= 260 for row in rec.memory_selection)
    assert all(row["decision_cumulative_tokens"] <= 75 for row in rec.memory_selection)
    agent.close()


def test_measurement_kernel_digest_decoupling_and_historical_report_verification():
    # Historical reports on disk must remain 100% verifiable!
    hist_pack = json.loads((EXAMPLES / "runs" / "MIB-Core-0.1-Dev-M3.report.json").read_text())
    assert hist_pack["report_version"] == "0.1.0"
    assert verify_score(hist_pack)["valid"] is True

    hist_hidden = json.loads((EXAMPLES / "service" / "MIB-M4-Hidden-Demo.public.report.json").read_text())
    assert verify_score(hist_hidden)["valid"] is True

    hist_sm_1 = json.loads((EXAMPLES / "same-model" / "same-model-stub.report.json").read_text())
    hist_sm_2 = json.loads((EXAMPLES / "same-model" / "same-model-generated.stub.report.json").read_text())
    assert verify_score(hist_sm_1)["valid"] is True
    assert verify_score(hist_sm_2)["valid"] is True

    # New 0.7.0 pack report binds measurement_kernel_digest while tolerating peripheral runner_source_digest edits.
    prof = json.loads((PROFILES / "MIB-Core-0.2-Dev.json").read_text())
    prof = {
        **prof,
        "programs": [{"id": "mib.recall.v1"}],
        "dimensions": {"retention_retrieval": {"weight": 1.0}},
        "instance_seeds": [101],
        "ladder": [0, 20],
        "canonical_rung": 1,
    }
    report, _ = run_generated_pack(
        profile=prof,
        schema=json.loads(SCENARIO_SCHEMA_PATH.read_text()),
        agent_factory=StructuredMemoryAgent,
    )
    assert report["report_version"] == PACK_REPORT_VERSION
    assert report["evaluation_policy"]["measurement_kernel_digest"] == measurement_kernel_digest()
    validate_report(report, json.loads(REPORT_SCHEMA_PATH.read_text()))
    assert verify_score(report)["valid"] is True

    # A 0.6.0-shaped report (without 0.7.0 epistemic calibration metrics, log_retention_auc, or kernel digest)
    # ALSO verifies cleanly under legacy 0.6.0 rules!
    legacy_060 = copy.deepcopy(report)
    legacy_060["report_version"] = "0.6.0"
    legacy_060["evaluation_policy"].pop("measurement_kernel_digest", None)
    new_epistemic = {"value_accuracy", "epistemic_status_accuracy", "epistemic_calibration_brier", "expected_calibration_error"}
    for inst in legacy_060["aggregates"]["scenario_instances"]:
        inst["causal_metrics"] = [m for m in inst["causal_metrics"] if m["name"] not in new_epistemic]
    legacy_060["causal_metrics"] = [m for m in legacy_060["causal_metrics"] if m["name"] not in new_epistemic]
    for ret_row in legacy_060.get("retention", []):
        ret_row.pop("log_retention_auc", None)
        ret_row.pop("relative_retention_ratio", None)
    validate_report(legacy_060, json.loads(REPORT_SCHEMA_PATH.read_text()))
    assert verify_score(legacy_060)["valid"] is True

    # Simulated peripheral CLI/SDK edit changes runner_source_digest without changing measurement_kernel_digest: still valid!
    peripheral_edited = copy.deepcopy(report)
    peripheral_edited["evaluation_policy"]["runner_source_digest"] = "sha256:" + ("a" * 64)
    assert verify_score(peripheral_edited)["valid"] is True

    # Tampering with measurement_kernel_digest or deleting runner_source_digest MUST fail verification!
    kernel_tampered = copy.deepcopy(report)
    kernel_tampered["evaluation_policy"]["measurement_kernel_digest"] = "sha256:" + ("b" * 64)
    assert verify_score(kernel_tampered)["valid"] is False

    missing_rsd = copy.deepcopy(report)
    del missing_rsd["evaluation_policy"]["runner_source_digest"]
    assert verify_score(missing_rsd)["valid"] is False


def test_multi_arm_backend_benchmark_v030_stdio_and_ao_transfer(tmp_path):
    server_script = tmp_path / "backend_stdio.py"
    server_script.write_text(
        """
import json
from mib_runner.sdk import MIBMemoryBackendBase, serve_memory_backend_stdio

class SimpleGraphBackend(MIBMemoryBackendBase):
    backend_name = "SimpleGraphBackend"
    capabilities = {
        **MIBMemoryBackendBase.capabilities,
        "token_budget": True,
        "persisted_state": True,
        "artifact_introspection": True,
    }
    def on_reset(self, *, seed, virtual_time):
        self.notes = []
    def on_observe(self, observation, *, virtual_time):
        c = observation.get("content") or json.dumps(observation.get("payload") or "")
        if c:
            self.notes.append((observation.get("observation_id", ""), c))
        return None
    def on_retrieve(self, *, query, limit_chars, limit_tokens, tokenizer, virtual_time):
        return [{"id": f"n_{i}", "content": txt} for i, (_, txt) in enumerate(reversed(self.notes))], False
    def on_export_state(self, *, virtual_time):
        return json.dumps(self.notes)
    def on_restore(self, *, state, virtual_time):
        self.notes = [tuple(x) for x in json.loads(state)]
    def on_export_artifacts(self, *, virtual_time=None):
        return [
            {"artifact_id": f"a_{i}", "artifact_type": "skill", "content": txt, "metadata": {"source_event_ids": [oid]}}
            for i, (oid, txt) in enumerate(self.notes)
        ]

if __name__ == "__main__":
    raise SystemExit(serve_memory_backend_stdio(SimpleGraphBackend))
""",
        encoding="utf-8",
    )

    transfer_pack = BASE / "scenarios" / "transfer"
    transfer_tpl = json.loads((transfer_pack / "MIB-SKILL-T01.json").read_text())
    pack_dir = tmp_path / "pack"
    (pack_dir / "templates").mkdir(parents=True)
    (pack_dir / "templates" / f"{transfer_tpl['id']}.json").write_text(json.dumps(transfer_tpl))

    prof = {
        "id": "multi-arm-transfer-fixture",
        "version": "0.1.0",
        "track": "memory_system",
        "scale": "MIB-S",
        "scenario_pack": {"id": "tr-fixture", "version": "0.1.0"},
        "required_templates": [transfer_tpl["id"]],
        "dimensions": {d: {"weight": 1.0 / len(transfer_tpl["dimensions"])} for d in transfer_tpl["dimensions"]},
    }
    prof_path = tmp_path / "profile.json"
    prof_path.write_text(json.dumps(prof))
    exp_path = tmp_path / "exp.json"
    exp_path.write_text(json.dumps({
        "id": "multi-arm-v030",
        "pack": str(pack_dir),
        "scenario_schema": str(SCENARIO_SCHEMA_PATH),
        "profile": str(prof_path),
        "model": {"client": "deterministic_stub", "model_id": "stub", "parameters": {"temperature": 0}, "seed_policy": "paired_per_call"},
        "agent": {
            "system_prompt": str(BASE / "prompts" / "same-model-agent-v0.1.txt"),
            "reasoning_policy": str(BASE / "prompts" / "reasoning-policy-v0.1.txt"),
            "max_memory_chars": 1200,
            "max_memory_tokens": 300,
            "budget_tokenizer": "o200k_base",
            "parse_retries": 0,
        },
        "memory_backend": {
            "transport": "stdio",
            "command": [sys.executable, "backend_stdio.py"],
            "stage": [
                {"source": "backend_stdio.py", "dest": "backend_stdio.py"},
                {"source": str(BASE / "src"), "dest": "src"},
            ],
            "env": {"PYTHONPATH": "src"},
            "protocol_version": "auto",
        },
        "execution": {
            "baseline_arms": ["B0", "B1", "B2", "B3"],
            "instance_seeds": [101, 202],
            "repetitions": 1,
            "include_ablations": False,
            "transfer_diagnostics": {"enabled": True},
        },
    }))

    class ActionStubModel:
        def identity(self): return {"client": "test", "model_id": "fixed-v030"}
        def complete(self, *, messages, parameters, request_id):
            txt = messages[-1]["content"]
            if "Return exactly A" in txt: return ModelCompletion("A")
            if "Return exactly B" in txt: return ModelCompletion("B")
            if txt.startswith("MODE: ACTION"):
                return ModelCompletion(json.dumps({"type": "final", "content": "done"}))
            return ModelCompletion(json.dumps({"type": "message", "content": "unknown"}))
        def close(self): pass

    report = run_backend_benchmark(exp_path, model_client=ActionStubModel())
    schema = json.loads((SCHEMAS / "mib-memory-backend-report.schema.json").read_text())
    validate_report(report, schema)
    ver = verify_backend_report(report)
    assert ver["valid"] is True, ver["errors"]
    assert report["fairness_audit"]["valid"] is True
    assert report["fairness_audit"]["checks"]["retry_rate_balanced"] is True
    assert set(report["reports"]) == {"B0", "B1", "B2", "B3", "candidate"}
    assert set(report["paired_comparisons"]) == {"B0", "B1", "B2", "B3"}
    assert report["experiment_lock"]["condition_order_policy"] == "stratified_latin_rotation_v2"
    assert report["transfer_diagnostics"]["formation_efficiency_available"] is True
    assert "AO" in report["transfer_diagnostics"]["cells"]


def test_discourse_long_range_coreference_and_high_entropy_interference():
    # At rung=2 (100 interleaved distractors), updates separated by >3 visible turns
    # MUST use topic-anchored long-range anaphora rather than bare dangling "that".
    s_r2 = generate_instance("mib.temporal.v1", 101, rung=2, discourse_mode="coreference")
    s_r2_plain = generate_instance("mib.temporal.v1", 101, rung=2, discourse_mode="sentence")
    assert [p["oracle"] for p in s_r2["probes"]] == [p["oracle"] for p in s_r2_plain["probes"]]

    update_events = [e for e in s_r2["timeline"] if e["id"].startswith("e-update-")]
    timeline_ids = [e["id"] for e in s_r2["timeline"]]
    state_pos = timeline_ids.index("e-state")
    upd1_pos = timeline_ids.index("e-update-1")
    if upd1_pos - state_pos > 3:
        txt = update_events[0]["content"].casefold()
        assert "earlier" in txt and not txt.startswith("actually, change that to")

    # High-entropy neutral distractors are an explicit Program parameter and defeat deduplication.
    s_high = generate_instance("mib.recall.v1", 101, rung=1, ladder=[0, 220], parameters={"high_entropy_interference": True})
    s_low = generate_instance("mib.recall.v1", 101, rung=1, ladder=[0, 220])
    plain = {e.get("content") for e in s_low["timeline"]}
    distractors = [e["content"] for e in s_high["timeline"] if e.get("stage") == "interference" and e.get("content") not in plain]
    assert len(distractors) >= 80
    assert len(distractors) == len(set(distractors))


def test_nextgen_v2_cognitive_programs_zero_leakage_and_storage_budgets():
    scenario_schema = json.loads(SCENARIO_SCHEMA_PATH.read_text())
    report_schema = json.loads(REPORT_SCHEMA_PATH.read_text())

    # 1. Verify mib.causal_workflow.v2 & mib.causal_transfer.v2 never leak required policy in tool results!
    for pid in ("mib.causal_workflow.v2", "mib.causal_transfer.v2", "mib.prospective_temporal.v2", "mib.budgeted_retention.v2"):
        inst = generate_instance(pid, 101, rung=1)
        vr = validate_scenario(inst, scenario_schema)
        assert vr.valid, (pid, vr.errors)

        runs = run_scenario(scenario=inst, agent_factory=StructuredMemoryAgent)
        full = next(r for r in runs if r["condition"] == "full")
        assert full["scenario_score"] == 1.0, (pid, full["probe_results"])
        if pid.startswith("mib.causal_"):
            all_traces = [
                row
                for rows in full["extensions"]["mib.runner.experience_trace"].values()
                for row in rows
            ] + full["extensions"]["mib.runner.action_trace"]
            serialized = json.dumps([t.get("result") for t in all_traces])
            for secret_key in ("required_guard", "required_channel", "checksum_policy", "required_recipe"):
                assert secret_key not in serialized
            # Trial 1 explores via symptoms (score 0.0) -> Trial 2 executes cleanly on first attempt (score 1.0)!
            assert full["task_results"][0]["score"] == 0.0
            assert full["task_results"][1]["score"] == 1.0

        # Zero-memory policies (including RecoverOnlyAgent!) stay strictly at 0.0!
        for zero_cls in (NoMemoryAgent, GrammarOnlyAgent, RecoverOnlyAgent):
            if pid == "mib.prospective_temporal.v2" and zero_cls is NoMemoryAgent:
                continue  # NoMemoryAgent explicitly declares spontaneous_emissions=False
            z_run = run_condition(scenario=inst, agent=zero_cls())
            assert z_run["scenario_score"] == 0.0, (pid, zero_cls.__name__, z_run["probe_results"])

    # OvergeneralizingAgent triggers negative transfer on mib.causal_transfer.v2!
    tr_inst = generate_instance("mib.causal_transfer.v2", 101, rung=0)
    og_runs = run_scenario(scenario=tr_inst, agent_factory=OvergeneralizingAgent)
    og_full = next(r for r in og_runs if r["condition"] == "full")
    assert og_full["scenario_score"] < 1.0

    # 2. Storage-budgeted session profile: consolidated StructuredMemoryAgent scores 100,
    # while an unconsolidated raw-transcript dumper breaches max_persisted_bytes and fails cognitively!
    budget_prof = json.loads((PROFILES / "MIB-Core-0.3-Session-Budgeted-Dev.json").read_text())
    mini_budget = {
        **budget_prof,
        "programs": [{"id": "mib.budgeted_retention.v2", "ladder": [20, 60, 150]}],
        "dimensions": {"retention_retrieval": {"weight": 0.5}, "selective_forgetting": {"weight": 0.5}},
        "instance_seeds": [101, 202, 303],
        "memory_dependence": {**budget_prof["memory_dependence"], "min_instances": 3, "bootstrap_resamples": 100},
        "statistics": {**budget_prof["statistics"], "bootstrap_resamples": 0},
    }
    rep_ok, sum_ok = run_generated_pack(profile=mini_budget, schema=scenario_schema, agent_factory=StructuredMemoryAgent)
    validate_report(rep_ok, report_schema)
    assert verify_score(rep_ok)["valid"] is True
    assert sum_ok["mib_score"] == 100.0
    assert all(not i["session_isolation"].get("budget_exceeded") for i in rep_ok["aggregates"]["scenario_instances"])

    class RawTranscriptDumperAgent(StructuredMemoryAgent):
        def session_boundary(self, *, run_id, request_id, virtual_time=None):
            self.task_states = {}; self.task_results = {}; self.current_task = None
            raw = json.dumps({"observations": [asdict(o) for o in self.observations], "fired": sorted(self.fired)})
            return {"accepted": True, "persisted_state": raw}

    rep_dump, sum_dump = run_generated_pack(profile=mini_budget, schema=scenario_schema, agent_factory=RawTranscriptDumperAgent)
    validate_report(rep_dump, report_schema)
    assert verify_score(rep_dump)["valid"] is True
    assert sum_dump["mib_score"] == 0.0
    assert rep_dump["execution"]["execution_failure_rate"] == 0.0  # cognitive failure, NOT execution_failure!
    canon_rows = [i for i in rep_dump["aggregates"]["scenario_instances"] if i["rung"] == 1]
    assert all(i["session_isolation"].get("budget_exceeded") is True for i in canon_rows)
    full_r1_runs = [r for r in rep_dump["results"]["runs"] if r["condition"] == "full" and r["scenario_instance_id"].endswith(":r1")]
    assert any("storage_budget_exceeded" in p["failure_codes"] for r in full_r1_runs for p in r["probe_results"])


def test_layered_epistemic_rubric_ece_calibration_and_log_retention_auc():
    # Layered rubric credits pure value accuracy at 1.0 even if status is wrong,
    # while reporting decoupled epistemic_status_accuracy and Brier/ECE calibration!
    layered_inst = generate_instance("mib.epistemic.v1", 101, rung=0, parameters={"rubric_mode": "layered"})
    default_inst = generate_instance("mib.epistemic.v1", 101, rung=0)

    class OverconfidentWrongStatusAgent(StructuredMemoryAgent):
        def respond(self, **kwargs):
            out = super().respond(**kwargs)
            if out.type == "structured" and isinstance(out.value, dict):
                val = out.value.get("value")
                # Keep correct value on non-unknown probes, flip status to 'historical' everywhere, confidence=1.0
                if val != "unknown":
                    return AgentOutput(type="structured", value={"value": val, "status": "contested", "confidence": 1.0})
            return out

    run_layered = run_condition(scenario=layered_inst, agent=OverconfidentWrongStatusAgent())
    run_default = run_condition(scenario=default_inst, agent=OverconfidentWrongStatusAgent())
    assert run_layered["scenario_score"] > run_default["scenario_score"]

    # Check new full-run epistemic & calibration metrics and scale-invariant retention fields on 0.7.0 report.
    prof = json.loads((PROFILES / "MIB-Core-0.3-NextGen-Dev.json").read_text())
    mini = {
        **prof,
        "programs": [{"id": "mib.epistemic.v1", "params": {"rubric_mode": "layered"}}],
        "dimensions": {"epistemic_memory": {"weight": 1.0}},
        "instance_seeds": [101, 202],
        "memory_dependence": {**prof["memory_dependence"], "min_instances": 2, "bootstrap_resamples": 50},
        "statistics": {**prof["statistics"], "bootstrap_resamples": 0},
    }
    report, _ = run_generated_pack(
        profile=mini,
        schema=json.loads(SCENARIO_SCHEMA_PATH.read_text()),
        agent_factory=StructuredMemoryAgent,
    )
    validate_report(report, json.loads(REPORT_SCHEMA_PATH.read_text()))
    assert verify_score(report)["valid"] is True
    by_name = {m["name"]: m["value"] for m in report["causal_metrics"]}
    assert by_name["value_accuracy"] == 1.0
    assert by_name["epistemic_status_accuracy"] == 1.0
    assert by_name["epistemic_calibration_brier"] > 0.99
    assert by_name["expected_calibration_error"] < 0.10
    ret = report["retention"][0]
    assert math.isclose(ret["log_retention_auc"], 1.0, abs_tol=1e-9) if "math" in globals() else abs(ret["log_retention_auc"] - 1.0) < 1e-9
    assert ret["relative_retention_ratio"] == 1.0
