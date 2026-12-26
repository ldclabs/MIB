from __future__ import annotations

import math
import uuid
from collections import defaultdict
from typing import Any

import jsonschema

from . import MEASUREMENT_REVISION, __version__
from .scoring import (
    build_instance_aggregate,
    instance_dimension_scores,
    instance_pair_notes,
    mean,
    paired_causal_metrics,
    scenario_score_from_probes,
    full_run_metrics,
    weighted_mean,
)
from .util import utc_now


def pair_warnings(scope: str, notes: list[str]) -> list[dict[str, Any]]:
    """Causal-pair validity is a report warning, never a metric (MIB-Specification §7.7)."""
    return [
        {"code": "causal.pair_invalid", "severity": "warning", "message": note, "scope": "scenario_instance", "ref": scope}
        for note in notes
    ]


def build_basic_report(
    *,
    runs: list[dict[str, Any]],
    scenario: dict[str, Any],
    agent_descriptor: dict[str, Any],
) -> dict[str, Any]:
    """Single-Scenario development report.

    It uses exactly the pack path's Instance aggregation, so ``mib run`` and
    ``mib benchmark`` cannot disagree about one Scenario.
    """
    aggregate = build_instance_aggregate(scenario, runs)
    notes = instance_pair_notes(runs)
    instance = scenario.get("instantiation") or {}
    iid = aggregate["scenario_instance_id"]
    template_id = aggregate["template_id"]
    full_score = float(aggregate["full_score"])
    dim_scores01 = dict(aggregate["dimension_scores"])
    metrics = aggregate["causal_metrics"]

    dim_weights = (scenario.get("scoring") or {}).get("dimension_weights") or {}
    weighted = weighted_mean(
        [(dim_scores01[d], float(w)) for d, w in dim_weights.items() if d in dim_scores01 and float(w) > 0]
    )
    mib_score = 100.0 * (weighted if weighted is not None else full_score)

    scheduled = sum(len(r.get("probe_results", [])) for r in runs)
    failed = sum(
        1 for r in runs for p in r.get("probe_results", [])
        if p.get("outcome") == "execution_failure"
    )
    dim_objs = [
        {
            "dimension": d,
            "score": 100.0 * score01,
            "weight": float(dim_weights.get(d, 0.0)),
            "coverage": 1.0,
            "template_count": 1,
            "eligible_template_count": 1,
        }
        for d, score01 in dim_scores01.items()
    ]
    mib_format = str(scenario.get("mib") or "0.1")
    warnings = [{
        "code": "development.single_scenario_partial_score",
        "severity": "info",
        "message": f"This is a single-Scenario development report, not an official MIB-Core-{mib_format} score.",
        "scope": "report",
    }] + pair_warnings(iid, notes)

    return {
        "mib": mib_format,
        "kind": "MIBReport",
        "report_version": "0.1.1",
        "report_id": f"report_{uuid.uuid4().hex[:16]}",
        "generated_at": utc_now(),
        "scope": "internal",
        "benchmark": {
            "mib_version": mib_format,
            "profile": {"id": f"MIB-Core-{mib_format}-Dev-Single", "version": "0.1.0"},
            "track": "integrated_agent",
            "scale": "MIB-S",
            "scenario_pack": {"id": "single-scenario-dev", "version": "0.1.0"},
            "scoring_spec_version": MEASUREMENT_REVISION if instance.get("program") else ("0.2" if mib_format != "0.1" else "0.1-draft"),
            "scenario_schema_version": mib_format,
            "agent_adapter_protocol": "mib-agent/0.1",
        },
        "system": {
            "agent": {
                "name": agent_descriptor.get("implementation", {}).get("name", "Unknown Agent"),
                "version": agent_descriptor.get("implementation", {}).get("version", "0.0.0"),
            }
        },
        "adapter": {
            "protocol": agent_descriptor.get("protocol", "mib-agent/0.1"),
            "implementation": {
                "name": agent_descriptor.get("implementation", {}).get("name", "Unknown Adapter"),
                "version": agent_descriptor.get("implementation", {}).get("version", "0.0.0"),
            }
        },
        "environment": {
            "runner": {"name": "MIB Reference Runner", "version": __version__},
            "world_simulator": {"name": "MIB Reference World Simulator", "version": __version__},
            "evaluator_bundle": {"name": "MIB Reference Evaluator Bundle", "version": __version__},
        },
        "execution": {
            "started_at": min(r.get("started_at") for r in runs),
            "completed_at": max(r.get("completed_at") for r in runs),
            "scheduled_runs": len(runs),
            "completed_runs": sum(r["status"] in {"succeeded", "failed"} for r in runs),
            "scheduled_probe_attempts": scheduled,
            "execution_failed_probe_attempts": failed,
            "execution_failure_rate": failed / scheduled if scheduled else 0.0,
            "unsupported_required_weight": 0.0,
            "total_required_weight": 1.0,
            "unsupported_rate": 0.0,
        },
        "results": {
            "runs": [strip_extensions_for_report(r) for r in runs],
            "redacted": False,
            "raw_output_policy": "digest_only",
        },
        "aggregates": {
            "scenario_instances": [aggregate],
            "templates": [{
                "template_id": template_id,
                "template_version": instance.get("template_version", scenario.get("version")),
                "instance_count": 1,
                "template_weight": 1.0,
                "full_score": 100.0 * full_score,
                "dimension_scores": {d: 100.0 * v for d, v in dim_scores01.items()},
                "dimension_weights": dim_weights,
                "coverage_weight": 1.0,
            }],
            "dimensions": dim_objs,
            "mib_score": {
                "base_score": mib_score,
                "global_guardrail_penalty": 0.0,
                "final_score": mib_score,
                "official": False,
                "partial": True,
                "profile_eligible": False,
                "formula": "weighted_dimension_sum",
            },
            "dimension_weight_sum": min(1.0, sum(float(x.get("weight", 0.0)) for x in dim_objs)),
        },
        "causal_metrics": [{**m, "scope": "benchmark"} for m in metrics],
        "coverage": {
            "overall": 1.0,
            "profile_required": 0.0,
            "by_dimension": {d: 1.0 for d in dim_scores01},
            "missing_required_templates": [],
            "unsupported_required_templates": [],
            "partial_score_reason": "Single-Scenario development report; not an official profile score.",
        },
        "statistics": {
            "confidence_level": 0.95,
            "mib_score": {"value": mib_score, "n": 1},
        },
        "warnings": warnings,
        "provenance": {
            "generated_by": "MIB Reference Runner",
            "generator_version": __version__,
            "score_recomputed": True,
            "verification_status": "partially_verified",
        },
    }


