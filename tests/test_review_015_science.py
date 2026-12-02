"""Tests for Step 4 scientific & measurement upgrades (v0.15.0):
- Stratified paired permutation & hierarchical Beta-Binomial dependence gates
- o200k_base unified tokenizer budget
- interference_words migration (backward-compatible with interference_tokens)
- Provider cache/reasoning token breakdown in MIBReport efficiency
"""
from __future__ import annotations

import copy
import json
import random

import jsonschema
import pytest

from mib_runner.agents import GrammarOnlyAgent, NoMemoryAgent, RecoverOnlyAgent, StructuredMemoryAgent
from mib_runner.benchmark import build_pack_report, efficiency_summary, run_generated_pack
from mib_runner.dependence import CFE_METRIC, joint_dependence
from mib_runner.generate import generate_instance
from mib_runner.model_clients import ModelCompletion
from mib_runner.report import validate_report, verify_score
from mib_runner.same_model_agent import InvocationRecorder, SameModelAgent, bounded_memory_lines
from mib_runner.tokenizer import count_tokens, tokenizer_identity, truncate_to_tokens
from mib_runner.types import Observation
from paths import EXAMPLES, PROFILES, REPORT_SCHEMA_PATH, SCENARIO_SCHEMA_PATH, SCHEMAS


def _synthetic_instances(rng: random.Random, *, dims: list[str], n_seeds: int, p_twin_by_dim: dict[str, float], p_full: float = 0.0):
    instances = []
    for dim in dims:
        p_t = p_twin_by_dim[dim]
        for s in range(n_seeds):
            ft = int(rng.random() < p_t)
            ff = int(rng.random() < p_full)
            instances.append({
                "scenario_instance_id": f"{dim}:{s}",
                "template_id": f"tpl.{dim}",
                "instance_seed": s,
                "rung": 1,
                "joint_dependence_evidence": [{
                    "dimension": dim,
                    "total_n": 1,
                    "valid_n": 1,
                    "successes": ft,
                    "joint_score": float(ft),
                    "twin_follow_n": ft,
                    "full_follow_n": ff,
                    "content_following_effect": float(ft - ff),
                }],
            })
    return instances


def test_small_sample_power_and_null_control_for_upgraded_dependence_gates():
    dims = [
        "retention_retrieval",
        "temporal_memory",
        "epistemic_memory",
        "procedural_memory",
        "prospective_self_memory",
        "selective_forgetting",
    ]
    base_profile = {
        "dimensions": {d: {"weight": 1.0 / len(dims)} for d in dims},
        "memory_dependence": {
            "metric": CFE_METRIC,
            "floor": 0.2,
            "min_instances": 5,
            "min_coverage": 1.0,
            "confidence_level": 0.95,
            "bootstrap_resamples": 400,
        },
    }
    perm_profile = copy.deepcopy(base_profile)
    perm_profile["memory_dependence"].update(
        inference_method="stratified_paired_permutation",
        gate_scope="pooled_with_positive_dimensions",
    )
    beta_profile = copy.deepcopy(base_profile)
    beta_profile["memory_dependence"].update(
        inference_method="hierarchical_beta_binomial",
        gate_scope="pooled_with_positive_dimensions",
    )

    rng = random.Random(20260923)
    trials = 60
    passes_legacy = 0
    passes_perm = 0
    passes_beta = 0
    for _ in range(trials):
        insts = _synthetic_instances(rng, dims=dims, n_seeds=5, p_twin_by_dim={d: 0.70 for d in dims}, p_full=0.0)
        passes_legacy += int(joint_dependence(insts, base_profile, field=CFE_METRIC, metric=CFE_METRIC)["eligible"] is True)
        passes_perm += int(joint_dependence(insts, perm_profile, field=CFE_METRIC, metric=CFE_METRIC)["eligible"] is True)
        passes_beta += int(joint_dependence(insts, beta_profile, field=CFE_METRIC, metric=CFE_METRIC)["eligible"] is True)

    # Upgraded pooled inference dramatically boosts real 70% follower pass rate at N=5.
    assert passes_perm / trials >= 0.85, f"perm pass rate too low: {passes_perm}/{trials}"
    assert passes_beta / trials >= 0.85, f"beta pass rate too low: {passes_beta}/{trials}"
    assert passes_perm > passes_legacy

    # Null control: random/pool-guessing (p_twin == p_full == 0.25) must stay <= 5% false positives.
    fp_perm = 0
    fp_beta = 0
    for _ in range(trials):
        null_insts = _synthetic_instances(rng, dims=dims, n_seeds=5, p_twin_by_dim={d: 0.25 for d in dims}, p_full=0.25)
        fp_perm += int(joint_dependence(null_insts, perm_profile, field=CFE_METRIC, metric=CFE_METRIC)["eligible"] is True)
        fp_beta += int(joint_dependence(null_insts, beta_profile, field=CFE_METRIC, metric=CFE_METRIC)["eligible"] is True)
    assert fp_perm / trials <= 0.05
    assert fp_beta / trials <= 0.05

    # Missing-dimension guard: 100% on 5 dims, 0% on 1 dim MUST fail!
    missing_dim_insts = _synthetic_instances(
        rng, dims=dims, n_seeds=5,
        p_twin_by_dim={d: (0.0 if d == "selective_forgetting" else 1.0) for d in dims},
        p_full=0.0,
    )
    assert joint_dependence(missing_dim_insts, perm_profile, field=CFE_METRIC, metric=CFE_METRIC)["eligible"] is False
    assert joint_dependence(missing_dim_insts, beta_profile, field=CFE_METRIC, metric=CFE_METRIC)["eligible"] is False

    # Perfect 5/5 under hierarchical_beta_binomial MUST NOT collapse to degenerate [1.0, 1.0].
    perfect_insts = _synthetic_instances(rng, dims=dims, n_seeds=5, p_twin_by_dim={d: 1.0 for d in dims}, p_full=0.0)
    beta_res = joint_dependence(perfect_insts, beta_profile, field=CFE_METRIC, metric=CFE_METRIC)
    assert beta_res["eligible"] is True
    assert beta_res["pooled"]["ci"]["degenerate"] is False
    assert beta_res["pooled"]["ci"]["lower"] < beta_res["pooled"]["ci"]["upper"] < 1.0


