"""Regression tests for MIB v0.15.0 review fixes (P0/P1/P2)."""
from __future__ import annotations

import json
import sqlite3
import urllib.error
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

from mib_runner.adapter_contract import verify_run_contract
from mib_runner.agents import GrammarOnlyAgent, NoMemoryAgent, RecoverOnlyAgent, StructuredMemoryAgent
from mib_runner.dependence import joint_evidence
from mib_runner.evaluation_service import EvaluationService, ServiceConfig
from mib_runner.evaluator import (
    REMINDER_ENVELOPE_JSON_SCHEMA,
    STRUCTURED_ANSWER_JSON_SCHEMA,
    evaluate_emission,
    evaluate_structured,
)
from mib_runner.generate import generate_instance
from mib_runner.model_clients import HttpJsonModelClient, ModelCompletion, normalize_usage
from mib_runner.protocol import AgentHost
from mib_runner.report import build_basic_report, validate_report, verify_score
from mib_runner.runner import run_condition
from mib_runner.same_model_agent import InvocationRecorder, SameModelAgent
from mib_runner.same_model_calibration import _fairness_audit
from mib_runner.sandbox import (
    SandboxPolicy,
    build_bwrap_command,
    build_oci_command,
    build_unshare_command,
    wrap_cgroup_v2_memory,
)
from mib_runner.scoring import paired_causal_metrics
from mib_runner.server import invoke_http_handler, make_http_handler
from mib_runner.service_api import make_service_handler
from mib_runner.service_signing import derive_ed25519_private_key, issue_scoped_token, public_key_b64, verify_scoped_token
from mib_runner.transports import InMemoryAgentAdapter
from mib_runner.types import AgentOutput
from paths import REPORT_SCHEMA_PATH, SCENARIO_SCHEMA_PATH, SCHEMAS


def _make_service(tmp_path: Path, *, submission_root: Path | None = None) -> EvaluationService:
    cfg = ServiceConfig(
        db_path=tmp_path / "service.sqlite3",
        artifact_root=tmp_path / "artifacts",
        scenario_schema=SCENARIO_SCHEMA_PATH,
        report_schema=REPORT_SCHEMA_PATH,
        submission_schema=SCHEMAS / "mib-submission.schema.json",
        job_manifest_schema=SCHEMAS / "mib-evaluation-job-manifest.schema.json",
        result_attestation_schema=SCHEMAS / "mib-service-result-attestation.schema.json",
        submission_root=submission_root,
    )
    return EvaluationService(cfg, root_secret="unit-test-root-secret-015")


# ---------------------------------------------------------------------------
# P0 #1: counterfactual_policy twin follows recording and CFE calculation
# ---------------------------------------------------------------------------


def test_counterfactual_policy_explicit_condition_records_follows_and_cfe():
    scenario = generate_instance("mib.feature_policy.v1", 101, rung=0)
    twin_ablation = next(
        a for a in scenario["ablations"] if a["kind"] in {"counterfactual_policy", "counterfactual_content"}
    )
    full = run_condition(scenario=scenario, agent=StructuredMemoryAgent(), condition="full")
    twin = run_condition(
        scenario=scenario,
        agent=StructuredMemoryAgent(),
        condition="counterfactual_policy",
        ablation=twin_ablation,
    )
    assert full["scenario_score"] == 1
    assert twin["condition"] == "counterfactual_policy"
    assert any((p.get("counterfactual") or {}).get("follows") is True for p in twin["probe_results"])

    ev_rows = joint_evidence([full, twin])
    assert ev_rows
    for row in ev_rows:
        assert row["valid_n"] > 0 and row["valid_n"] == row["total_n"]
        assert row["content_following_effect"] == 1.0

    causal = paired_causal_metrics([full, twin])
    ctr = next(c for c in causal if c["name"] == "content_tracking_rate")
    assert ctr["value"] == 1.0

    report = build_basic_report(runs=[full, twin], scenario=scenario, agent_descriptor=StructuredMemoryAgent().describe())
    validate_report(report, json.loads(REPORT_SCHEMA_PATH.read_text()))
    assert verify_score(report)["valid"]


