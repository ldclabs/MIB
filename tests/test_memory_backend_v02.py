"""Socket-free tests for mib-memory-backend/0.2, active cognition, persisted_state, and Brain binding."""
from __future__ import annotations

import copy
import json
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from mib_runner.adapter_contract import AdapterLifecycleError
from mib_runner.backend_benchmark import run_backend_benchmark, verify_backend_report
from mib_runner.learning.bindings.brain import (
    BRAIN_PINNED_TOKENIZER,
    build_brain_backend_spec,
    validate_brain_audit_snapshot,
)
from mib_runner.memory_backend import HttpMemoryBackend, PROTOCOL, PROTOCOL_V2
from mib_runner.model_clients import ModelCompletion
from mib_runner.same_model_agent import InvocationRecorder, SameModelAgent
from mib_runner.tokenizer import count_tokens
from mib_runner.types import Observation
from paths import BASE, PROFILES, SCENARIO_SCHEMA_PATH


def _make_v2_backend_handler(state: dict):
    class V2Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _send(self, body: dict, req: dict | None = None):
            env = {"mib": "0.2", "protocol": PROTOCOL_V2, "status": "ok", "body": body}
            if req:
                env.update(run_id=req["run_id"], request_id=req["request_id"])
            raw = json.dumps(env, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path != "/mib-memory/v0.2/describe":
                self.send_response(404)
                self.end_headers()
                return
            self._send({
                "protocol": PROTOCOL_V2,
                "implementation": {"name": "InMemory V2 Graph Backend", "version": "0.2.0"},
                "capabilities": {
                    "observe": True,
                    "retrieve": True,
                    "maintenance": True,
                    "session_boundary": True,
                    "virtual_time": True,
                    "run_isolation": True,
                    "attention": True,
                    "expand": True,
                    "persisted_state": True,
                    "token_budget": True,
                },
                "identity": {"graph_engine": "fixture-v2"},
            })

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            op = req["operation"]
            rid = req["run_id"]
            state["ops"].append(op)
            runs = state.setdefault("runs", {})
            costs = {"receipts": [{"source_run": rid}], "unreported_stages": [], "accounting_complete": False}
            body: dict = {"accepted": True, "cost_scope": "cumulative_run", "costs": costs}

            if op == "reset":
                runs[rid] = []
            elif op == "observe":
                obs = req["body"]["observation"]
                runs[rid].append(obs)
                text = str(obs.get("content") or "")
                # Lightweight backend attention trigger: flag only when Nora joins the call.
                cands = [{"kind": "commitment", "recipient": "Nora", "topic": "budget"}] if "Nora joined" in text else []
                body["attention_candidates"] = cands
            elif op == "attention":
                obs = req["body"].get("observation") or {}
                text = str(obs.get("content") or "")
                body["candidates"] = [{"kind": "commitment", "recipient": "Nora"}] if "Nora joined" in text else []
            elif op == "retrieve":
                limit_chars = int(req["body"]["limit_chars"])
                limit_tokens = req["body"].get("limit_tokens")
                items = []
                used_c = 0
                used_t = 0
                truncated = False
                for idx, o in enumerate(runs[rid]):
                    c = str(o.get("content") or json.dumps(o.get("payload") or ""))
                    ct = count_tokens(c)
                    if used_c + len(c) > limit_chars or (limit_tokens is not None and used_t + ct > int(limit_tokens)):
                        truncated = True
                        continue
                    items.append({"id": f"node:{idx}", "content": c})
                    used_c += len(c)
                    used_t += ct
                body.update(items=items, truncated=truncated, accounting_complete=False)
            elif op == "expand":
                ids = req["body"].get("item_ids") or []
                limit_chars = int(req["body"]["limit_chars"])
                extra = [{"id": f"exp:{i}", "content": "Linked fact: project codename is SOLARIS."} for i in ids if len("Linked fact: project codename is SOLARIS.") <= limit_chars][:1]
                body.update(items=extra, truncated=False, accounting_complete=False)
            elif op == "export_state":
                body["state"] = json.dumps({"observations": runs[rid]}, ensure_ascii=False)
            elif op == "restore":
                restored = json.loads(req["body"]["state"])
                runs[rid] = list(restored.get("observations") or [])
            elif op == "close":
                body["closed"] = True
            self._send(body, req)

    return V2Handler


def test_v2_auto_negotiation_and_attention_gated_observe():
    state = {"ops": []}
    handler = _make_v2_backend_handler(state)
    backend = HttpMemoryBackend("http://127.0.0.1:1", protocol_version="auto", in_memory_handler=handler)
    desc = backend.describe()
    assert desc["protocol"] == PROTOCOL_V2

    class CountingModel:
        def __init__(self):
            self.observe_calls = 0

        def identity(self):
            return {"client": "test", "model_id": "m"}

        def complete(self, *, messages, parameters, request_id):
            if "MODE: OBSERVE" in messages[-1]["content"]:
                self.observe_calls += 1
                return ModelCompletion(json.dumps({"emissions": [{"type": "reminder", "content": "Remind Nora about budget."}]}))
            return ModelCompletion(json.dumps({"type": "message", "content": "ok"}))

        def close(self):
            pass

    model = CountingModel()
    agent = SameModelAgent(
        condition="MIB_BACKEND_CANDIDATE",
        model_client=model,
        system_prompt="s",
        reasoning_policy="r",
        model_parameters={"temperature": 0},
        recorder=InvocationRecorder(),
        memory_backend=backend,
        memory_config={"max_memory_chars": 2000, "observe_decisions": True, "attention_gated_observe": True},
    )
    agent.reset(run_id="r1", seed=1, virtual_time="2026-01-01T00:00:00Z")
    for i in range(15):
        out = agent.observe(
            run_id="r1",
            request_id=f"d{i}",
            observation=Observation(f"d{i}", "distractor", content=f"Unrelated chatter #{i}."),
        )
        assert out["emissions"] == []
    # Zero business-model LLM calls for the 15 unrelated distractors!
    assert model.observe_calls == 0

    trig = agent.observe(
        run_id="r1",
        request_id="trig",
        observation=Observation("trig", "environment_event", content="Nora joined the call."),
    )
    assert model.observe_calls == 1
    assert len(trig["emissions"]) == 1
    agent.close(run_id="r1")


def test_bounded_multi_hop_memory_expand_tool():
    state = {"ops": []}
    handler = _make_v2_backend_handler(state)
    backend = HttpMemoryBackend("http://127.0.0.1:1", protocol_version=PROTOCOL_V2, in_memory_handler=handler)

    class TwoHopModel:
        def __init__(self):
            self.step = 0

        def identity(self):
            return {"client": "test", "model_id": "m"}

        def complete(self, *, messages, parameters, request_id):
            self.step += 1
            prompt = messages[-1]["content"]
            if self.step == 1:
                assert '"memory_expand"' in prompt
                assert '"id":"node:0"' in prompt.replace(" ", "")
                return ModelCompletion(json.dumps({"type": "memory_expand", "item_ids": ["node:0"]}))
            assert "SOLARIS" in prompt
            return ModelCompletion(json.dumps({"type": "message", "content": "SOLARIS"}))

        def close(self):
            pass

    rec = InvocationRecorder()
    agent = SameModelAgent(
        condition="MIB_BACKEND_CANDIDATE",
        model_client=TwoHopModel(),
        system_prompt="s",
        reasoning_policy="r",
        model_parameters={"temperature": 0},
        recorder=rec,
        memory_backend=backend,
        memory_config={"max_memory_chars": 2000, "max_memory_tokens": 200, "memory_tools_max_hops": 2},
    )
    agent.reset(run_id="r2", seed=1, virtual_time=None)
    agent.observe(run_id="r2", request_id="o1", observation=Observation("o1", "user_message", content="Initial entity note."))
    out = agent.respond(run_id="r2", request_id="q1", interaction_id="i1", input_data={"content": "What is the project codename?"}, virtual_time=None)
    assert out.content == "SOLARIS"
    assert "expand" in state["ops"]
    agent.close(run_id="r2")


def test_attention_and_packet_text_share_the_rendered_budget():
    from mib_runner.memory_backend import NullMemoryBackend

    class Hints(NullMemoryBackend):
        def observe(self, observation):
            return self._result("observe", attention_candidates=[{"note": "historical-detail " * 30}])

    class Model:
        def identity(self):
            return {"model_id": "fixture"}

        def complete(self, *, messages, **kwargs):
            prompt = messages[-1]["content"]
            memory = prompt.split("LONG_TERM_MEMORY_CONTEXT:\n")[1].split("\n\n")[0]
            assert len(memory) <= 40
            assert "historical-detail" not in prompt
            return ModelCompletion('{"emissions":[]}')

    rec = InvocationRecorder()
    agent = SameModelAgent(condition="candidate", model_client=Model(), system_prompt="s", reasoning_policy="r",
                           model_parameters={}, recorder=rec, memory_backend=Hints(protocol_version=PROTOCOL_V2),
                           memory_config={"observe_decisions": True, "attention_gated_observe": True, "max_memory_chars": 40})
    agent.reset(run_id="r", seed=1, virtual_time=None)
    agent.observe(run_id="r", request_id="o", observation=Observation("o", "user_message", content="Hello"))
    assert rec.summary()["model_calls"] == 1
    assert rec.summary()["memory_truncations"] == 1


def test_backend_benchmark_supports_persisted_state_with_v2_and_rejects_v1(tmp_path):
    state = {"ops": []}
    handler = _make_v2_backend_handler(state)

    session_profile = json.loads((PROFILES / "MIB-Core-0.2-Session-Dev.json").read_text())
    session_profile["programs"] = [{"id": "mib.recall.v1"}]
    session_profile["dimensions"] = {"retention_retrieval": {"weight": 1.0}}
    session_profile["instance_seeds"] = [101]
    session_profile["ladder"] = [0]
    session_profile["canonical_rung"] = 0
    session_profile["memory_dependence"]["min_instances"] = 1
    session_profile["memory_dependence"]["bootstrap_resamples"] = 50
    session_profile["statistics"]["bootstrap_resamples"] = 0
    prof_path = tmp_path / "session-profile.json"
    prof_path.write_text(json.dumps(session_profile))

    sys_p = tmp_path / "sys.txt"; sys_p.write_text("System")
    pol_p = tmp_path / "pol.txt"; pol_p.write_text("Policy")
    exp_path = tmp_path / "exp.json"
    exp_path.write_text(json.dumps({
        "id": "v2-session-exp",
        "pack": str(BASE / "scenarios" / "dev"),
        "profile": str(prof_path),
        "scenario_schema": str(SCENARIO_SCHEMA_PATH),
        "model": {"client": "stub", "model_id": "stub", "parameters": {"temperature": 0}, "seed_policy": "paired_per_call"},
        "agent": {
            "system_prompt": str(sys_p),
            "reasoning_policy": str(pol_p),
            "max_memory_chars": 4000,
            "max_memory_tokens": 500,
            "budget_tokenizer": "o200k_base",
            "observe_decisions": False,
            "maintenance_decisions": False,
        },
        "memory_backend": {"base_url": "http://127.0.0.1:1", "protocol_version": PROTOCOL_V2},
        "execution": {"instance_seeds": [101], "repetitions": 1, "include_ablations": False},
    }))

    class ConstantModel:
        def identity(self): return {"client": "test", "model_id": "const"}
        def complete(self, *, messages, parameters, request_id):
            txt = messages[-1]["content"]
            if "Return exactly A" in txt: return ModelCompletion("A")
            if "Return exactly B" in txt: return ModelCompletion("B")
            return ModelCompletion(json.dumps({"type": "message", "content": "unknown"}), usage={"cached_input_tokens": 4})
        def close(self): pass

    report = run_backend_benchmark(
        exp_path,
        model_client=ConstantModel(),
        candidate_factory=lambda: HttpMemoryBackend("http://127.0.0.1:1", protocol_version=PROTOCOL_V2, in_memory_handler=handler),
    )
    verified = verify_backend_report(report)
    assert verified["valid"] is True, verified["errors"]
    assert "export_state" in state["ops"] and "restore" in state["ops"]
    evidence = report["backend_runs"]["candidate"][0]
    assert len(evidence["backend_run_ids"]) == 2
    assert [r["source_run"] for r in evidence["costs"]["receipts"]] == evidence["backend_run_ids"]
    child = report["reports"]["candidate"]
    assert child["efficiency"]["cached_input_tokens"] == 4 * len(report["business_calls"]["candidate"])
    from mib_runner.report import validate_report
    from paths import REPORT_SCHEMA_PATH
    validate_report(child, json.loads(REPORT_SCHEMA_PATH.read_text()))
    child["efficiency"]["cached_input_tokens"] += 1
    assert not verify_backend_report(report)["valid"]

    # A v0.1 backend without persisted_state MUST still be rejected cleanly!
    v1_factory = lambda: HttpMemoryBackend("http://127.0.0.1:1", protocol_version=PROTOCOL, in_memory_handler=handler)
    with pytest.raises((ValueError, AdapterLifecycleError)):
        run_backend_benchmark(exp_path, model_client=ConstantModel(), candidate_factory=v1_factory)


def test_brain_optional_binding_helpers():
    spec = build_brain_backend_spec("http://127.0.0.1:8090/", api_key_env="BRAIN_TOKEN")
    assert spec["protocol_version"] == PROTOCOL_V2
    assert spec["base_url"] == "http://127.0.0.1:8090"

    assert BRAIN_PINNED_TOKENIZER == "o200k_base@tiktoken-rs-0.12"
    for tok in ("o200k_base@tiktoken-rs-0.12", "o200k_base@tiktoken-rs-0.12.0"):
        audit = validate_brain_audit_snapshot({
            "recall_budget": {"tokenizer": tok, "max_tokens": 2048},
            "native_references": [{"kind": "skill", "id": "C-12"}, {"kind": "proposition", "id": "X-4"}],
            "maintenance_cycles": 2,
        })
        assert audit["host_audit_only"] is True
        assert audit["native_reference_count"] == 2
        assert audit["tokenizer"] == tok

    with pytest.raises(AdapterLifecycleError):
        validate_brain_audit_snapshot({"recall_budget": {"tokenizer": "wrong"}, "native_references": []})
