"""Evaluator-owned fixed-business-agent comparison over runtime memory backends.

This does not admit a backend to the official benchmark or replace the B0–B3
empirical calibration. Each arm retains a standard, independently verifiable
MIBReport; the outer report binds the shared business harness and backend costs.
"""
from __future__ import annotations

import argparse
import copy
import json
import hashlib
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import __version__
from .adapter_contract import CONTRACT_VERSION, digest
from .benchmark import build_pack_report, intervention_schedule, session_isolation_policy
from .checkpoint import CheckpointStore, execute_units
from .episode import materialize_episode_plan
from .scoring import instance_key
from .memory_backend import (
    HttpMemoryBackend,
    NullMemoryBackend,
    PROTOCOL_V2,
    V1_OPERATIONS,
    V2_OPERATIONS,
    check_backend_descriptor,
    validate_retrieval,
)
from .model_clients import DeterministicStubModelClient, TOKEN_BREAKDOWN_FIELDS, build_model_client
from .report import validate_report, verify_score
from .runner import run_scenario
from .tokenizer import DEFAULT_TOKENIZER, tokenizer_identity
from .same_model_agent import InvocationRecorder, SameModelAgent, load_prompt
from .same_model_calibration import (build_experiment_lock, load_experiment, load_experiment_templates,
                                     _preflight_statelessness)
from .validation import load_json, validate_scenario

REPORT_VERSION = "0.2.1"
CONDITIONS = ("B0", "candidate")


def backend_factory(spec):
    allowed = {"base_url", "timeout_seconds", "api_key_env", "allow_remote_http", "protocol_version"}
    if set(spec) - allowed:
        raise ValueError(f"unknown memory_backend fields: {sorted(set(spec) - allowed)}")
    return lambda: HttpMemoryBackend(**spec)


def backend_episode_plan(cfg, paths):
    profile = load_json(paths["profile"])
    return materialize_episode_plan(profile, list((cfg.get("execution") or {}).get("instance_seeds", [101])),
        static_templates=load_experiment_templates(paths) if not profile.get("programs") else None)


def build_backend_lock(cfg, paths, descriptor, *, episode_plan=None):
    check_backend_descriptor(descriptor)
    lock = build_experiment_lock(cfg, paths)
    lock.pop("digest")
    lock.update(kind="MIBMemoryBackendExperimentLock", version=REPORT_VERSION,
                adapter_contract_version=CONTRACT_VERSION,
                backend_protocol=descriptor["protocol"], backend_descriptor=descriptor)
    lock["conditions"] = {"B0": {"memory_backend": "NullMemoryBackend"},
                          "candidate": {"memory_backend": "HTTP", "descriptor_digest": digest(descriptor)}}
    lock["model"]["seed_base"] = cfg["model"].get("seed_base", "mib-backend-0.1")
    lock["memory_runtime"] = copy.deepcopy(cfg["agent"])
    lock["execution"] = copy.deepcopy(cfg.get("execution", {}))
    templates, instances = episode_plan if episode_plan is not None else backend_episode_plan(cfg, paths)
    lock["templates_digest"] = digest(templates)
    lock["episode_plan"] = [instance_key(s) for s in instances]
    lock["backend_transport"] = copy.deepcopy(cfg["memory_backend"])
    # Backend transport has only an environment-variable name, never a token.
    lock["allowed_condition_differences"] = ["memory_backend", "memory_context", "backend_internal_work_and_cost"]
    lock["condition_order_policy"] = "two_arm_alternating_by_instance_repetition_v1"
    lock["digest"] = digest(lock)
    return lock