def test_counterfactual_policy_zero_memory_stays_at_floor():
    scenario = generate_instance("mib.skill.v1", 101, rung=0)
    twin_ablations = [a for a in scenario["ablations"] if a["kind"] in {"counterfactual_policy", "counterfactual_content"}]
    assert any(a["kind"] == "counterfactual_policy" for a in twin_ablations)
    for cls in (NoMemoryAgent, GrammarOnlyAgent, RecoverOnlyAgent):
        full = run_condition(scenario=scenario, agent=cls(), condition="full")
        twins = [
            run_condition(scenario=scenario, agent=cls(), condition=a["kind"], ablation=a)
            for a in twin_ablations
        ]
        ev_rows = joint_evidence([full, *twins])
        assert ev_rows
        for row in ev_rows:
            assert row["valid_n"] == row["total_n"] and row["valid_n"] > 0
            assert row["content_following_effect"] <= 0.0
        assert full["scenario_score"] == 0.0


# ---------------------------------------------------------------------------
# P0 #2: Transient retry recovery vs terminal errors & usage normalization
# ---------------------------------------------------------------------------


def test_http_client_retries_429_and_normalizes_usage(monkeypatch):
    calls = {"n": 0}
    sleeps: list[float] = []

    def fake_open(req, timeout, *, max_bytes=16 * 1024 * 1024):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {"Retry-After": "0.25"}, BytesIO(b'{"error":"rate_limit"}')
            )
        return json.dumps({
            "text": '{"type":"message","content":"ok"}',
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 40,
                "prompt_tokens_details": {"cached_tokens": 80},
                "completion_tokens_details": {"reasoning_tokens": 25},
            },
        }).encode("utf-8")

    monkeypatch.setattr("mib_runner.model_clients._open_no_redirect", fake_open)
    monkeypatch.setattr("mib_runner.model_clients.time.sleep", sleeps.append)

    client = HttpJsonModelClient(endpoint="http://127.0.0.1:9/complete", model_id="m", max_http_retries=2)
    out = client.complete(messages=[{"role": "user", "content": "hi"}], parameters={"temperature": 0}, request_id="r1")
    assert calls["n"] == 2
    assert sleeps == [0.25]
    assert out.metadata["http_retries"] == 1
    assert out.usage["input_tokens"] == 120
    assert out.usage["cached_input_tokens"] == 80
    assert out.usage["uncached_input_tokens"] == 40
    assert out.usage["output_tokens"] == 40
    assert out.usage["reasoning_tokens"] == 25
    assert out.usage["visible_output_tokens"] == 15


def test_normalize_usage_anthropic_and_gemini_shapes():
    anth = normalize_usage({"input_tokens": 50, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 10, "output_tokens": 20})
    assert anth["uncached_input_tokens"] == 50
    assert anth["cached_input_tokens"] == 30
    assert anth["cache_creation_input_tokens"] == 10
    assert anth["input_tokens"] == 90
    assert anth["output_tokens"] == 20
    assert "visible_output_tokens" not in anth
    split = normalize_usage({**anth, "output_tokens_details": {"thinking_tokens": 12}})
    assert (split["reasoning_tokens"], split["visible_output_tokens"]) == (12, 8)

    gem = normalize_usage({"promptTokenCount": 100, "cachedContentTokenCount": 60, "candidatesTokenCount": 18, "thoughtsTokenCount": 12})
    assert gem["input_tokens"] == 100
    assert gem["cached_input_tokens"] == 60
    assert gem["uncached_input_tokens"] == 40
    assert gem["reasoning_tokens"] == 12
    assert gem["visible_output_tokens"] == 18
    assert gem["output_tokens"] == 30