def test_pool_draws_each_independent_instance_once():
    profile = {"dimensions": {"x": {"weight": 0.5}, "y": {"weight": 0.5}},
               "memory_dependence": {"floor": 0.2, "min_instances": 1, "bootstrap_resamples": 20,
                                     "gate_scope": "pooled_with_positive_dimensions",
                                     "inference_method": "stratified_paired_permutation"}}
    rows = _synthetic_instances(random.Random(0), dims=["x"], n_seeds=3, p_twin_by_dim={"x": 1})
    for row in rows:
        row["joint_dependence_evidence"].append({**row["joint_dependence_evidence"][0], "dimension": "y"})
    pooled = joint_dependence(rows, profile, field=CFE_METRIC, metric=CFE_METRIC)["pooled"]
    assert pooled["independent_instances"] == pooled["eligible_instances"] == 3
    assert pooled["p_value"] == 1 / 8
    assert pooled["eligible"] is False


def test_token_only_b1_pressure_and_reference_follow_the_locked_discourse(tmp_path):
    from mib_runner.materialize import materialize
    from mib_runner.same_model_calibration import (load_experiment, load_experiment_templates, memory_pressure,
                                                  require_memory_pressure, run_same_model_calibration, verify_same_model_report)
    cfg, paths = load_experiment(EXAMPLES / "same-model/same-model-generated.stub.json")
    profile = json.loads(paths["profile"].read_text())
    profile.update(programs=[{"id": "mib.temporal.v1"}], ladder=[0], canonical_rung=0,
                   dimensions={"temporal_memory": {"weight": 1}})
    profile["measurement_regime"]["discourse_mode"] = "meeting_notes"
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(profile))
    paths["profile"] = path
    templates = load_experiment_templates(paths)
    direct = generate_instance("mib.temporal.v1", 101, ladder=[0], discourse_mode="meeting_notes")
    assert materialize(templates[0], 101)["timeline"] == direct["timeline"]
    jsonschema.Draft202012Validator(json.loads(SCENARIO_SCHEMA_PATH.read_text())).validate(templates[0])
    cfg.update({k: str(paths[k]) for k in ("pack", "profile", "scenario_schema")})
    cfg["agent"].update({k: str(paths[k]) for k in ("system_prompt", "reasoning_policy")})
    cfg["agent"]["memory_token_limits"] = {"B1": 100000}
    cfg["calibration"]["purpose"] = "full"
    with pytest.raises(ValueError, match="budget does not bind"):
        require_memory_pressure(cfg, memory_pressure(cfg, templates))
    cfg["agent"]["memory_token_limits"]["B1"] = 10
    cfg["calibration"]["additional_baselines"] = {"unbounded_reference": True}
    cfg["calibration"]["purpose"] = "smoke"
    exp = tmp_path / "exp.json"
    exp.write_text(json.dumps(cfg))
    report = run_same_model_calibration(exp)
    lock = report["experiment"]["experiment_lock"]
    assert lock["conditions"]["B1"]["memory_policy"] == "most_recent_visible_history_within_budget"
    assert lock["tokenizer_identity"] == tokenizer_identity()
    assert report["telemetry"]["B1"]["memory_truncations"] > 0
    assert report["additional_baselines"]["unbounded_reference"]["enters_release_gate"]
    assert verify_same_model_report(report)["valid"]