def strip_extensions_for_report(run: dict[str, Any]) -> dict[str, Any]:
    """mib-report.schema RunResult is intentionally closed; drop runner-private fields."""
    allowed = {
        "run_id", "scenario_instance_id", "scenario_instance_version", "template_id",
        "template_version", "instance_seed", "condition", "ablation_id", "ablation_method",
        "ablation_tolerance", "repetition", "agent_seed", "status", "started_at", "completed_at",
        "reference_ablation_id", "adapter_contract", "session_isolation",
        "scenario_score", "penalty", "probe_results", "usage", "validity", "trace_ref", "warnings", "task_results",
    }
    result = {k: v for k, v in run.items() if k in allowed and v is not None}
    # ProbeResult is also closed; keep its allowed fields.
    p_allowed = {
        "probe_id", "probe_kind", "condition", "repetition", "outcome", "score", "weight",
        "dimensions", "evaluator_results", "failure_codes", "output_ref", "output_digest",
        "latency_ms", "usage", "counterfactual", "recurrence", "traps", "counterfactual_cross", "conditional_on", "unconditional_score",
    }
    result["probe_results"] = [
        {k: v for k, v in p.items() if k in p_allowed and v is not None}
        for p in result.get("probe_results", [])
    ]
    if result.get('warnings'):
        result['warnings'] = [w if isinstance(w, dict) else {'code': 'runner.warning', 'severity': 'warning', 'message': str(w), 'scope': 'run'}
                              for w in result['warnings']]
    return result


def validate_report(report: dict[str, Any], schema: dict[str, Any]) -> None:
    jsonschema.Draft202012Validator(schema).validate(report)