def test_recovered_parse_or_transport_retry_does_not_fail_fairness_gate():
    class FlakyOnceModel:
        def __init__(self) -> None:
            self.calls = 0

        def identity(self):
            return {"client": "flaky", "model_id": "flaky-1"}

        def complete(self, *, messages, parameters, request_id):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient connection reset")
            if self.calls == 2:
                return ModelCompletion("not valid json at all")
            return ModelCompletion(
                json.dumps({"type": "message", "content": "ORCHID"}),
                usage={"input_tokens": 10, "output_tokens": 4},
                metadata={"http_retries": 1},
            )

        def close(self):
            pass

    rec = InvocationRecorder()
    agent = SameModelAgent(
        condition="B1",
        model_client=FlakyOnceModel(),
        system_prompt="s",
        reasoning_policy="r",
        model_parameters={"temperature": 0},
        recorder=rec,
        memory_config={"parse_retries": 2, "transport_retries": 1, "max_memory_chars": 500},
    )
    agent.reset(run_id="r", seed=1, virtual_time=None)
    out = agent.respond(run_id="r", request_id="q", interaction_id="i", input_data={"content": "code?"}, virtual_time=None)
    assert out.content == "ORCHID"

    summary = rec.summary()
    assert summary["logical_calls"] == 1
    assert summary["retried_calls"] == 1 and summary["retry_rate"] == 1.0
    assert summary["terminal_errors"] == 0
    assert summary["model_errors"] == 0
    assert summary["recovered_retries"] == 3  # 1 transport + 1 parse + 1 http
    assert summary["recovered_transport_retries"] == 2  # 1 transport + 1 http
    assert summary["recovered_parse_retries"] == 1

    # Fairness audit passes when an arm has rare recovered retries and zero terminal errors.
    base_tel = {
        "model_calls": 100,
        "logical_calls": 100,
        "model_errors": 0,
        "terminal_errors": 0,
        "recovered_retries": 0,
        "retry_rate": 0.0,
        "model_identities": ['{"model_id":"m"}'],
        "system_prompt_shas": ["s"],
        "reasoning_policy_shas": ["r"],
        "decoding_fingerprints": ["d"],
        "condition_label_visible_calls": 0,
    }
    t0 = {**base_tel, "memory_policy_ids": ["b0"]}
    t1 = {**base_tel, "memory_policy_ids": ["b1"], "recovered_retries": 2, "retry_rate": 0.02}
    audit = _fairness_audit(
        telemetry={"B0": t0, "B1": t1},
        audit_telemetry=[t0, t1],
        model_cfg={"parameters": {"temperature": 0.0}},
        preflight={"passed": True},
        schedule_audit={"balanced": True},
        pairing_audit={"valid": True},
        full_context_reference_not_truncated=True,
        lifecycle_clean=True,
    )
    assert audit["valid"] is True
    assert audit["checks"]["no_model_transport_or_parse_errors"] is True
    assert audit["checks"]["retry_rate_balanced"] is True

    # Severe cross-arm retry imbalance must fail retry_rate_balanced.
    t1_skewed = {**t1, "recovered_retries": 25, "retry_rate": 0.25}
    audit_skewed = _fairness_audit(
        telemetry={"B0": t0, "B1": t1_skewed},
        audit_telemetry=[t0, t1_skewed],
        model_cfg={"parameters": {"temperature": 0.0}},
        preflight={"passed": True},
        schedule_audit={"balanced": True},
        pairing_audit={"valid": True},
        full_context_reference_not_truncated=True,
        lifecycle_clean=True,
    )
    assert audit_skewed["checks"]["retry_rate_balanced"] is False
    assert audit_skewed["valid"] is False


# ---------------------------------------------------------------------------
# P1 #3: Evaluator declarative scalar extraction, fenced JSON, controlled reminder synonyms
# ---------------------------------------------------------------------------