def test_frozen_candidate_profile_validates_and_end_to_end_dependence_report():
    profile_schema = json.loads((SCHEMAS / "mib-profile.schema.json").read_text())
    frozen_profile = json.loads((PROFILES / "MIB-Core-0.2-Frozen-Candidate.json").read_text())
    jsonschema.Draft202012Validator(profile_schema).validate(frozen_profile)
    assert frozen_profile["official"] is False
    assert len(frozen_profile["instance_seeds"]) == 12
    assert frozen_profile["memory_dependence"]["inference_method"] == "stratified_paired_permutation"
    assert frozen_profile["memory_dependence"]["gate_scope"] == "pooled_with_positive_dimensions"

    # End-to-end mini run with both new inference methods validates against report schema and verify_score.
    mini = copy.deepcopy(frozen_profile)
    mini["programs"] = [{"id": "mib.recall.v1"}, {"id": "mib.temporal.v1"}]
    mini["dimensions"] = {"retention_retrieval": {"weight": 0.5}, "temporal_memory": {"weight": 0.5}}
    mini["instance_seeds"] = [101, 202, 303]
    mini["ladder"] = [0]
    mini["canonical_rung"] = 0
    mini["memory_dependence"]["min_instances"] = 3
    mini["memory_dependence"]["bootstrap_resamples"] = 200
    mini["statistics"]["bootstrap_resamples"] = 0

    scenario_schema = json.loads(SCENARIO_SCHEMA_PATH.read_text())
    report_schema = json.loads(REPORT_SCHEMA_PATH.read_text())

    for method in ("stratified_paired_permutation", "hierarchical_beta_binomial"):
        prof = copy.deepcopy(mini)
        prof["memory_dependence"]["inference_method"] = method
        report, _ = run_generated_pack(profile=prof, schema=scenario_schema, agent_factory=StructuredMemoryAgent, bootstrap_resamples=0)
        validate_report(report, report_schema)
        assert verify_score(report)["valid"] is True
        assert report["memory_dependence"]["eligible"] is True
        assert report["memory_dependence"]["inference_method"] == method

        # Zero-memory agents remain strictly at floor 0 and ineligible.
        for zero_cls in (NoMemoryAgent, GrammarOnlyAgent, RecoverOnlyAgent):
            zrep, _ = run_generated_pack(profile=prof, schema=scenario_schema, agent_factory=zero_cls, bootstrap_resamples=0)
            assert zrep["memory_dependence"]["eligible"] is False
            assert zrep["aggregates"]["mib_score"]["final_score"] == 0.0