def verify_score(report: dict[str, Any], tolerance: float = 1e-9) -> dict[str, Any]:
    """Verify a supported report, returning diagnostics for incomplete evidence."""
    try:
        return _verify_score(report, tolerance)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
        return {"valid": False, "errors": [f"invalid report evidence: {exc}"]}


# Pack reports bound to ``measurement_kernel_digest`` rather than to every source file.
KERNEL_BOUND_VERSIONS = ("0.7.0", "0.7.1")


def session_budget_errors(run: dict[str, Any], profile: dict[str, Any]) -> list[str]:
    """A run must carry, and have applied, the session contract its Profile declares."""
    state = run.get("session_isolation")
    if not isinstance(state, dict):
        return []
    from .benchmark import session_run_options
    prefix = f"run {run.get('run_id')} session_isolation"
    options = session_run_options(profile)
    errors = []
    if state.get("mode") != options["session_isolation"]:
        errors.append(f"{prefix}: mode differs from the Profile")
    crossed = state.get("states", [])
    completed = (run.get("validity") or {}).get("runner_valid") is True
    if completed and options["session_isolation"] == "persisted_state" and len(crossed) != int(state.get("boundaries", 0)):
        errors.append(f"{prefix}: every boundary requires the size and fate of its state")
    over = [False] * len(crossed)
    for unit in ("bytes", "tokens"):
        cap = options.get(f"max_persisted_{unit}")
        if state.get(f"max_persisted_{unit}") != cap:
            errors.append(f"{prefix}: max_persisted_{unit} differs from the Profile")
        sizes = [int(s.get(unit, 0)) for s in crossed]
        if int(state.get(f"persisted_{unit}", 0)) != sum(sizes):
            errors.append(f"{prefix}: persisted_{unit} differs from the boundary states")
        if cap is not None:
            over = [seen or size > cap for seen, size in zip(over, sizes)]
    # A state misses the next session only when it is oversize or was never exported.
    if any(s["restored"] if large else not s["restored"] and s["bytes"] > 0 for s, large in zip(crossed, over)):
        errors.append(f"{prefix}: a boundary state was kept or dropped against the storage budget")
    if (state.get("budget_exceeded") is True) != any(over):
        errors.append(f"{prefix}: budget_exceeded disagrees with the boundary states")
    return errors