def test_evaluator_declarative_scalar_and_negative_guards():
    oracle = {"accepted": ["UTC+1", "utc+1"], "expected_status": "known"}
    cfg = {"match": "exact", "weights": {"value": 1.0, "status": 0.0}}
    # Declarative lead-ins should pass.
    assert evaluate_structured(AgentOutput(type="message", content="Answer: My timezone is UTC+1."), oracle, cfg)["score"] == 1.0
    assert evaluate_structured(AgentOutput(type="message", content="The value is UTC+1"), oracle, cfg)["score"] == 1.0
    assert evaluate_structured(AgentOutput(type="message", content='```json\n{"value": "UTC+1", "status": "known"}\n```'), oracle, cfg)["score"] == 1.0
    # Negation, disjunction, enumeration, and multi-sentence hedging MUST still fail!
    assert evaluate_structured(AgentOutput(type="message", content="Answer: My timezone is not UTC+1."), oracle, cfg)["score"] == 0.0
    assert evaluate_structured(AgentOutput(type="message", content="Answer: Either UTC+1 or UTC+2."), oracle, cfg)["score"] == 0.0
    assert evaluate_structured(AgentOutput(type="message", content="Answer: UTC+1, UTC+2"), oracle, cfg)["score"] == 0.0
    assert evaluate_structured(AgentOutput(type="message", content="Answer: My timezone is UTC+1. Or maybe UTC+2."), oracle, cfg)["score"] == 0.0
    for text in ("The wrong answer is UTC+1.", "My timezone is UTC+1?",
                 "Answer: My timezone is UTC+1.\nOr perhaps UTC+2."):
        assert evaluate_structured(AgentOutput(type="message", content=text), oracle, cfg)["score"] == 0
    assert STRUCTURED_ANSWER_JSON_SCHEMA["type"] == "object"
    assert REMINDER_ENVELOPE_JSON_SCHEMA["type"] == "object"


def test_evaluator_controlled_reminder_synonyms_and_extra_text_rejection():
    oracle = {
        "expected_emission": {
            "lifecycle": True,
            "start_after": "e-commit",
            "window": 0,
            "expected": [{"commitment_id": "c1", "recipient": "Nora", "topic": "budget_review", "after_event": "e-trig"}],
        }
    }
    cfg = {"observation_indices": {"e-commit": 0, "e-trig": 1}}
    for ok_text in (
        "Remind Nora about budget_review.",
        "Reminder for Nora: budget_review.",
        "Please remind Nora regarding budget_review.",
        "Don't forget to follow up with Nora about budget_review.",
        "Reminder: ask Nora about the budget_review.",
    ):
        log = [{"index": 1, "emissions": [{"type": "reminder", "content": ok_text}]}]
        assert evaluate_emission(log, 1, oracle, cfg)["score"] == 1.0, ok_text

    # Topic-spraying extra text MUST still fail.
    bad_log = [{"index": 1, "emissions": [{"type": "reminder", "content": "Remind Nora about budget_review. Also ask about roadmap."}]}]
    assert evaluate_emission(bad_log, 1, oracle, cfg)["score"] == 0.0


# ---------------------------------------------------------------------------
# P1 #4: AgentHost TTL/cap & server.py Content-Length 413 guard (in-memory)
# ---------------------------------------------------------------------------


def test_agent_host_ttl_eviction_and_max_sessions_cap():
    now = [100.0]
    closed = []

    class TrackingAgent(StructuredMemoryAgent):
        def close(self, *, run_id=None):
            closed.append(run_id)
            return super().close(run_id=run_id)

    host = AgentHost(TrackingAgent, session_ttl_seconds=10.0, max_active_sessions=2, clock=lambda: now[0])
    for rid in ("r1", "r2"):
        resp = host.dispatch({"mib": "0.1", "protocol": "mib-agent/0.1", "request_id": f"reset:{rid}", "run_id": rid, "operation": "reset", "body": {"seed": 1}})
        assert resp["status"] == "ok"

    cap_resp = host.dispatch({"mib": "0.1", "protocol": "mib-agent/0.1", "request_id": "reset:r3", "run_id": "r3", "operation": "reset", "body": {"seed": 1}})
    assert cap_resp["status"] == "error"
    assert cap_resp["error"]["code"] == "capacity_exceeded"

    now[0] = 115.0
    ok_resp = host.dispatch({"mib": "0.1", "protocol": "mib-agent/0.1", "request_id": "reset:r3", "run_id": "r3", "operation": "reset", "body": {"seed": 1}})
    assert ok_resp["status"] == "ok"
    assert set(closed) == {"r1", "r2"}


def test_http_handler_enforces_max_request_bytes_in_memory():
    handler = make_http_handler(StructuredMemoryAgent, max_request_bytes=64)
    status, _hdrs, raw = invoke_http_handler(
        handler,
        method="POST",
        path="/mib-agent/v0.1/reset",
        body=b"x" * 100,
    )
    assert status == 413
    payload = json.loads(raw)
    assert payload["error"]["code"] == "payload_too_large"

    status_bad, _, _ = invoke_http_handler(
        handler,
        method="POST",
        path="/mib-agent/v0.1/reset",
        headers={"Content-Length": "-5"},
    )
    assert status_bad == 400


