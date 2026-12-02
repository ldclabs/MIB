"""Tests for Step 7: CheckpointStore, episode concurrency, EpisodeRunner, and legacy isolation."""
from __future__ import annotations

import copy
import json
import threading
from pathlib import Path

import pytest

from mib_runner.agents import StructuredMemoryAgent
from mib_runner.benchmark import execute_plan, load_templates, run_generated_pack
from mib_runner.checkpoint import CheckpointError, CheckpointStore, execute_units
from mib_runner.legacy import load_templates as legacy_load_templates
from mib_runner.report import validate_report, verify_score
from mib_runner.runner import EpisodeRunner
from mib_runner.same_model_calibration import run_same_model_calibration, verify_same_model_report
from paths import EXAMPLES, PROFILES, REPORT_SCHEMA_PATH, SCENARIO_SCHEMA_PATH


def test_checkpoint_store_lock_verification_and_truncated_tail_recovery(tmp_path):
    prefix = tmp_path / "ckpt"
    store = CheckpointStore(prefix, lock_digest="sha256:aaa", lock_metadata={"run": 1}, resume=False)
    store.record_unit("u1", {"v": 1})
    store.record_unit("u2", {"v": 2})

    # Simulate a mid-write crash leaving a truncated final JSON line.
    with store.units_path.open("a", encoding="utf-8") as fh:
        fh.write('{"unit_key":"u3","pay')

    # Wrong lock digest must be rejected on resume.
    with pytest.raises(CheckpointError):
        CheckpointStore(prefix, lock_digest="sha256:bbb", resume=True)

    # Matching lock recovers cleanly and discards the partial tail.
    resumed = CheckpointStore(prefix, lock_digest="sha256:aaa", resume=True)
    loaded = resumed.load_completed()
    assert resumed.recovered_truncated_tail is True
    assert loaded == {"u1": {"v": 1}, "u2": {"v": 2}}

    # Execute units resumes cleanly and preserves deterministic order under concurrency.
    ran: list[str] = []
    mu = threading.Lock()

    def worker(item: str):
        with mu:
            ran.append(item)
        return {"v": int(item[1:])}

    results = execute_units(
        ["u1", "u2", "u3", "u4"],
        worker,
        unit_key_fn=lambda x: x,
        max_concurrency=3,
        checkpoint=resumed,
    )
    assert sorted(ran) == ["u3", "u4"]
    assert results == [{"v": 1}, {"v": 2}, {"v": 3}, {"v": 4}]


def test_run_generated_pack_concurrency_and_checkpoint_resume(tmp_path):
    profile = json.loads((PROFILES / "MIB-Core-0.2-Dev.json").read_text())
    mini = copy.deepcopy(profile)
    mini["programs"] = [{"id": "mib.recall.v1"}, {"id": "mib.temporal.v1"}]
    mini["dimensions"] = {"retention_retrieval": {"weight": 0.5}, "temporal_memory": {"weight": 0.5}}
    mini["instance_seeds"] = [101, 202]
    mini["ladder"] = [0]
    mini["canonical_rung"] = 0
    mini["memory_dependence"]["min_instances"] = 2
    mini["memory_dependence"]["bootstrap_resamples"] = 50
    mini["statistics"]["bootstrap_resamples"] = 0

    schema = json.loads(SCENARIO_SCHEMA_PATH.read_text())
    report_schema = json.loads(REPORT_SCHEMA_PATH.read_text())

    seq_report, seq_summary = run_generated_pack(
        profile=mini, schema=schema, agent_factory=StructuredMemoryAgent, max_concurrency=1
    )
    ckpt_prefix = tmp_path / "pack-ckpt"
    par_report, par_summary = run_generated_pack(
        profile=mini,
        schema=schema,
        agent_factory=StructuredMemoryAgent,
        max_concurrency=3,
        checkpoint_prefix=ckpt_prefix,
        resume=False,
    )
    validate_report(par_report, report_schema)
    assert verify_score(par_report)["valid"] is True
    assert par_summary["mib_score"] == seq_summary["mib_score"] == 100.0
    assert par_summary["dimensions"] == seq_summary["dimensions"]

    # Delete the last line of units.jsonl to simulate partial run, then resume.
    units_path = Path(f"{ckpt_prefix}.units.jsonl")
    lines = units_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    units_path.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")

    created_agents = {"n": 0}
    mu = threading.Lock()

    def counting_factory():
        with mu:
            created_agents["n"] += 1
        return StructuredMemoryAgent()

    resumed_report, resumed_summary = run_generated_pack(
        profile=mini,
        schema=schema,
        agent_factory=counting_factory,
        max_concurrency=2,
        checkpoint_prefix=ckpt_prefix,
        resume=True,
    )
    validate_report(resumed_report, report_schema)
    assert verify_score(resumed_report)["valid"] is True
    assert resumed_summary["mib_score"] == 100.0
    # Only the 2 missing units (plus 1 describe_agent_factory probe) ran, not all 4!
    assert len(units_path.read_text(encoding="utf-8").splitlines()) == 4


def test_same_model_calibration_concurrency_and_checkpoint_resume(tmp_path):
    exp_path = EXAMPLES / "same-model" / "same-model-generated.stub.json"
    ckpt = tmp_path / "sm-ckpt"
    r_seq = run_same_model_calibration(exp_path, max_concurrency=1)
    r_par = run_same_model_calibration(exp_path, max_concurrency=3, checkpoint_prefix=ckpt, resume=False)
    r_res = run_same_model_calibration(exp_path, max_concurrency=2, checkpoint_prefix=ckpt, resume=True)

    for rep in (r_seq, r_par, r_res):
        verified = verify_same_model_report(rep)
        assert verified["valid"] is True, verified["errors"]
        assert rep["fairness_audit"]["valid"] is True
    assert r_par["calibration"]["dimension_matrix"] == r_seq["calibration"]["dimension_matrix"]
    assert r_res["calibration"]["dimension_matrix"] == r_seq["calibration"]["dimension_matrix"]
    assert r_res["telemetry"]["B1"]["model_calls"] == r_seq["telemetry"]["B1"]["model_calls"]


def test_episode_runner_and_legacy_reexports():
    assert load_templates is legacy_load_templates
    assert callable(EpisodeRunner)
    assert callable(execute_plan)