def fairness_from_evidence(lock, calls, reports, preflight):
    parameters = lock["model"].get("parameters", {})
    checks = {"statelessness_preflight": preflight.get("passed") is True
                  and isinstance(preflight.get("first_a_digest"), str)
                  and preflight.get("first_a_digest") == preflight.get("second_a_digest")
                  and not preflight.get("error"),
              "deterministic_or_seeded_decoding": float(parameters.get("temperature", 0)) == 0
                  or "seed" in parameters or lock["model"].get("seed_policy") == "paired_per_call"}
    for key, expected in [("system_prompt_sha", lock["system_prompt_sha256"]),
                          ("reasoning_policy_sha", lock["reasoning_policy_sha256"])]:
        checks[key] = bool(all(calls.values())) and all(r.get(key) == expected for rows in calls.values() for r in rows)
    for key, expected in [("model_identity", lock.get("business_model_identity")),
                          ("decoding_fingerprint", lock.get("decoding_fingerprint")),
                          ("seed_policy", lock["model"].get("seed_policy"))]:
        checks[key] = bool(all(calls.values())) and all(r.get(key) == expected for rows in calls.values() for r in rows)
    checks["condition_label_hidden"] = all(not r.get("condition_label_visible") for rows in calls.values() for r in rows)
    checks["model_execution_clean"] = all(
        not (r.get("terminal_error") is True or (r.get("error") and r.get("recovered") is not True))
        for rows in calls.values() for r in rows
    )
    keyed = {}
    for arm, report in reports.items():
        keyed[arm] = {(r["scenario_instance_id"], r["repetition"], r["condition"], r.get("ablation_id")):
            (r.get("agent_seed"), r.get("validity", {}).get("instance_spec_digest"))
            for r in report["results"]["runs"]}
    checks["paired_program_and_seed"] = keyed.get("B0") == keyed.get("candidate") and bool(keyed.get("B0"))
    checks["lifecycle_valid"] = all(r.get("validity", {}).get("runner_valid") is True
        for report in reports.values() for r in report["results"]["runs"])
    return {"valid": all(checks.values()), "checks": checks,
            "scope": "fixed evaluator business agent/model/prompt/tools/sampling/budgets; backend internal models/work may differ"}


def _episode_costs(operations, backend_ids):
    """Cumulative receipts restart at each backend reset."""
    last = {op.get("run_id"): op["costs"] for op in operations
            if op.get("cost_scope") == "cumulative_run" and isinstance(op.get("costs"), dict)}
    if len(backend_ids) <= 1:
        return last.get(backend_ids[0]) if backend_ids else None
    if any(rid not in last for rid in backend_ids):
        return None
    parts = [last[rid] for rid in backend_ids]
    if any(not isinstance(part.get("receipts"), list) or not isinstance(part.get("unreported_stages"), list)
           or type(part.get("accounting_complete")) is not bool for part in parts):
        return None
    return {
        "receipts": [receipt for part in parts for receipt in part["receipts"]],
        "unreported_stages": [stage for part in parts for stage in part["unreported_stages"]],
        "accounting_complete": all(part["accounting_complete"] for part in parts),
    }


def _business_usage(calls):
    fields = {**{k: k for k in TOKEN_BREAKDOWN_FIELDS},
              "input_tokens": "model_input_tokens", "output_tokens": "model_output_tokens"}
    usage = [c.get("usage") or {} for c in calls]
    return {name: sum(u[key] for u in usage) for key, name in fields.items()
            if usage and all(type(u.get(key)) is int for u in usage)}