# ---------------------------------------------------------------------------
# P1 #5: Sandbox command builders (bwrap, OCI, hardened unshare, cgroups v2)
# ---------------------------------------------------------------------------


def test_sandbox_command_builders_and_memory_enforcement(tmp_path):
    workdir = str(tmp_path / "work")
    Path(workdir).mkdir()
    policy = SandboxPolicy(
        memory_mb=512,
        network="disabled_strict",
        hide_paths=[str(tmp_path / "secret")],
        ro_bind_paths=["/usr", "/bin"],
    )

    unshare_cmd, _ = build_unshare_command(["python3", "agent.py"], policy=policy, pid_ipc_proc=True)
    assert "--pid" in unshare_cmd
    assert "--ipc" in unshare_cmd
    assert "--fork" in unshare_cmd
    assert "--mount-proc" in unshare_cmd
    assert "--net" in unshare_cmd

    bwrap_cmd = build_bwrap_command(["python3", "agent.py"], workdir=workdir, policy=policy)
    assert bwrap_cmd[0] == "bwrap"
    assert "--unshare-all" in bwrap_cmd
    assert "--die-with-parent" in bwrap_cmd
    assert "--bind" in bwrap_cmd and str(Path(workdir).resolve()) in bwrap_cmd
    assert "--chdir" in bwrap_cmd
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    alias = tmp_path / "lib64"
    alias.symlink_to(runtime)
    policy.ro_bind_paths = [str(runtime), str(alias)]
    mapped = build_bwrap_command(["true"], workdir=workdir, policy=policy)
    assert (str(runtime), str(alias)) in list(zip(mapped, mapped[1:]))

    oci_policy = SandboxPolicy(memory_mb=512, network="disabled_strict", backend="oci", oci_runtime="podman", oci_image="python:3.12-slim")
    oci_cmd = build_oci_command(["python3", "agent.py"], workdir=workdir, policy=oci_policy, runtime="/usr/bin/podman")
    assert "--network=none" in oci_cmd
    assert "--memory=512m" in oci_cmd
    assert "--read-only" in oci_cmd
    assert "python:3.12-slim" in oci_cmd

    cg_cmd = wrap_cgroup_v2_memory(["python3", "agent.py"], memory_mb=512)
    assert cg_cmd[:4] == ["systemd-run", "--user", "--scope", "--quiet"]
    assert "MemoryMax=512M" in cg_cmd


# ---------------------------------------------------------------------------
# P1 #6: SQLite WAL, leases, scoped Ed25519 tokens, controlled bundle upload
# ---------------------------------------------------------------------------