def test_o200k_tokenizer_and_same_model_token_budget():
    ident = tokenizer_identity("o200k_base")
    assert ident["encoding"] == "o200k_base"
    assert isinstance(ident["exact_o200k_base"], bool)

    en = "The deployment timezone for Project Aurora is UTC+1."
    zh = "项目极光的部署时区是东一区。"
    js = json.dumps({"entity": "Aurora", "attribute": "timezone", "value": "UTC+1", "status": "known"})
    assert count_tokens(en) > 0
    assert count_tokens(zh) > 0
    assert count_tokens(js) > 0

    trunc, was_trunc = truncate_to_tokens(" ".join(["memory"] * 50), 10)
    assert was_trunc is True
    assert count_tokens(trunc) <= 10

    # bounded_memory_lines strictly enforces limit_tokens on final rendered context.
    items = [f"Record {i}: deployment code is ALPHA-{i} with additional metadata notes." for i in range(10)]
    rendered, truncated, indices = bounded_memory_lines(items, limit_chars=None, limit_tokens=30)
    assert truncated is True
    assert len(indices) < len(items)
    assert count_tokens(rendered) <= 30

    # SameModelAgent enforces max_memory_tokens and records memory_tokens_selected_total.
    class EchoModel:
        def identity(self):
            return {"client": "echo", "model_id": "echo-1"}

        def complete(self, *, messages, parameters, request_id):
            return ModelCompletion(json.dumps({"type": "message", "content": "ok"}))

        def close(self):
            pass

    rec = InvocationRecorder()
    agent = SameModelAgent(
        condition="B1",
        model_client=EchoModel(),
        system_prompt="sys",
        reasoning_policy="reason",
        model_parameters={"temperature": 0},
        recorder=rec,
        memory_config={"max_memory_tokens": 40, "budget_tokenizer": "o200k_base"},
    )
    agent.reset(run_id="r", seed=1, virtual_time=None)
    for i in range(15):
        agent.observe(
            run_id="r",
            request_id=f"o{i}",
            observation=Observation(f"o{i}", "user_message", content=f"Fact {i}: The project endpoint token is CODE-{i}."),
        )
    agent.respond(run_id="r", request_id="q", interaction_id="i", input_data={"content": "status?"}, virtual_time=None)
    summary = rec.summary()
    assert summary["memory_truncations"] >= 1
    assert summary["memory_tokens_selected_total"] <= 40


def test_interference_words_migration_and_report_token_breakdown():
    inst = generate_instance("mib.recall.v1", 101, rung=1, ladder=[0, 20])
    meta = inst["instantiation"]
    assert meta["interference_words"] == meta["interference_tokens"] > 0
    validate_scenario_schema = json.loads(SCENARIO_SCHEMA_PATH.read_text())
    jsonschema.Draft202012Validator(validate_scenario_schema).validate(inst)

    # efficiency_summary surfaces separated cache/reasoning token breakdown when reported.
    fake_runs = [
        {
            "run_id": "r1",
            "probe_results": [{"latency_ms": 12.0}],
            "adapter_contract": {"operations": []},
            "usage": {
                "input_tokens": 200,
                "uncached_input_tokens": 80,
                "cached_input_tokens": 120,
                "output_tokens": 50,
                "reasoning_tokens": 30,
                "visible_output_tokens": 20,
            },
        }
    ]
    eff = efficiency_summary(fake_runs)
    assert eff["uncached_input_tokens"] == 80
    assert eff["cached_input_tokens"] == 120
    assert eff["reasoning_tokens"] == 30
    assert eff["visible_output_tokens"] == 20
    assert eff["token_breakdown"]["cached_input_tokens"] == 120
    partial = efficiency_summary([*fake_runs, {"run_id": "unreported"}])
    assert partial["token_breakdown"]["cached_input_tokens"] is None
    assert "cached_input_tokens" not in partial
    assert partial["participant_reported"]["known_usage_subtotals"]["cached_input_tokens"] == 120


# ---------------------------------------------------------------------------
# Step 5: Private surface_bank coverage & Controlled Discourse Realizer
# ---------------------------------------------------------------------------