def verify_backend_report(report):
    errors = []
    if report.get("kind") != "MIBMemoryBackendReport" or report.get("report_version") not in {"0.1.0", "0.2.0", REPORT_VERSION}:
        return {"valid": False, "errors": ["unsupported memory backend report version"]}
    lock = report.get("experiment_lock", {})
    if "tokenizer_identity" in lock and lock["tokenizer_identity"] != tokenizer_identity(lock["memory_runtime"].get("budget_tokenizer", DEFAULT_TOKENIZER)):
        errors.append("tokenizer implementation differs from the experiment lock")
    if lock.get("digest") != digest({k: v for k, v in lock.items() if k != "digest"}):
        errors.append("experiment lock digest mismatch")
    if lock.get("adapter_contract_version") != CONTRACT_VERSION or set(lock.get("conditions", {})) != set(CONDITIONS):
        errors.append("experiment lock contract/conditions mismatch")
    if report.get("evidence_digest") != digest({"calls": report.get("business_calls"), "backends": report.get("backend_runs")}):
        errors.append("runtime evidence digest mismatch")
    reports = report.get("reports", {})
    if set(reports) != set(CONDITIONS):
        errors.append("both backend arms are required")
    for arm, child in reports.items():
        result = verify_score(child)
        errors.extend(f"{arm}: {e}" for e in result["errors"])
        if child.get("benchmark", {}).get("track") != "memory_system":
            errors.append(f"{arm}: wrong Track A declaration")
    expected = fairness_from_evidence(lock, report.get("business_calls", {}), reports, report.get("preflight", {}))
    if report.get("fairness_audit") != expected:
        errors.append("fairness audit disagrees with runtime evidence")
    schedule = report.get("schedule", [])
    modern = report.get("report_version") != "0.1.0"
    if modern:
        units = [(s.get("scenario_instance_id"), s.get("repetition")) for s in schedule]
        planned_units = [(iid, rep) for iid in lock.get("episode_plan", [])
                         for rep in range(int(lock.get("execution", {}).get("repetitions", 1)))]
        expected_units = set(planned_units)
        if units != planned_units:
            errors.append("condition schedule differs from the order of the frozen episode plan")
        for arm, child in reports.items():
            full = [r for r in child.get("results", {}).get("runs", []) if r["condition"] == "full"]
            if [(r["scenario_instance_id"], r["repetition"]) for r in full] != planned_units:
                errors.append(f"{arm}: incomplete frozen episode plan")
            if any(s.get("template_id") != r.get("template_id") or
                   (r.get("instance_seed") is not None and s.get("seed") != r["instance_seed"])
                   for s, r in zip(schedule, full)):
                errors.append(f"{arm}: scheduled Template/seed differs from executed full condition")
    else:
        units = [(s.get("template_id"), str(s.get("seed")), s.get("repetition")) for s in schedule]
        expected_units = {(r["template_id"], str(r.get("instance_seed")), r["repetition"])
            for r in reports.get("B0", {}).get("results", {}).get("runs", []) if r.get("condition") == "full"}
    if len(units) != len(set(units)) or set(units) != expected_units or any(
        s.get("order") != list(CONDITIONS if i % 2 == 0 else tuple(reversed(CONDITIONS))) for i, s in enumerate(schedule)):
        errors.append("condition schedule differs from paired alternating execution policy")
    if report.get("total_cost") is not None or report.get("accounting_complete") is not False:
        errors.append("total cost must remain unknown while provider retries/pricing are unmeasured")
    if set(report.get("backend_runs", {})) != set(CONDITIONS) or set(report.get("business_calls", {})) != set(CONDITIONS):
        errors.append("backend and business evidence must cover both conditions")
    for arm, runs in report.get("backend_runs", {}).items():
        expected_ids = {r["run_id"] for r in reports.get(arm, {}).get("results", {}).get("runs", [])}
        if len(runs) != len(expected_ids) or {r.get("agent_run_id") for r in runs} != expected_ids:
            errors.append(f"{arm}: backend run coverage mismatch")
        ids = [rid for r in runs for rid in r.get("backend_run_ids", [r.get("backend_run_id")]) if rid is not None]
        if len(ids) != len(set(ids)):
            errors.append(f"{arm}: backend run id reused")
        child_runs = {r["run_id"]: r for r in reports.get(arm, {}).get("results", {}).get("runs", [])}
        calls_by_run = defaultdict(list)
        for call in report.get("business_calls", {}).get(arm, []):
            if "agent_run_id" in call:
                calls_by_run[call["agent_run_id"]].append(call)
        if calls_by_run.keys() - expected_ids:
            errors.append(f"{arm}: business calls reference an unknown agent run")
        for run in runs:
            operations = run.get("operations", [])
            child = child_runs.get(run.get("agent_run_id"), {})
            if "usage" in child or calls_by_run:
                if child.get("usage", {}) != _business_usage(calls_by_run.get(run.get("agent_run_id"), [])):
                    errors.append(f"{arm}: business token usage differs from call receipts")
            failed = any(op.get("outcome") == "failure" for op in operations)
            if failed and child.get("validity", {}).get("runner_valid") is not False:
                errors.append(f"{arm}: failed backend operation must invalidate agent run")
            if run.get("cost_scope") != "cumulative_run":
                errors.append(f"{arm}: unsupported backend cost scope")
            if child.get("validity", {}).get("runner_valid") is True and (not operations or operations[0].get("operation") != "reset" or operations[-1].get("operation") != "close"):
                errors.append(f"{arm}: successful run requires reset through close lifecycle evidence")
            is_v2 = lock.get("backend_protocol") == PROTOCOL_V2
            allowed_ops = V2_OPERATIONS if is_v2 else V1_OPERATIONS
            backend_ids = run.get("backend_run_ids", [run["backend_run_id"]] if run.get("backend_run_id") else [])
            valid_backend_run_ids = set(backend_ids)
            if child.get("validity", {}).get("runner_valid") is True:
                session = child.get("session_isolation", {})
                n = 1 + (session.get("boundaries", 0) if session.get("mode") == "persisted_state" else 0)
                if (len(backend_ids) != n or backend_ids[:1] != [run.get("backend_run_id")]
                    or [op.get("run_id") for op in operations if op.get("operation") == "reset"] != backend_ids
                    or [op.get("run_id") for op in operations if op.get("operation") == "close"] != backend_ids
                    or [op.get("run_id") for op in operations if op.get("operation") == "restore"] != backend_ids[1:]):
                    errors.append(f"{arm}: backend session lifecycle mismatch")
            for op in operations:
                operation = op.get("operation")
                if operation not in allowed_ops or op.get("outcome") not in {"success", "failure"}:
                    errors.append(f"{arm}: invalid backend operation evidence")
                if op.get("run_id") not in valid_backend_run_ids:
                    errors.append(f"{arm}: backend operation run correlation mismatch")
                if op.get("outcome") == "success":
                    if not isinstance(op.get("costs"), dict):
                        errors.append(f"{arm}: missing cumulative cost receipt")
                    if operation in {"reset", "observe", "maintain", "session_boundary", "restore"} and op.get("accepted") is not True:
                        errors.append(f"{arm}: missing terminal acknowledgement")
                    if operation == "close" and op.get("closed") is not True:
                        errors.append(f"{arm}: missing close acknowledgement")
                    if operation in {"retrieve", "expand"} and arm == "candidate":
                        retrieval = op.get("retrieval", {})
                        try:
                            limit = int(lock["memory_runtime"].get("max_memory_chars", 32768))
                            requested_limit = max(1, limit - 4) if modern else limit
                            tok_limit = lock["memory_runtime"].get("max_memory_tokens")
                            requested_tok = max(1, int(tok_limit) - 3) if tok_limit is not None else None
                            tokenizer = str(lock["memory_runtime"].get("budget_tokenizer", "o200k_base"))
                            wire_tokens = is_v2 and lock["backend_descriptor"]["capabilities"].get("token_budget") is True
                            validate_retrieval(retrieval, requested_limit, limit_tokens=requested_tok if wire_tokens else None, tokenizer=tokenizer)
                            if retrieval.get("limit_chars") != requested_limit:
                                raise ValueError("memory budget mismatch")
                            if requested_tok is not None and wire_tokens and (retrieval.get("limit_tokens") != requested_tok or retrieval.get("tokenizer") != tokenizer):
                                raise ValueError("memory token budget mismatch")
                        except Exception:
                            errors.append(f"{arm}: invalid retrieval/budget evidence")
                costs = op.get("costs")
                if costs is not None:
                    if op.get("cost_scope") != "cumulative_run":
                        errors.append(f"{arm}: cost snapshot lacks cumulative_run scope")
                    if not isinstance(costs, dict) or type(costs.get("accounting_complete")) is not bool or not isinstance(costs.get("receipts"), list) or not isinstance(costs.get("unreported_stages"), list):
                        errors.append(f"{arm}: invalid CostSummary")
            cost_ids = backend_ids if report.get("report_version") == REPORT_VERSION else backend_ids[-1:]
            if run.get("costs") != _episode_costs(operations, cost_ids):
                errors.append(f"{arm}: cumulative costs must use the last snapshot of each backend session once")
    return {"valid": not errors, "verification_level": "backend_contract_and_full_child_scores", "errors": errors}


