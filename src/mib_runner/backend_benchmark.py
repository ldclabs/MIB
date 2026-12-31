"""Evaluator-owned fixed-business-agent comparison over runtime memory backends.

This unified Multi-Arm Track A engine compares an external memory backend
(HTTP or sandboxed stdio) against B0 (NullMemoryBackend) and optionally the
reference policies B1..B3 under an identical business LLM, prompt, tool surface,
decoding parameters, and context token/character budget. Each arm retains a
standard, independently verifiable MIBReport; the outer report binds the shared
business harness, paired comparisons, memory pressure, and backend costs.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import AGENT_PROTOCOL_V2, __version__
from .adapter_contract import CONTRACT_VERSION, digest
from .benchmark import build_pack_report, intervention_schedule, session_run_options
from .checkpoint import CheckpointStore, execute_units
from .episode import materialize_episode_plan
from .experimental.transfer_diagnostics import DEFAULT_EPSILON, build_transfer_diagnostics
from .experimental.transfer_matrix import eligible_transfer_templates, run_transfer_matrix
from .leaderboard import paired_compare_reports
from .memory_backend import (
    HttpMemoryBackend,
    NullMemoryBackend,
    PROTOCOL_V2,
    StdioMemoryBackend,
    V1_OPERATIONS,
    V2_OPERATIONS,
    check_backend_descriptor,
    validate_retrieval,
)
from .model_clients import DeterministicStubModelClient, TOKEN_BREAKDOWN_FIELDS, build_model_client
from .report import validate_report, verify_score
from .runner import run_scenario
from .same_model_agent import InvocationRecorder, SameModelAgent, load_prompt
from .same_model_calibration import (
    _preflight_statelessness,
    _retry_rates_balanced,
    build_experiment_lock,
    load_experiment,
    load_experiment_templates,
    memory_pressure,
    require_memory_pressure,
)
from .scoring import instance_key, rung_of_key
from .tokenizer import DEFAULT_TOKENIZER, tokenizer_identity
from .validation import load_json, validate_scenario

REPORT_VERSION = "0.3.1"
MULTI_ARM_VERSIONS = ("0.3.0", REPORT_VERSION)
ORDER_POLICY = "stratified_latin_rotation_v2"
CONDITIONS = ("B0", "candidate")
SUPPORTED_BASELINES = ("B0", "B1", "B2", "B3")


def resolve_baseline_arms(settings: dict[str, Any] | None) -> tuple[str, ...]:
    raw = (settings or {}).get("baseline_arms")
    if raw is None:
        return ("B0",)
    if not isinstance(raw, list) or not raw:
        raise ValueError("execution.baseline_arms must be a non-empty list of baseline identifiers")
    unknown = sorted(set(raw) - set(SUPPORTED_BASELINES))
    if unknown:
        raise ValueError(f"unsupported baseline_arms: {unknown}; supported: {list(SUPPORTED_BASELINES)}")
    if len(raw) != len(set(raw)):
        raise ValueError("execution.baseline_arms must not contain duplicates")
    if "B0" not in raw:
        raise ValueError("execution.baseline_arms must include 'B0'")
    return tuple(b for b in SUPPORTED_BASELINES if b in raw)


def _resolve_stage(stage: Any, base_dir: Path | None) -> list[dict[str, str]] | None:
    if stage is None:
        return None
    if not isinstance(stage, list):
        raise ValueError("stdio memory_backend stage must be a list of {source, dest} objects")
    root = base_dir.resolve() if base_dir is not None else None
    resolved: list[dict[str, str]] = []
    for row in stage:
        if (
            not isinstance(row, dict)
            or set(row) != {"source", "dest"}
            or not isinstance(row["source"], str)
            or not row["source"]
            or not isinstance(row["dest"], str)
            or not row["dest"]
        ):
            raise ValueError("each stdio memory_backend stage entry must contain non-empty string 'source' and 'dest'")
        src = Path(row["source"])
        if not src.is_absolute() and root is not None:
            src = (root / src).resolve()
        resolved.append({"source": str(src), "dest": row["dest"]})
    return resolved


def backend_factory(spec: dict[str, Any], *, base_dir: str | Path | None = None):
    transport = spec.get("transport")
    is_stdio = transport == "stdio" or (transport is None and "command" in spec)
    if is_stdio:
        allowed = {"transport", "command", "env", "stage", "timeout_seconds", "protocol_version", "transport_retries"}
        if set(spec) - allowed:
            raise ValueError(f"unknown stdio memory_backend fields: {sorted(set(spec) - allowed)}")
        kwargs = {k: v for k, v in spec.items() if k != "transport"}
        if "stage" in kwargs:
            kwargs["stage"] = _resolve_stage(kwargs["stage"], Path(base_dir) if base_dir is not None else None)
        return lambda: StdioMemoryBackend(**kwargs)
    allowed = {
        "transport", "base_url", "timeout_seconds", "api_key_env",
        "allow_remote_http", "protocol_version", "transport_retries",
    }
    if set(spec) - allowed:
        raise ValueError(f"unknown http memory_backend fields: {sorted(set(spec) - allowed)}")
    kwargs = {k: v for k, v in spec.items() if k != "transport"}
    return lambda: HttpMemoryBackend(**kwargs)


def backend_episode_plan(cfg, paths):
    profile = load_json(paths["profile"])
    return materialize_episode_plan(
        profile,
        list((cfg.get("execution") or {}).get("instance_seeds", [101])),
        static_templates=load_experiment_templates(paths) if not profile.get("programs") else None,
    )


def _rotated(arms: tuple[str, ...], offset: int) -> list[str]:
    offset %= len(arms)
    return list(arms[offset:] + arms[:offset])


def _arm_orders(arms: tuple[str, ...], units: list[tuple[str, str]], policy: str = ORDER_POLICY) -> list[list[str]]:
    """Execution order of the arms for each (template_id, scenario_instance_id) unit.

    The episode plan iterates rungs innermost, so rotating on the unit index
    aliases arm position with rung whenever the ladder length and the arm count
    share a factor: with three arms on a three-rung ladder the candidate always
    ran last at one rung. Rotating on Program + rung + occurrence balances
    position within every (Program, rung) cell instead.
    """
    if policy != ORDER_POLICY:
        # Reports up to 0.3.0 rotated on the unit index.
        return [_rotated(arms, index) for index in range(len(units))]
    programs: dict[str, int] = {}
    seen: dict[tuple[str, int], int] = defaultdict(int)
    orders = []
    for template_id, instance_id in units:
        rung = int(rung_of_key(instance_id) or 0)
        program = programs.setdefault(template_id, len(programs))
        orders.append(_rotated(arms, program + rung + seen[(template_id, rung)]))
        seen[(template_id, rung)] += 1
    return orders


def _backend_memory_pressure(cfg: dict[str, Any], templates: list[dict[str, Any]]) -> dict[str, Any]:
    settings = cfg.get("execution") or {}
    agent_cfg = cfg["agent"]
    baseline_arms = resolve_baseline_arms(settings)
    budgeted_arms = [b for b in baseline_arms if b != "B0"] or ["B1"]
    char_limit = agent_cfg.get("max_memory_chars")
    tok_limit = agent_cfg.get("max_memory_tokens")
    synth_cfg = {
        "agent": {
            **agent_cfg,
            "memory_char_limits": {arm: char_limit for arm in budgeted_arms} if char_limit is not None else {},
            "memory_token_limits": {arm: tok_limit for arm in budgeted_arms} if tok_limit is not None else {},
        },
        "calibration": {
            "instance_seeds": list(settings.get("instance_seeds", [101])),
            "min_memory_pressure": float(settings.get("min_memory_pressure", 1.0)),
            "purpose": settings.get("purpose", "development"),
        },
    }
    return memory_pressure(synth_cfg, templates)


def _build_paired_comparisons(
    reports: dict[str, dict[str, Any]],
    baseline_arms: tuple[str, ...],
    *,
    bootstrap_resamples: int = 0,
    bootstrap_seed: int | str = "mib-backend-0.3",
) -> dict[str, dict[str, Any]]:
    cand = reports["candidate"]
    cand_score = float(cand["aggregates"]["mib_score"]["final_score"])
    cand_dims = {d["dimension"]: float(d["score"]) for d in cand["aggregates"]["dimensions"]}
    comparisons: dict[str, dict[str, Any]] = {}
    for base in baseline_arms:
        b_rep = reports[base]
        b_score = float(b_rep["aggregates"]["mib_score"]["final_score"])
        b_dims = {d["dimension"]: float(d["score"]) for d in b_rep["aggregates"]["dimensions"]}
        entry: dict[str, Any] = {
            "baseline_arm": base,
            "candidate_mib_score": cand_score,
            "baseline_mib_score": b_score,
            "mib_score_delta": cand_score - b_score,
            "dimension_deltas": {
                dim: cand_dims[dim] - b_dims.get(dim, 0.0)
                for dim in sorted(cand_dims)
            },
        }
        if bootstrap_resamples > 0:
            try:
                paired = paired_compare_reports(
                    cand,
                    b_rep,
                    resamples=bootstrap_resamples,
                    seed=f"{bootstrap_seed}:{base}",
                )
                entry["paired_ci"] = paired["paired_ci"]
                entry["statistically_distinguishable"] = paired["statistically_distinguishable"]
            except ValueError as exc:
                # An interval that cannot be computed is reported as such; its
                # silent absence would read as "not requested".
                entry["paired_ci_unavailable"] = str(exc)
        comparisons[base] = entry
    return comparisons


def build_backend_lock(cfg, paths, descriptor, *, episode_plan=None):
    check_backend_descriptor(descriptor)
    settings = cfg.get("execution") or {}
    baseline_arms = resolve_baseline_arms(settings)
    arms = (*baseline_arms, "candidate")
    transport_spec = cfg.get("memory_backend") or {}
    is_stdio = transport_spec.get("transport") == "stdio" or (
        transport_spec.get("transport") is None and "command" in transport_spec
    )
    lock = build_experiment_lock(cfg, paths)
    lock.pop("digest")
    lock.update(
        kind="MIBMemoryBackendExperimentLock",
        version=REPORT_VERSION,
        adapter_contract_version=CONTRACT_VERSION,
        backend_protocol=descriptor["protocol"],
        backend_descriptor=descriptor,
    )
    conds: dict[str, dict[str, Any]] = {"B0": {"memory_backend": "NullMemoryBackend"}}
    for arm in baseline_arms:
        if arm == "B1":
            conds["B1"] = {"memory_policy": "FullContextPolicy"}
        elif arm == "B2":
            conds["B2"] = {"memory_policy": "LexicalRetrievalPolicy", "top_k": int(cfg["agent"].get("retrieval_top_k", 4))}
        elif arm == "B3":
            conds["B3"] = {
                "memory_policy": "StructuredMemoryPolicy",
                "top_k": int(cfg["agent"].get("structured_top_k", 10)),
                "salient_k": int(cfg["agent"].get("structured_salient_k", 6)),
            }
    conds["candidate"] = {
        "memory_backend": "STDIO" if is_stdio else "HTTP",
        "descriptor_digest": digest(descriptor),
    }
    lock["conditions"] = conds
    lock["model"]["seed_base"] = cfg["model"].get("seed_base", "mib-backend-0.1")
    lock["memory_runtime"] = copy.deepcopy(cfg["agent"])
    lock["execution"] = copy.deepcopy(settings)
    templates, instances = episode_plan if episode_plan is not None else backend_episode_plan(cfg, paths)
    lock["templates_digest"] = digest(templates)
    lock["episode_plan"] = [instance_key(s) for s in instances]
    sanitized_transport = copy.deepcopy(transport_spec)
    if isinstance(sanitized_transport.get("env"), dict):
        sanitized_transport["env_fingerprints"] = {
            k: hashlib.sha256(str(v).encode("utf-8")).hexdigest()
            for k, v in sorted(sanitized_transport.pop("env").items())
        }
    lock["backend_transport"] = sanitized_transport
    # Backend transport never stores secret tokens in the lock.
    lock["allowed_condition_differences"] = ["memory_backend", "memory_policy", "memory_context", "backend_internal_work_and_cost"]
    lock["condition_order_policy"] = ORDER_POLICY
    lock["digest"] = digest(lock)
    return lock


def _calls_retry_telemetry(rows: list[dict[str, Any]]) -> dict[str, int]:
    final_attempts = [r for r in rows if r.get("terminal_error") is not False]
    logical_calls = len(final_attempts)
    retried_calls = sum(int(r.get("attempt", 0) > 0 or r.get("http_retries", 0) > 0) for r in final_attempts)
    return {"logical_calls": logical_calls, "retried_calls": retried_calls}


def fairness_from_evidence(lock, calls, reports, preflight):
    parameters = lock["model"].get("parameters", {})
    arms = list(lock.get("conditions", {}).keys()) or list(CONDITIONS)
    checks: dict[str, bool] = {
        "statelessness_preflight": (
            preflight.get("passed") is True
            and isinstance(preflight.get("first_a_digest"), str)
            and preflight.get("first_a_digest") == preflight.get("second_a_digest")
            and not preflight.get("error")
        ),
        "deterministic_or_seeded_decoding": (
            float(parameters.get("temperature", 0)) == 0
            or "seed" in parameters
            or lock["model"].get("seed_policy") == "paired_per_call"
        ),
    }
    have_all_arm_calls = bool(arms) and all(bool(calls.get(arm)) for arm in arms)
    for key, expected in [
        ("system_prompt_sha", lock["system_prompt_sha256"]),
        ("reasoning_policy_sha", lock["reasoning_policy_sha256"]),
    ]:
        checks[key] = have_all_arm_calls and all(r.get(key) == expected for arm in arms for r in calls.get(arm, []))
    for key, expected in [
        ("model_identity", lock.get("business_model_identity")),
        ("decoding_fingerprint", lock.get("decoding_fingerprint")),
        ("seed_policy", lock["model"].get("seed_policy")),
    ]:
        checks[key] = have_all_arm_calls and all(r.get(key) == expected for arm in arms for r in calls.get(arm, []))
    checks["condition_label_hidden"] = all(not r.get("condition_label_visible") for rows in calls.values() for r in rows)
    checks["model_execution_clean"] = all(
        not (r.get("terminal_error") is True or (r.get("error") and r.get("recovered") is not True))
        for rows in calls.values()
        for r in rows
    )
    if lock.get("version") in MULTI_ARM_VERSIONS:
        retry_ok, _ = _retry_rates_balanced([_calls_retry_telemetry(calls.get(arm, [])) for arm in arms])
        checks["retry_rate_balanced"] = retry_ok
    keyed = {}
    for arm, report in reports.items():
        keyed[arm] = {
            (r["scenario_instance_id"], r["repetition"], r["condition"], r.get("ablation_id")): (
                r.get("agent_seed"),
                r.get("validity", {}).get("instance_spec_digest"),
            )
            for r in report["results"]["runs"]
        }
    cand_keys = keyed.get("candidate")
    checks["paired_program_and_seed"] = bool(cand_keys) and all(
        keyed.get(arm) == cand_keys for arm in arms if arm != "candidate"
    )
    checks["lifecycle_valid"] = all(
        r.get("validity", {}).get("runner_valid") is True
        for report in reports.values()
        for r in report["results"]["runs"]
    )
    return {
        "valid": all(checks.values()),
        "checks": checks,
        "scope": "fixed evaluator business agent/model/prompt/tools/sampling/budgets; backend internal models/work may differ",
    }


def _episode_costs(operations, backend_ids):
    """Cumulative receipts restart at each backend reset."""
    last = {
        op.get("run_id"): op["costs"]
        for op in operations
        if op.get("cost_scope") == "cumulative_run" and isinstance(op.get("costs"), dict)
    }
    if len(backend_ids) <= 1:
        return last.get(backend_ids[0]) if backend_ids else None
    if any(rid not in last for rid in backend_ids):
        return None
    parts = [last[rid] for rid in backend_ids]
    if any(
        not isinstance(part.get("receipts"), list)
        or not isinstance(part.get("unreported_stages"), list)
        or type(part.get("accounting_complete")) is not bool
        for part in parts
    ):
        return None
    return {
        "receipts": [receipt for part in parts for receipt in part["receipts"]],
        "unreported_stages": [stage for part in parts for stage in part["unreported_stages"]],
        "accounting_complete": all(part["accounting_complete"] for part in parts),
    }


def _business_usage(calls):
    fields = {
        **{k: k for k in TOKEN_BREAKDOWN_FIELDS},
        "input_tokens": "model_input_tokens",
        "output_tokens": "model_output_tokens",
    }
    usage = [c.get("usage") or {} for c in calls]
    return {
        name: sum(u[key] for u in usage)
        for key, name in fields.items()
        if usage and all(type(u.get(key)) is int for u in usage)
    }


def verify_backend_report(report):
    errors = []
    ver = report.get("report_version")
    if report.get("kind") != "MIBMemoryBackendReport" or ver not in {"0.1.0", "0.2.0", "0.2.1", *MULTI_ARM_VERSIONS}:
        return {"valid": False, "errors": ["unsupported memory backend report version"]}
    lock = report.get("experiment_lock", {})
    if "tokenizer_identity" in lock and lock["tokenizer_identity"] != tokenizer_identity(
        lock["memory_runtime"].get("budget_tokenizer", DEFAULT_TOKENIZER)
    ):
        errors.append("tokenizer implementation differs from the experiment lock")
    if lock.get("digest") != digest({k: v for k, v in lock.items() if k != "digest"}):
        errors.append("experiment lock digest mismatch")
    lock_conds = list(lock.get("conditions", {}).keys())
    if ver in {"0.1.0", "0.2.0", "0.2.1"}:
        expected_arms = CONDITIONS
        if lock.get("adapter_contract_version") != CONTRACT_VERSION or set(lock_conds) != set(CONDITIONS):
            errors.append("experiment lock contract/conditions mismatch")
    else:
        try:
            baselines = resolve_baseline_arms(lock.get("execution"))
            expected_arms = (*baselines, "candidate")
        except ValueError:
            expected_arms = ()
            errors.append("invalid baseline_arms in experiment lock")
        if lock.get("adapter_contract_version") != CONTRACT_VERSION or tuple(lock_conds) != expected_arms:
            errors.append("experiment lock contract/conditions mismatch")
    if report.get("evidence_digest") != digest({"calls": report.get("business_calls"), "backends": report.get("backend_runs")}):
        errors.append("runtime evidence digest mismatch")
    reports = report.get("reports", {})
    if not expected_arms or set(reports) != set(expected_arms):
        errors.append("required comparison arms are missing from reports")
    for arm, child in reports.items():
        result = verify_score(child)
        errors.extend(f"{arm}: {e}" for e in result["errors"])
        if child.get("benchmark", {}).get("track") != "memory_system":
            errors.append(f"{arm}: wrong Track A declaration")
    expected = fairness_from_evidence(lock, report.get("business_calls", {}), reports, report.get("preflight", {}))
    if report.get("fairness_audit") != expected:
        errors.append("fairness audit disagrees with runtime evidence")
    if ver in MULTI_ARM_VERSIONS and expected_arms:
        baselines = tuple(a for a in expected_arms if a != "candidate")
        settings = lock.get("execution") or {}
        expected_cmp = _build_paired_comparisons(
            reports,
            baselines,
            bootstrap_resamples=int(settings.get("bootstrap_resamples", 0)),
            bootstrap_seed=settings.get("bootstrap_seed", "mib-backend-0.3"),
        )
        if report.get("paired_comparisons") != expected_cmp:
            errors.append("paired_comparisons disagrees with child report scores")
    schedule = report.get("schedule", [])
    modern = ver != "0.1.0"
    if modern:
        units = [(s.get("scenario_instance_id"), s.get("repetition")) for s in schedule]
        planned_units = [
            (iid, rep)
            for iid in lock.get("episode_plan", [])
            for rep in range(int(lock.get("execution", {}).get("repetitions", 1)))
        ]
        expected_units = set(planned_units)
        if units != planned_units:
            errors.append("condition schedule differs from the order of the frozen episode plan")
        for arm, child in reports.items():
            full = [r for r in child.get("results", {}).get("runs", []) if r["condition"] == "full"]
            if [(r["scenario_instance_id"], r["repetition"]) for r in full] != planned_units:
                errors.append(f"{arm}: incomplete frozen episode plan")
            if any(
                s.get("template_id") != r.get("template_id")
                or (r.get("instance_seed") is not None and s.get("seed") != r["instance_seed"])
                for s, r in zip(schedule, full)
            ):
                errors.append(f"{arm}: scheduled Template/seed differs from executed full condition")
    else:
        units = [(s.get("template_id"), str(s.get("seed")), s.get("repetition")) for s in schedule]
        expected_units = {
            (r["template_id"], str(r.get("instance_seed")), r["repetition"])
            for r in reports.get("B0", {}).get("results", {}).get("runs", [])
            if r.get("condition") == "full"
        }
    if (
        len(units) != len(set(units))
        or set(units) != expected_units
        or (ver == REPORT_VERSION and lock.get("condition_order_policy") != ORDER_POLICY)
        or (expected_arms and [s.get("order") for s in schedule] != _arm_orders(
            expected_arms,
            [(str(s.get("template_id")), str(s.get("scenario_instance_id"))) for s in schedule],
            str(lock.get("condition_order_policy")),
        ))
    ):
        errors.append("condition schedule differs from paired execution policy")
    if report.get("total_cost") is not None or report.get("accounting_complete") is not False:
        errors.append("total cost must remain unknown while provider retries/pricing are unmeasured")
    expected_backend_arms = {"B0", "candidate"}
    if set(report.get("backend_runs", {})) != expected_backend_arms or (
        expected_arms and set(report.get("business_calls", {})) != set(expected_arms)
    ):
        errors.append("backend and business evidence must cover all scheduled conditions")
    multi_hop = int((lock.get("memory_runtime") or {}).get("memory_tools_max_hops", 0)) > 0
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
            if child.get("validity", {}).get("runner_valid") is True and (
                not operations or operations[0].get("operation") != "reset" or operations[-1].get("operation") != "close"
            ):
                errors.append(f"{arm}: successful run requires reset through close lifecycle evidence")
            is_v2 = lock.get("backend_protocol") == PROTOCOL_V2
            allowed_ops = V2_OPERATIONS if is_v2 else V1_OPERATIONS
            backend_ids = run.get("backend_run_ids", [run["backend_run_id"]] if run.get("backend_run_id") else [])
            valid_backend_run_ids = set(backend_ids)
            if child.get("validity", {}).get("runner_valid") is True:
                session = child.get("session_isolation", {})
                n = 1 + (session.get("boundaries", 0) if session.get("mode") == "persisted_state" else 0)
                # An oversize state is dropped at its boundary, so that session starts without a restore.
                kept = [s["restored"] for s in session.get("states", [])] or [True] * (n - 1)
                if (
                    len(backend_ids) != n
                    or backend_ids[:1] != [run.get("backend_run_id")]
                    or [op.get("run_id") for op in operations if op.get("operation") == "reset"] != backend_ids
                    or [op.get("run_id") for op in operations if op.get("operation") == "close"] != backend_ids
                    or [op.get("run_id") for op in operations if op.get("operation") == "restore"] != [b for b, k in zip(backend_ids[1:], kept) if k]
                ):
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
                            actual_char_cap = int(retrieval.get("limit_chars", -1))
                            actual_tok_cap = retrieval.get("limit_tokens")
                            if multi_hop and ver in MULTI_ARM_VERSIONS:
                                if not (1 <= actual_char_cap <= requested_limit):
                                    raise ValueError("multi-hop char sub-budget out of range")
                                if requested_tok is not None and wire_tokens:
                                    if type(actual_tok_cap) is not int or not (1 <= actual_tok_cap <= requested_tok) or retrieval.get("tokenizer") != tokenizer:
                                        raise ValueError("multi-hop token sub-budget out of range")
                                validate_retrieval(
                                    retrieval,
                                    actual_char_cap,
                                    limit_tokens=actual_tok_cap if (requested_tok is not None and wire_tokens) else None,
                                    tokenizer=tokenizer,
                                )
                            else:
                                validate_retrieval(
                                    retrieval,
                                    requested_limit,
                                    limit_tokens=requested_tok if wire_tokens else None,
                                    tokenizer=tokenizer,
                                )
                                if retrieval.get("limit_chars") != requested_limit:
                                    raise ValueError("memory budget mismatch")
                                if requested_tok is not None and wire_tokens and (
                                    retrieval.get("limit_tokens") != requested_tok or retrieval.get("tokenizer") != tokenizer
                                ):
                                    raise ValueError("memory token budget mismatch")
                        except Exception:
                            errors.append(f"{arm}: invalid retrieval/budget evidence")
                costs = op.get("costs")
                if costs is not None:
                    if op.get("cost_scope") != "cumulative_run":
                        errors.append(f"{arm}: cost snapshot lacks cumulative_run scope")
                    if (
                        not isinstance(costs, dict)
                        or type(costs.get("accounting_complete")) is not bool
                        or not isinstance(costs.get("receipts"), list)
                        or not isinstance(costs.get("unreported_stages"), list)
                    ):
                        errors.append(f"{arm}: invalid CostSummary")
            cost_ids = backend_ids if ver in {"0.2.1", *MULTI_ARM_VERSIONS} else backend_ids[-1:]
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
        "retrieval_top_k", "structured_top_k", "structured_salient_k",
    }
    if unsupported:
        raise ValueError(f"backend comparison requires a common budget, unsupported agent fields: {sorted(unsupported)}")
    if int(agent_cfg.get("max_memory_chars", 32768)) <= 0:
        raise ValueError("max_memory_chars must be positive")
    if agent_cfg.get("max_memory_tokens") is not None and int(agent_cfg["max_memory_tokens"]) <= 0:
        raise ValueError("max_memory_tokens must be positive")
    profile = load_json(paths["profile"])
    session_options = session_run_options(profile)
    settings = cfg.get("execution") or {}
    baseline_arms = resolve_baseline_arms(settings)
    arms = (*baseline_arms, "candidate")
    repetitions = int(settings.get("repetitions", 1))
    if repetitions < 1:
        raise ValueError("at least one repetition is required")
    templates, planned_instances = backend_episode_plan(cfg, paths)
    pressure = _backend_memory_pressure(cfg, templates)
    if settings.get("purpose") in {"pilot", "full"} or "min_memory_pressure" in settings:
        require_memory_pressure(
            {
                "calibration": {
                    "purpose": settings.get("purpose", "full"),
                    "min_memory_pressure": float(settings.get("min_memory_pressure", 1.0)),
                }
            },
            pressure,
        )

    factory = candidate_factory or backend_factory(
        cfg["memory_backend"],
        base_dir=Path(experiment_path).resolve().parent,
    )
    probe_backend = factory()
    try:
        descriptor = check_backend_descriptor(probe_backend.describe())
    finally:
        try:
            probe_backend.close()
        except Exception:
            pass

    def null_backend():
        return NullMemoryBackend(protocol_version=descriptor["protocol"], capabilities=descriptor["capabilities"])

    if session_options["session_isolation"] == "persisted_state":
        if descriptor["protocol"] != PROTOCOL_V2 or (descriptor.get("capabilities") or {}).get("persisted_state") is not True:
            raise ValueError("persisted_state session isolation requires mib-memory-backend/0.2 with capabilities.persisted_state=true")
    lock = build_backend_lock(cfg, paths, descriptor, episode_plan=(templates, planned_instances))
    schema = load_json(paths["scenario_schema"])
    # Development/Track-A comparison report; official admission remains gated.
    profile = {**profile, "track": "memory_system", "official": False}
    system = load_prompt(paths["system_prompt"])
    policy = load_prompt(paths["reasoning_policy"])
    owned = model_client is None
    recorders = {arm: InvocationRecorder() for arm in arms}
    all_runs: dict[str, list[dict[str, Any]]] = {arm: [] for arm in arms}
    backends: dict[str, list[dict[str, Any]]] = {"B0": [], "candidate": []}
    descriptors = {
        arm: {
            "protocol": AGENT_PROTOCOL_V2,
            "implementation": {"name": f"MIB Same-Model Agent {arm}", "version": __version__, "vendor": "MIB"},
            "track_support": ["memory_system"],
            **(
                {"extensions": {"mib.backend": descriptor if arm == "candidate" else null_backend().describe()}}
                if arm in {"B0", "candidate"} else {}
            ),
        }
        for arm in arms
    }
    schedule = []
    seeds = settings.get("instance_seeds", [101])
    include_interventions, skip_kinds = intervention_schedule(profile, {"capabilities": {"maintenance": True}})
    planned_units = []
    for scenario in planned_instances:
        inst = scenario.get("instantiation") or {}
        validation = validate_scenario(scenario, schema)
        if not validation.valid:
            raise ValueError(f"invalid scenario: {validation.errors}")
        for rep in range(repetitions):
            planned_units.append((scenario, inst.get("template_id", scenario["id"]), inst.get("seed", seeds[0]), rep))
    units = []
    orders = _arm_orders(arms, [(template_id, instance_key(scenario)) for scenario, template_id, _, _ in planned_units])
    for (scenario, template_id, seed, rep), order in zip(planned_units, orders):
        schedule.append({
            "scenario_instance_id": instance_key(scenario),
            "template_id": template_id,
            "seed": seed,
            "repetition": rep,
            "order": list(order),
        })
        units.append((scenario, seed, rep, list(order)))

    common_memory_cfg = {k: v for k, v in agent_cfg.items() if k not in {"system_prompt", "reasoning_policy"}}

    def _make_arm_agent(active_arm: str, model_obj: Any, rec: InvocationRecorder) -> SameModelAgent:
        if active_arm in {"B0", "candidate"}:
            backend = null_backend() if active_arm == "B0" else factory()
            if active_arm == "candidate":
                backend.expected_descriptor_digest = digest(descriptor)
            cond = "B0" if active_arm == "B0" else "MIB_BACKEND_CANDIDATE"
        else:
            backend = None
            cond = active_arm
        return SameModelAgent(
            condition=cond,
            model_client=model_obj,
            system_prompt=system,
            reasoning_policy=policy,
            model_parameters=copy.deepcopy(cfg["model"].get("parameters", {})),
            recorder=rec,
            memory_backend=backend,
            memory_config=common_memory_cfg,
            seed_policy=lock["model"]["seed_policy"],
            seed_base=lock["model"]["seed_base"],
            empirical_eligible=not isinstance(model_obj, DeterministicStubModelClient),
        )

    def _run_unit(item):
        scenario, seed, rep, order = item
        unit_recs = {arm: InvocationRecorder() for arm in arms}
        unit_runs: dict[str, list[dict[str, Any]]] = {arm: [] for arm in arms}
        unit_backends: dict[str, list[dict[str, Any]]] = {"B0": [], "candidate": []}
        for arm in order:
            made: list[SameModelAgent] = []

            def make_agent(active_arm=arm):
                a = _make_arm_agent(active_arm, model, unit_recs[active_arm])
                made.append(a)
                return a

            runs = run_scenario(
                scenario=scenario,
                agent_factory=make_agent,
                include_ablations=include_interventions(scenario, settings.get("include_ablations", True)),
                skip_ablation_kinds=skip_kinds,
                repetition=rep,
                agent_seed=f"backend:{seed}:{rep}",
                **session_options,
            )
            unit_runs[arm].extend(runs)
            by_run_id: dict[str, list[SameModelAgent]] = {}
            for a in made:
                by_run_id.setdefault(a.run_id, []).append(a)
            for run in runs:
                usage = _business_usage(c for c in unit_recs[arm].rows if c.get("agent_run_id") == run["run_id"])
                if usage:
                    run["usage"] = usage
                if arm in {"B0", "candidate"}:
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
            "rows": {arm: unit_recs[arm].rows for arm in arms},
            "memory": {arm: unit_recs[arm].memory_selection for arm in arms},
        }

    transfer_payload: dict[str, Any] | None = None
    model = model_client or build_model_client(cfg["model"])
    try:
        lock.pop("digest")
        lock["business_model_identity"] = copy.deepcopy(model.identity())
        lock["decoding_fingerprint"] = hashlib.sha256(
            json.dumps(
                {k: v for k, v in sorted(cfg["model"].get("parameters", {}).items()) if k != "seed"},
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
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
            parameters = copy.deepcopy(cfg["model"].get("parameters", {}))
            parameters.setdefault("seed", 1900819)
            answers = []
            try:
                for index, letter in enumerate(("A", "B", "A")):
                    out = model_client.complete(
                        messages=[
                            {"role": "system", "content": system},
                            {"role": "user", "content": "Statelessness check. Return exactly " + letter},
                        ],
                        parameters=parameters,
                        request_id=f"preflight-test-{index}",
                    )
                    answers.append(out.text.strip())
                preflight = {
                    "passed": answers[0] == answers[2],
                    "first_a_digest": digest(answers[0]),
                    "second_a_digest": digest(answers[2]),
                    "injected_engineering_client": True,
                }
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
            for arm in arms:
                all_runs[arm].extend(out["runs"][arm])
                recorders[arm].extend(out["rows"][arm], out["memory"][arm])
            for b_arm in ("B0", "candidate"):
                backends[b_arm].extend(out["backends"][b_arm])

        transfer_cfg = settings.get("transfer_diagnostics") or {}
        if transfer_cfg.get("enabled"):
            has_ao = descriptor.get("capabilities", {}).get("artifact_introspection") is True
            default_cells = ("B", "OA", "OO", "AO") if has_ao else ("B", "OA", "OO")
            cells = tuple(transfer_cfg.get("cells") or default_cells)
            eligible = eligible_transfer_templates(templates)
            diag_runs: list[dict[str, Any]] = []
            diag_rec = InvocationRecorder()
            for scenario in planned_instances:
                inst = scenario.get("instantiation") or {}
                seed = inst.get("seed", seeds[0])
                for rep in range(repetitions):
                    diag_runs.extend(
                        run_transfer_matrix(
                            scenario=scenario,
                            agent_factory=lambda: _make_arm_agent("candidate", model, diag_rec),
                            repetition=rep,
                            agent_seed=f"backend:{seed}:{rep}",
                            cells=cells,
                            session_options=session_options,
                        )
                    )
            aa_runs = [r for r in all_runs["candidate"] if r["condition"] == "full"]
            body = build_transfer_diagnostics(
                templates=eligible,
                runs=aa_runs,
                diagnostic_runs=diag_runs,
                epsilon=float(transfer_cfg.get("epsilon", DEFAULT_EPSILON)),
                bootstrap_resamples=int(transfer_cfg.get("bootstrap_resamples", 0)),
                bootstrap_seed=settings.get("bootstrap_seed", "mib-backend-0.3"),
            )
            transfer_payload = {
                "enabled": True,
                "cells": list(cells),
                "formation_efficiency_available": has_ao and "AO" in cells,
                "eligible_template_count": len(eligible),
                "result": body,
                # Diagnostic cells cost real model calls outside the paired arms.
                "diagnostic_run_count": len(diag_runs),
                "business_telemetry": diag_rec.summary(),
                "verification_scope": "not_replayable: diagnostic runs are not retained, so verify_backend_report does not recompute this section",
            }
    finally:
        if owned:
            model.close()
    reports = {
        arm: build_pack_report(
            templates=templates,
            instances=planned_instances,
            all_runs=all_runs[arm],
            profile=profile,
            agent_descriptor=descriptors[arm],
        )
        for arm in arms
    }
    calls = {arm: recorders[arm].rows for arm in arms}
    paired_comparisons = _build_paired_comparisons(
        reports,
        baseline_arms,
        bootstrap_resamples=int(settings.get("bootstrap_resamples", 0)),
        bootstrap_seed=settings.get("bootstrap_seed", "mib-backend-0.3"),
    )
    result: dict[str, Any] = {
        "kind": "MIBMemoryBackendReport",
        "report_version": REPORT_VERSION,
        "runner_version": __version__,
        "experiment_lock": lock,
        "reports": reports,
        "paired_comparisons": paired_comparisons,
        "memory_pressure": pressure,
        "schedule": schedule,
        "business_calls": calls,
        "business_telemetry": {arm: recorders[arm].summary() for arm in arms},
        "backend_runs": backends,
        "preflight": preflight,
        "fairness_audit": fairness_from_evidence(lock, calls, reports, preflight),
        "accounting_complete": False,
        "total_cost": None,
        "empirical_admission": False,
        "limitations": [
            "Development pipeline evidence; no official release admission or empirical memory superiority is claimed.",
            "Only the business agent/model/prompt/tools/sampling/budgets are shared. Backends may use internal Formation, Recall and Maintenance models.",
            "Recall items are summarized context with receipt identifiers, not source-element citations.",
            "Backend costs are cumulative snapshots per run. Provider retries, pricing and unreported stages keep total cost unknown.",
        ],
    }
    if transfer_payload is not None:
        result["transfer_diagnostics"] = transfer_payload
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