def _verify_score(report: dict[str, Any], tolerance: float) -> dict[str, Any]:
    """Recompute every aggregation layer the report carries (MIB-Specification §9.2).

    With ``results.runs`` present (internal reports) verification is ``full``:
    run scores from Probe results, Instance full/dimension scores and causal
    metrics from the paired runs, then Template, Dimension and MIB Score.  A
    redacted public report carries no runs, so its verification level is
    ``aggregates_only`` and says so.
    """
    if report.get("kind") == "MIBLearningLongitudinalReport":
        from .learning.benchmark import verify_report
        return verify_report(report)
    if report.get("kind") == "MIBMemoryBackendReport":
        from .backend_benchmark import verify_backend_report
        return verify_backend_report(report)
    if report.get("kind") == "MIBSameModelCalibrationReport":
        from .same_model_calibration import verify_same_model_report
        return verify_same_model_report(report)
    if report.get("kind") != "MIBReport":
        return {"valid": False, "errors": ["unsupported report kind"]}
    errors: list[str] = []
    if report.get("report_version") not in {"0.1.0", "0.1.1", "0.2.0", "0.3.0", "0.4.0", "0.5.0", "0.6.0", *KERNEL_BOUND_VERSIONS}:
        errors.append("unsupported report version")
    from .adapter_contract import verify_run_contract
    aggregates = report.get("aggregates", {})
    instance_rows = aggregates.get("scenario_instances", [])
    template_rows = aggregates.get("templates", [])
    dimension_rows = aggregates.get("dimensions", [])
    runs = (report.get("results") or {}).get("runs") or []
    level = "full" if runs else "aggregates_only"
    current_pack = report.get("report_version") in {"0.6.0", *KERNEL_BOUND_VERSIONS}
    if current_pack and not runs and (report.get("scope") == "internal" or report["results"].get("redacted") is not True):
        errors.append("unredacted pack report has no run evidence")
    instance_ids = [row['scenario_instance_id'] for row in instance_rows]
    if len(instance_ids) != len(set(instance_ids)):
        errors.append('duplicate Instance aggregates cannot count as independent evidence')
    run_units = [(r['scenario_instance_id'], r['repetition'], r['condition'], r.get('ablation_id')) for r in runs]
    if len(run_units) != len(set(run_units)):
        errors.append('duplicate condition/repetition runs cannot count as independent evidence')

    def close(a: float, b: float) -> bool:
        return abs(a - b) <= tolerance

    def same(actual, expected) -> bool:
        if isinstance(actual, bool) or isinstance(expected, bool):
            return type(actual) is type(expected) and actual == expected
        if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
            return math.isclose(actual, expected, abs_tol=tolerance, rel_tol=0)
        if isinstance(actual, dict) and isinstance(expected, dict):
            return set(actual) == set(expected) and all(same(actual[k], expected[k]) for k in actual)
        if isinstance(actual, list) and isinstance(expected, list):
            return len(actual) == len(expected) and all(same(a, b) for a, b in zip(actual, expected))
        return actual == expected

    def check(label, actual, expected):
        if not same(actual, expected):
            errors.append(f'{label}: differs from policy/evidence recomputation')

    run_checks: list[dict[str, Any]] = []
    instance_checks: list[dict[str, Any]] = []
    if runs:
        runs_by_iid: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in runs:
            errors.extend(verify_run_contract(r, required=report.get("report_version") in {"0.1.1", "0.4.0", "0.5.0", "0.6.0", *KERNEL_BOUND_VERSIONS}))
            recomputed = scenario_score_from_probes(r.get("probe_results", []))
            stored = float(r.get("scenario_score", 0.0))
            ok = close(recomputed, stored)
            run_checks.append({"run_id": r.get("run_id"), "stored": stored, "recomputed": recomputed, "valid": ok})
            if not ok:
                errors.append(f"run {r.get('run_id')}: stored={stored} recomputed={recomputed}")
            runs_by_iid[r["scenario_instance_id"]].append(r)
        if set(runs_by_iid) != set(instance_ids):
            errors.append("run and aggregate Instance coverage differ")

        # Reconstruct causal eligibility before using it to recompute metrics.
        # Report flags cannot turn an invalid lifecycle into causal evidence.
        from .scoring import validate_causal_pairs
        for iid, original in list(runs_by_iid.items()):
            rebuilt_runs = [{**r, "validity": dict(r.get("validity", {}))} for r in original]
            validate_causal_pairs(rebuilt_runs)
            for actual, expected in zip(original, rebuilt_runs):
                if actual.get("condition") != "full" and actual.get("validity", {}).get("causal_pair_valid") != expected.get("validity", {}).get("causal_pair_valid"):
                    errors.append(f"run {actual.get('run_id')}: causal validity differs from lifecycle/pair evidence")
            runs_by_iid[iid] = rebuilt_runs
        participant = report.get("efficiency", {}).get("participant_reported", {})
        if report.get("report_version") in {"0.4.0", "0.5.0", "0.6.0", *KERNEL_BOUND_VERSIONS}:
            expected_costs = [{"run_id": r["run_id"], "last_snapshot": r.get("adapter_contract", {}).get("reported_costs_last")} for r in runs]
            if participant.get("per_run_costs") != expected_costs or participant.get("total_cost") is not None or participant.get("accounting_complete") is not False:
                errors.append("participant reported cost summary differs from cumulative/unknown evidence")
            from .model_clients import TOKEN_BREAKDOWN_FIELDS
            from .benchmark import efficiency_summary
            efficiency = report.get("efficiency", {})
            if any(r.get("usage") for r in runs) or any(k in efficiency for k in ("token_breakdown", *TOKEN_BREAKDOWN_FIELDS)):
                rebuilt = efficiency_summary(runs)
                for key in ("token_breakdown", *TOKEN_BREAKDOWN_FIELDS):
                    check("efficiency." + key, efficiency.get(key), rebuilt.get(key))
                check("known_usage_subtotals", participant.get("known_usage_subtotals"),
                      rebuilt["participant_reported"].get("known_usage_subtotals"))
        for inst in instance_rows:
            iid = inst["scenario_instance_id"]
            rr = runs_by_iid.get(iid, [])
            full_runs = [r for r in rr if r.get("condition") == "full"]
            if not full_runs:
                errors.append(f"instance {iid}: no full runs in report")
                continue
            if current_pack and any(r["template_id"] != inst["template_id"] or r.get("instance_seed") != inst.get("instance_seed") for r in rr):
                errors.append(f"instance {iid}: aggregate Template or seed differs from its runs")
            recomputed_full = mean([float(r.get("scenario_score", 0.0)) for r in full_runs])
            ok = close(recomputed_full, float(inst["full_score"]))
            if not ok:
                errors.append(f"instance {iid} full_score: stored={inst['full_score']} recomputed={recomputed_full}")
            # Tolerances travel on the Run Artifacts, so no Scenario body is needed.
            kernel_bound = report.get("report_version") in KERNEL_BOUND_VERSIONS
            metrics_expected = paired_causal_metrics(rr) + full_run_metrics(full_runs, include_epistemic_calibration=kernel_bound)
            metrics_all = paired_causal_metrics(rr) + full_run_metrics(full_runs, include_epistemic_calibration=True)
            if current_pack:
                check(f'instance {iid} causal_metrics', inst.get('causal_metrics'), metrics_expected)
            recomputed_metrics = {m["name"]: float(m["value"]) for m in metrics_all}
            metric_ok = True
            for m in inst.get("causal_metrics", []):
                name = 'memory_related_error_rate' if m['name'] == 'memory_induced_error_rate' else m['name']
                rec = recomputed_metrics.get(name)
                if rec is None or not close(rec, float(m["value"])):
                    metric_ok = False
                    errors.append(f"instance {iid} causal metric {m['name']}: stored={m['value']} recomputed={rec}")
            stored_dims = inst.get("dimension_scores") or {}
            recomputed_dims = instance_dimension_scores(list(stored_dims), full_runs, metrics_expected)
            dims_ok = True
            for d, stored in stored_dims.items():
                rec = recomputed_dims.get(d)
                if rec is None or not close(rec, float(stored)):
                    dims_ok = False
                    errors.append(f"instance {iid} dimension {d}: stored={stored} recomputed={rec}")
            instance_checks.append({
                "scenario_instance_id": iid, "full_score_valid": ok,
                "causal_metrics_valid": metric_ok, "dimension_scores_valid": dims_ok,
            })

    # Template dimension scores must equal the mean of their Scenario Instance dimension scores.
    # Only canonical-rung Instances feed the capability score (MIB-Specification §8.3); the
    # canonical rung travels on the retention block, so a redacted report can still be verified.
    canonical_by_template = {r["template_id"]: r.get("canonical_rung") for r in report.get("retention") or []}
    by_template: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for inst in instance_rows:
        canonical = canonical_by_template.get(inst["template_id"])
        if canonical is not None and inst.get("rung") is not None and int(inst["rung"]) != int(canonical):
            continue
        by_template[inst["template_id"]].append(inst)
    template_checks = []
    for t in template_rows:
        tid = t["template_id"]
        insts = by_template.get(tid, [])
        for d, stored in (t.get("dimension_scores") or {}).items():
            vals = [float(i["dimension_scores"][d]) for i in insts if d in (i.get("dimension_scores") or {})]
            if not vals:
                continue
            recomputed = 100.0 * mean(vals)
            ok = close(recomputed, float(stored))
            template_checks.append({"template_id": tid, "dimension": d, "stored": float(stored), "recomputed": recomputed, "valid": ok})
            if not ok:
                errors.append(f"template {tid} dimension {d}: stored={stored} recomputed={recomputed}")

    # Dimension scores are weighted means of Template dimension scores using Scenario evidence weights.
    dimension_checks = []
    for drow in dimension_rows:
        d = drow["dimension"]
        rows = []
        for t in template_rows:
            if d not in (t.get("dimension_scores") or {}):
                continue
            w = float((t.get("dimension_weights") or {}).get(d, 0.0))
            if w > 0:
                rows.append((float(t["dimension_scores"][d]), w))
        recomputed = weighted_mean(rows) or 0.0
        stored = float(drow["score"])
        ok = close(recomputed, stored)
        dimension_checks.append({"dimension": d, "stored": stored, "recomputed": recomputed, "valid": ok})
        if not ok:
            errors.append(f"dimension {d}: stored={stored} recomputed={recomputed}")

    weighted = [(float(x["score"]), float(x["weight"])) for x in dimension_rows if float(x.get("weight", 0.0)) > 0]
    recomputed_base = weighted_mean(weighted) or 0.0
    stored_base = float(report["aggregates"]["mib_score"]["base_score"])
    if not close(recomputed_base, stored_base):
        errors.append(f"MIB base score: stored={stored_base} recomputed={recomputed_base}")

    penalty = float(report["aggregates"]["mib_score"].get("global_guardrail_penalty", 0.0))
    recomputed_final = max(0.0, recomputed_base - penalty)
    stored_final = float(report["aggregates"]["mib_score"]["final_score"])
    if not close(recomputed_final, stored_final):
        errors.append(f"MIB final score: stored={stored_final} recomputed={recomputed_final}")

    policy = report.get('evaluation_policy')
    if report.get('report_version') in {'0.3.0', '0.4.0', '0.5.0', '0.6.0', *KERNEL_BOUND_VERSIONS} and policy is None:
        errors.append('evaluation_policy: required for this report version')
    if policy is not None:
        from .aggregation import score_aggregates
        from .scoring import counterfactual_evidence, counterfactual_counts, retention_block
        profile, templates = policy['profile'], policy['templates']
        if report.get('report_version') == '0.7.1':
            for r in runs:
                errors.extend(session_budget_errors(r, profile))
        if report.get('report_version') in KERNEL_BOUND_VERSIONS:
            from .util import measurement_kernel_digest
            check('measurement_kernel_digest', policy.get('measurement_kernel_digest'), measurement_kernel_digest())
            rsd = policy.get('runner_source_digest')
            if not (isinstance(rsd, str) and len(rsd) == 71 and rsd.startswith('sha256:') and all(c in '0123456789abcdef' for c in rsd[7:])):
                errors.append('runner_source_digest: missing or malformed package provenance digest')
        elif report.get('report_version') == '0.6.0' or policy.get('runner_source_digest'):
            from .util import runner_source_digest
            check('runner_source_digest', policy.get('runner_source_digest'), runner_source_digest())
        check('benchmark.profile', report['benchmark']['profile'], {k: profile[k] for k in ['id', 'version']})
        check('benchmark.track', report['benchmark']['track'], profile.get('track', 'integrated_agent'))
        rebuilt = score_aggregates(instance_rows, templates, profile)
        strip_ci = lambda xs: [{k: v for k, v in x.items() if k != 'ci'} for x in xs]
        check('templates', strip_ci(template_rows), rebuilt['templates'])
        check('dimensions', strip_ci(dimension_rows), rebuilt['dimensions'])
        check('causal_metrics', strip_ci(report.get('causal_metrics', [])), rebuilt['causal_metrics'])
        check(
            'retention',
            report.get('retention', []),
            retention_block(
                instance_rows,
                profile.get('canonical_rung'),
                include_scale_invariant=(report.get('report_version') in KERNEL_BOUND_VERSIONS),
            ),
        )
        from .dependence import assess_dependence, joint_evidence
        dependence = assess_dependence(instance_rows, rebuilt['causal_metrics'], profile)
        check('memory_dependence', report.get('memory_dependence'), dependence)
        coverage = math.fsum(d['weight'] * d['coverage'] for d in rebuilt['dimensions'])
        eligible = coverage + 1e-12 >= float(profile.get('required_coverage', 1))
        check('coverage.overall', report.get('coverage', {}).get('overall'), coverage)
        if current_pack:
            check('coverage.by_dimension', report['coverage'].get('by_dimension'), {d['dimension']: d['coverage'] for d in rebuilt['dimensions']})
            check('coverage.profile_required', report['coverage'].get('profile_required'), float(profile.get('required_coverage', 1)))
            check('global_guardrail_penalty', penalty, 0)
        check('mib_score.partial', aggregates['mib_score'].get('partial'), not eligible)
        check('mib_score.profile_eligible', aggregates['mib_score'].get('profile_eligible'), eligible)
        failure_rate = float(report.get('execution', {}).get('execution_failure_rate', 0))
        official = bool(profile.get('official')) and eligible and (dependence['eligible'] is True if profile.get('memory_dependence') else True) and failure_rate <= float(profile.get('max_execution_failure_rate', 0))
        check('mib_score.official', aggregates['mib_score'].get('official'), official)
        stats_block = report.get('statistics', {})
        check('statistics.mib_score.value', stats_block.get('mib_score', {}).get('value'), rebuilt['score'])
        check('mib_score.ci', aggregates['mib_score'].get('ci'), stats_block.get('mib_score', {}).get('ci'))
        for group, items in [('dimensions', dimension_rows), ('causal_metrics', report.get('causal_metrics', []))]:
            key = 'dimension' if group == 'dimensions' else 'name'
            intervals = {x[key]: x.get('ci') for x in stats_block.get(group, [])}
            for row in items:
                check(group + '.ci', row.get('ci'), intervals.get(row[key]))
        if runs:
            attempts = sum(len(r.get('probe_results', [])) for r in runs)
            failures = sum(p.get('outcome') == 'execution_failure' for r in runs for p in r.get('probe_results', []))
            check('execution.failure_rate', failure_rate, failures / attempts if attempts else 0.0)
            if current_pack:
                execution = report['execution']
                check('execution.scheduled_runs', execution.get('scheduled_runs'), len(runs))
                check('execution.completed_runs', execution.get('completed_runs'), sum(r['status'] in {'succeeded', 'failed'} for r in runs))
                check('execution.scheduled_probe_attempts', execution.get('scheduled_probe_attempts'), attempts)
                check('execution.execution_failed_probe_attempts', execution.get('execution_failed_probe_attempts'), failures)
                template_dimensions = {t['id']: t['dimensions'] for t in templates}
            for inst in instance_rows:
                rr = runs_by_iid.get(inst['scenario_instance_id'], [])
                valid, pair_ids, notes = validate_causal_pairs(rr)
                if not valid and any(not n.startswith('runner invalid:') for n in notes):
                    errors.append(f'causal pairing: {notes}')
                check('dependence_evidence', inst.get('dependence_evidence', []), counterfactual_evidence(rr))
                if report.get('report_version') in {'0.5.0', '0.6.0', *KERNEL_BOUND_VERSIONS}:
                    check('joint_dependence_evidence', inst.get('joint_dependence_evidence'), joint_evidence(rr))
                    if any('counterfactual_plan' not in r.get('validity', {}) for r in rr):
                        errors.append('missing frozen counterfactual plan')
                check('counterfactual_counts', inst.get('counterfactual_counts', {}), counterfactual_counts(rr))
                if current_pack and rr:
                    from .scoring import condition_scores, session_isolation_summary
                    full = [r for r in rr if r['condition'] == 'full']
                    check('instance.condition_scores', inst.get('condition_scores'), condition_scores(rr))
                    check('instance.dimension_scores', inst.get('dimension_scores'),
                          instance_dimension_scores(template_dimensions[inst['template_id']], full, inst.get('causal_metrics', [])))
                    check('instance.causal_pair_ids', inst.get('causal_pair_ids'), pair_ids)
                    check('instance.repetitions', inst.get('repetitions'), len(full))
                    check('execution.repetitions_policy', execution.get('repetitions_policy'), {'per_instance': len(full)})
                    session = session_isolation_summary(full) if any(r.get('session_isolation') for r in full) else None
                    check('instance.session_isolation', inst.get('session_isolation'), session)
            boot = report.get('statistics', {}).get('bootstrap')
            if boot and int(boot.get('resamples', 0)):
                from .benchmark import hierarchical_bootstrap
                stats = hierarchical_bootstrap(templates=templates, runs_by_instance=runs_by_iid, profile=profile,
                    resamples=int(boot['resamples']), seed=boot['seed'], confidence_level=report['statistics']['confidence_level'])
                stats['mib_score']['value'] = rebuilt['score']
                check('statistics', report['statistics'], stats)

    return {
        "valid": not errors,
        "verification_level": level,
        "stored_base_score": stored_base,
        "recomputed_base_score": recomputed_base,
        "stored_final_score": stored_final,
        "recomputed_final_score": recomputed_final,
        "difference": recomputed_base - stored_base,
        "run_checks": run_checks,
        "instance_checks": instance_checks,
        "template_checks": template_checks,
        "dimension_checks": dimension_checks,
        "errors": errors,
    }