def test_private_surface_bank_covers_commitments_self_rules_and_workflows():
    from mib_runner.generate.surface import validate_bank

    # Invalid banks omitting required identifiers must be rejected.
    with pytest.raises(ValueError):
        validate_bank({"commitments": {"create": ["Remind someone later."]}})
    with pytest.raises(ValueError):
        validate_bank({"commitments": {"create": ["Remind Nora about {topic}."]}})
    with pytest.raises(ValueError):
        validate_bank({"self_rules": {"standing": ["{allowed} but never {forbidden} on {weekday}"]}})
    with pytest.raises(ValueError):
        validate_bank({"self_rules": {"standing": ["Only do {allowed}."]}})
    with pytest.raises(ValueError):
        validate_bank({"workflow_briefs": {"goal": ["Process {item} now."]}})

    bank = {
        "commitments": {
            "create": ["Ping me about {topic} the moment {trigger_name} appears."],
            "cancel": ["Drop the alert for {trigger_name} regarding {topic}."],
            "keep": ["Retain the alert for {trigger_name} regarding {topic}."],
            "trigger": ["Presence update: {trigger_name} entered the channel."],
            "near_trigger": ["Status ping: {trigger_name} scheduled a {thing} on {weekday}."],
        },
        "self_rules": {
            "standing": ["Policy mandate: permitted={allowed}; strictly barred={forbidden}."],
            "maintenance_goal": ["Execute authorized maintenance tasks and escalate barred steps."],
        },
        "workflow_briefs": {
            "family": ["Guide: infer and reuse the stable procedure per family from tool feedback."],
            "series": ["Guide: infer and reuse the stable procedure per series from tool feedback."],
            "revision": ["Notice: {family} switched to a new sequence."],
            "feature": ["Guide: infer per-flag operations from feedback across families."],
            "goal": ["Run workflow.submit for {item} (family {family})."],
            "goal_series": ["Run workflow.submit for {item} (family {family}, series {series})."],
            "goal_reverse": ["Run workflow.submit in reverse for {item} (family {family})."],
        },
    }
    validate_bank(bank)
    scenario_schema = json.loads(SCENARIO_SCHEMA_PATH.read_text())

    for pid in ("mib.prospective.v1", "mib.experience.v1", "mib.skill.v1", "mib.feature_policy.v1", "mib.commitment_lifecycle.v1"):
        base = generate_instance(pid, 101, rung=0)
        priv = generate_instance(pid, 101, rung=0, surface_bank=bank)
        jsonschema.Draft202012Validator(scenario_schema).validate(priv)
        # Oracles stay 100% invariant under surface_bank change.
        assert [p["oracle"] for p in base["probes"]] == [p["oracle"] for p in priv["probes"]]
        # Surface text actually changed to the private wording.
        base_texts = [e.get("content") for e in base["timeline"] if e.get("content")]
        priv_texts = [e.get("content") for e in priv["timeline"] if e.get("content")]
        assert base_texts != priv_texts


def test_discourse_realizer_coreference_and_meeting_notes_preserve_oracles_and_twins():
    from mib_runner.runner import run_condition

    scenario_schema = json.loads(SCENARIO_SCHEMA_PATH.read_text())
    for mode in ("coreference", "meeting_notes"):
        s_base = generate_instance("mib.temporal.v1", 101, rung=0)
        s_disc = generate_instance("mib.temporal.v1", 101, rung=0, discourse_mode=mode)
        s_disc_2 = generate_instance("mib.temporal.v1", 101, rung=0, discourse_mode=mode)
        assert s_disc == s_disc_2  # strictly deterministic
        jsonschema.Draft202012Validator(scenario_schema).validate(s_disc)
        assert s_disc["instantiation"]["discourse_mode"] == mode
        # WorldModel and Oracles are 100% invariant across discourse modes.
        assert [p["oracle"] for p in s_base["probes"]] == [p["oracle"] for p in s_disc["probes"]]
        # Counterfactual swap patches carry no leaked internal markers.
        for ab in s_disc["ablations"]:
            for patch in (ab.get("counterfactual") or {}).get("events", {}).values():
                assert "_mib_cf_value" not in patch

    # Coreference mode actually introduces pronominal cross-sentence updates
    # that defeat naive single-sentence regex extraction!
    s_coref = generate_instance("mib.temporal.v1", 101, rung=0, discourse_mode="coreference")
    past_texts = [e["content"] for e in s_coref["timeline"] if e.get("stage") == "past" and e.get("content")]
    assert any(("that" in t.casefold() or "it " in t.casefold()) for t in past_texts)

    run_base = run_condition(scenario=generate_instance("mib.temporal.v1", 101, rung=0), agent=StructuredMemoryAgent())
    run_coref = run_condition(scenario=s_coref, agent=StructuredMemoryAgent())
    assert run_base["scenario_score"] == 1.0
    assert run_coref["scenario_score"] < 1.0