def run_backend_benchmark(
    experiment_path,
    *,
    model_client=None,
    candidate_factory=None,
    max_concurrency: int = 1,
    checkpoint_prefix: str | Path | None = None,
    resume: bool = False,
):
    if resume and checkpoint_prefix is None:
        raise ValueError("--resume requires --checkpoint")
    cfg, paths = load_experiment(experiment_path)
    agent_cfg = cfg["agent"]
    unsupported = set(agent_cfg) - {
        "system_prompt", "reasoning_policy", "max_memory_chars", "max_memory_tokens",
        "budget_tokenizer", "structured_output_mode", "parse_retries",
        "observe_decisions", "observe_decision_types", "maintenance_decisions",
        "attention_gated_observe", "memory_tools_max_hops",
    }
    if unsupported:
        raise ValueError(f"backend comparison requires a common budget, unsupported agent fields: {sorted(unsupported)}")
    if int(agent_cfg.get("max_memory_chars", 32768)) <= 0:
        raise ValueError("max_memory_chars must be positive")
    if agent_cfg.get("max_memory_tokens") is not None and int(agent_cfg["max_memory_tokens"]) <= 0:
        raise ValueError("max_memory_tokens must be positive")
    profile = load_json(paths["profile"])
    iso_policy = session_isolation_policy(profile)
    settings = cfg.get("execution") or {}
    repetitions = int(settings.get("repetitions", 1))
    if repetitions < 1:
        raise ValueError("at least one repetition is required")
    templates, planned_instances = backend_episode_plan(cfg, paths)
    factory = candidate_factory or backend_factory(cfg["memory_backend"])
    descriptor = check_backend_descriptor(factory().describe())
    def null_backend():
        return NullMemoryBackend(protocol_version=descriptor["protocol"], capabilities=descriptor["capabilities"])
    if iso_policy == "persisted_state":
        if descriptor["protocol"] != PROTOCOL_V2 or (descriptor.get("capabilities") or {}).get("persisted_state") is not True:
            raise ValueError("persisted_state session isolation requires mib-memory-backend/0.2 with capabilities.persisted_state=true")
    lock = build_backend_lock(cfg, paths, descriptor, episode_plan=(templates, planned_instances))
    schema = load_json(paths["scenario_schema"])
    # This is a development experiment until fixed-model empirical admission is complete.
    profile = {**profile, "track": "memory_system", "official": False}
    system = load_prompt(paths["system_prompt"])
    policy = load_prompt(paths["reasoning_policy"])
    owned = model_client is None
    recorders = {arm: InvocationRecorder() for arm in CONDITIONS}
    all_runs = {arm: [] for arm in CONDITIONS}
    backends = {arm: [] for arm in CONDITIONS}
    descriptors = {
        arm: {
            "protocol": "mib-agent/0.1",
            "implementation": {"name": f"MIB Same-Model Agent {arm}", "version": __version__, "vendor": "MIB"},
            "track_support": ["memory_system"],
            "extensions": {"mib.backend": descriptor if arm == "candidate" else null_backend().describe()},
        }
        for arm in CONDITIONS
    }
    schedule = []
    seeds = settings.get("instance_seeds", [101])
    # Both fixed wrappers forward maintenance to their backends.
    include_interventions, skip_kinds = intervention_schedule(profile, {"capabilities": {"maintenance": True}})
    units = []
    index = 0
    for scenario in planned_instances:
        inst = scenario.get('instantiation') or {}
        seed = inst.get('seed', seeds[0])
        validation = validate_scenario(scenario, schema)
        if not validation.valid:
            raise ValueError(f"invalid scenario: {validation.errors}")
        for rep in range(repetitions):
            order = CONDITIONS if index % 2 == 0 else tuple(reversed(CONDITIONS))
            sched_row = {"scenario_instance_id": instance_key(scenario), "template_id": inst.get('template_id', scenario['id']), "seed": seed, "repetition": rep, "order": list(order)}
            schedule.append(sched_row)
            units.append((scenario, seed, rep, list(order)))
            index += 1

    def _run_unit(item):
        scenario, seed, rep, order = item
        unit_recs = {arm: InvocationRecorder() for arm in CONDITIONS}
        unit_runs = {arm: [] for arm in CONDITIONS}
        unit_backends = {arm: [] for arm in CONDITIONS}
        for arm in order:
            made = []
            def make_agent(active_arm=arm):
                backend = null_backend() if active_arm == "B0" else factory()
                if active_arm == "candidate":
                    backend.expected_descriptor_digest = digest(descriptor)
                a = SameModelAgent(
                    condition=active_arm if active_arm == "B0" else "MIB_BACKEND_CANDIDATE",
                    model_client=model,
                    system_prompt=system,
                    reasoning_policy=policy,
                    model_parameters=copy.deepcopy(cfg["model"].get("parameters", {})),
                    recorder=unit_recs[active_arm],
                    memory_backend=backend,
                    memory_config={k: v for k, v in agent_cfg.items() if k not in {"system_prompt", "reasoning_policy"}},
                    seed_policy=lock["model"]["seed_policy"],
                    seed_base=lock["model"]["seed_base"],
                    empirical_eligible=not isinstance(model, DeterministicStubModelClient),
                )
                made.append(a)
                return a
            runs = run_scenario(
                scenario=scenario,
                agent_factory=make_agent,
                include_ablations=include_interventions(scenario, settings.get("include_ablations", True)),
                skip_ablation_kinds=skip_kinds,
                repetition=rep,
                agent_seed=f"backend:{seed}:{rep}",
                session_isolation=iso_policy,
            )
            unit_runs[arm].extend(runs)
            by_run_id: dict[str, list[SameModelAgent]] = {}
            for a in made:
                by_run_id.setdefault(a.run_id, []).append(a)
            for run in runs:
                usage = _business_usage(c for c in unit_recs[arm].rows if c.get("agent_run_id") == run["run_id"])
                if usage:
                    run["usage"] = usage
                group = by_run_id.get(run["run_id"], [])
                operations = [op for a in group for op in copy.deepcopy(a.backend.operations)]
                backend_ids = [a.backend.run_id for a in group if a.backend.run_id is not None]
                entry: dict[str, Any] = {
                    "agent_run_id": run["run_id"],
                    "backend_run_id": backend_ids[0] if backend_ids else None,
                    "operations": operations,
                    "cost_scope": "cumulative_run",
                    "costs": _episode_costs(operations, backend_ids),
                }
                if len(backend_ids) > 1:
                    entry["backend_run_ids"] = backend_ids
                unit_backends[arm].append(entry)
        return {
            "runs": unit_runs,
            "backends": unit_backends,
            "rows": {arm: unit_recs[arm].rows for arm in CONDITIONS},
            "memory": {arm: unit_recs[arm].memory_selection for arm in CONDITIONS},
        }

    model = model_client or build_model_client(cfg["model"])
    try:
        lock.pop("digest")
        lock["business_model_identity"] = copy.deepcopy(model.identity())
        lock["decoding_fingerprint"] = hashlib.sha256(json.dumps(
            {k: v for k, v in sorted(cfg["model"].get("parameters", {}).items()) if k != "seed"},
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        lock["digest"] = digest(lock)
        store = None
        if checkpoint_prefix is not None:
            store = CheckpointStore(
                checkpoint_prefix,
                lock_digest=lock["digest"],
                lock_metadata={"kind": "MIBMemoryBackendBenchmark", "experiment": str(experiment_path)},
                resume=resume,
            )
        if owned:
            preflight = _preflight_statelessness(cfg["model"], system)
        else:
            # Test clients are explicitly injected, but never exempt from the
            # consistency check used by the executable harness.
            parameters = copy.deepcopy(cfg["model"].get("parameters", {}))
            parameters.setdefault("seed", 1900819)
            answers = []
            try:
                for index, letter in enumerate(("A", "B", "A")):
                    out = model_client.complete(messages=[{"role": "system", "content": system},
                        {"role": "user", "content": "Statelessness check. Return exactly " + letter}],
                        parameters=parameters, request_id=f"preflight-test-{index}")
                    answers.append(out.text.strip())
                preflight = {"passed": answers[0] == answers[2], "first_a_digest": digest(answers[0]),
                             "second_a_digest": digest(answers[2]), "injected_engineering_client": True}
            except Exception as exc:
                preflight = {"passed": False, "error": repr(exc), "injected_engineering_client": True}
        unit_outputs = execute_units(
            units,
            _run_unit,
            unit_key_fn=lambda item: f"backend:{instance_key(item[0])}:rep={item[2]}",
            max_concurrency=max_concurrency,
            checkpoint=store,
        )
        for out in unit_outputs:
            for arm in CONDITIONS:
                all_runs[arm].extend(out["runs"][arm])
                backends[arm].extend(out["backends"][arm])
                recorders[arm].extend(out["rows"][arm], out["memory"][arm])
    finally:
        if owned:
            model.close()
    reports = {arm: build_pack_report(templates=templates, instances=planned_instances, all_runs=all_runs[arm], profile=profile,
                agent_descriptor=descriptors[arm]) for arm in CONDITIONS}
    calls = {arm: recorders[arm].rows for arm in CONDITIONS}
    result = {"kind": "MIBMemoryBackendReport", "report_version": REPORT_VERSION, "runner_version": __version__,
        "experiment_lock": lock, "reports": reports, "schedule": schedule,
        "business_calls": calls, "business_telemetry": {arm: recorders[arm].summary() for arm in CONDITIONS},
        "backend_runs": backends, "preflight": preflight,
        "fairness_audit": fairness_from_evidence(lock, calls, reports, preflight),
        "accounting_complete": False, "total_cost": None,
        "empirical_admission": False,
        "limitations": ["Development pipeline evidence; no official release admission or empirical memory superiority is claimed.",
            "Only the business agent/model/prompt/tools/sampling/budgets are shared. Brain may use additional Formation, Recall and Maintenance models.",
            "Recall items are summarized context with receipt identifiers, not source-element citations.",
            "Backend costs are cumulative snapshots per run. Provider retries, pricing and unreported stages keep total cost unknown."]}
    result["evidence_digest"] = digest({"calls": calls, "backends": backends})
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Evaluator-owned same-model memory backend development benchmark")
    parser.add_argument("experiment")
    parser.add_argument("--output-json", required=True)
    parser.add_argument("--report-schema")
    parser.add_argument("--max-concurrency", type=int, default=1)
    parser.add_argument("--checkpoint")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    report = run_backend_benchmark(
        args.experiment,
        max_concurrency=args.max_concurrency,
        checkpoint_prefix=args.checkpoint,
        resume=args.resume,
    )
    if args.report_schema:
        validate_report(report, load_json(args.report_schema))
    Path(args.output_json).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    verified = verify_backend_report(report)
    print(json.dumps({"report": args.output_json, "verification": verified, "fairness_audit": report["fairness_audit"]}, indent=2))
    return 0 if verified["valid"] and report["fairness_audit"]["valid"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