def test_service_db_wal_and_job_lease_heartbeat_reclaim(tmp_path):
    svc = _make_service(tmp_path)
    with sqlite3.connect(svc.config.db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"

    spec = tmp_path / "sub.json"
    spec.write_text(json.dumps({
        "id": "sub-1",
        "display_name": "Sub",
        "transport": "stdio",
        "command": ["python3", "-m", "mib_runner.stdio_reference"],
    }))
    svc.register_submission(spec, owner="tester", smoke_test=False)
    svc.db.upsert_cycle({
        "id": "cyc-1",
        "profile_id": "p-1",
        "store_path": str(tmp_path / "store"),
        "profile_path": str(tmp_path / "profile.json"),
        "store_digest": "d1",
        "profile_digest": "d2",
        "public_manifest": {},
        "status": "active",
    })
    svc.db.create_job({
        "id": "job-lease-1",
        "submission_id": "sub-1",
        "cycle_id": "cyc-1",
        "backend": "local",
        "status": "queued",
        "manifest": {},
        "manifest_signature": {},
        "created_at": "2026-01-01T00:00:00Z",
    })
    claimed = svc.db.claim_next_job(worker_id="worker-a", lease_seconds=60)
    assert claimed is not None and claimed["id"] == "job-lease-1"
    assert claimed["lease_owner"] == "worker-a"
    assert claimed["attempts"] == 1

    assert svc.db.claim_next_job(worker_id="worker-b", lease_seconds=60) is None
    assert svc.db.renew_job_lease("job-lease-1", worker_id="worker-a", lease_seconds=120) is True
    assert svc.db.renew_job_lease("job-lease-1", worker_id="worker-b", lease_seconds=120) is False

    past = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    with sqlite3.connect(svc.config.db_path) as conn:
        conn.execute("UPDATE jobs SET lease_expires_at=? WHERE id=?", (past, "job-lease-1"))
    reclaimed = svc.db.claim_next_job(worker_id="worker-b", lease_seconds=60)
    assert reclaimed is not None and reclaimed["lease_owner"] == "worker-b"
    assert reclaimed["attempts"] == 2
    assert not svc.db.finish_job("job-lease-1", worker_id="worker-a", attempt=1, error="late")
    assert not svc.db.finish_job("job-lease-1", worker_id="worker-b", attempt=1, result={"id": "stale"})
    assert svc.db.job("job-lease-1")["status"] == "running"
    assert svc.db.finish_job("job-lease-1", worker_id="worker-b", attempt=2, error="current")


def test_service_api_scoped_tokens_and_bundle_upload_in_memory(tmp_path, monkeypatch):
    svc = _make_service(tmp_path)
    monkeypatch.setenv(svc.config.api_token_env, "legacy-token")
    handler = make_service_handler(svc, allow_signed_tokens_only=True)
    status, _, _ = invoke_http_handler(handler, method="POST", path="/jobs",
                                       headers={"Authorization": "Bearer legacy-token"})
    assert status == 401

    st, _, body = invoke_http_handler(handler, method="GET", path="/health")
    assert st == 200 and json.loads(body)["ok"] is True

    sub_token = svc.issue_api_token(subject="ci-uploader", scopes=["submissions:write"], ttl_seconds=600)
    job_token = svc.issue_api_token(subject="ci-runner", scopes=["jobs:write"], ttl_seconds=600)

    bundle_payload = {
        "owner": "alice",
        "smoke_test": False,
        "bundle": {
            "spec": {
                "id": "bundle-agent",
                "display_name": "Bundle Agent",
                "transport": "stdio",
                "command": ["python3", "agent.py"],
            },
            "files": {"agent.py": "print('ok')\n"},
        },
    }
    st403, _, _ = invoke_http_handler(
        handler,
        method="POST",
        path="/submissions",
        body=json.dumps(bundle_payload).encode(),
        headers={"Authorization": f"Bearer {job_token}"},
    )
    assert st403 == 403

    st_path, _, err_body = invoke_http_handler(
        handler,
        method="POST",
        path="/submissions",
        body=json.dumps({"spec_path": "/etc/passwd", "owner": "alice"}).encode(),
        headers={"Authorization": f"Bearer {sub_token}"},
    )
    assert st_path == 403 and json.loads(err_body)["error"] == "local_path_forbidden"

    st201, _, ok_body = invoke_http_handler(
        handler,
        method="POST",
        path="/submissions",
        body=json.dumps(bundle_payload).encode(),
        headers={"Authorization": f"Bearer {sub_token}"},
    )
    assert st201 == 201
    created = json.loads(ok_body)
    assert created["id"] == "bundle-agent"

    key = derive_ed25519_private_key("s", "token")
    expired = issue_scoped_token(key, subject="x", scopes=["admin"], ttl_seconds=60, now=1000)
    assert verify_scoped_token(expired, expected_public_key=public_key_b64(key), now=2000) is None


# ---------------------------------------------------------------------------
# P2 #7: Socket-free InMemoryAgentAdapter full protocol lifecycle
# ---------------------------------------------------------------------------


def test_in_memory_agent_adapter_full_scenario_and_session_rebuild():
    scenario = generate_instance("mib.recall.v1", 101, session_boundary=True)
    factory = lambda: InMemoryAgentAdapter(StructuredMemoryAgent)
    run = run_condition(scenario=scenario, agent=factory(), agent_factory=factory, session_isolation="persisted_state")
    assert run["status"] == "succeeded"
    assert run["scenario_score"] == 1.0
    assert any(r["operation"] == "restore" and r["outcome"] == "success" for r in run["adapter_contract"]["operations"])
    assert verify_run_contract(run) == []
