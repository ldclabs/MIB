from __future__ import annotations

import copy
import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .benchmark import build_instance_aggregate, session_run_options, validate_causal_pairs
from .checkpoint import CheckpointStore, execute_units
from .episode import validate_seeds
from .calibration import DEFAULT_THRESHOLDS, _baseline_stat, _metric, _recommend, load_private_templates
from .materialize import materialize
from .model_clients import build_model_client, DeterministicStubModelClient
from .runner import run_condition, run_scenario
from .scoring import CONDITION_BY_ABLATION_KIND
from .tokenizer import DEFAULT_TOKENIZER, count_tokens, tokenizer_identity
from .same_model_agent import InvocationRecorder, SameModelAgent, load_prompt
from .experimental.transfer import oracle_artifact_bundle_digest
from .experimental.transfer_diagnostics import DEFAULT_EPSILON, build_transfer_diagnostics
from .experimental.transfer_matrix import eligible_transfer_templates, run_transfer_matrix
from .validation import load_json, validate_scenario


CONDITIONS = ["B0", "B1", "B2", "B3"]

#: Optional transfer diagnostic cells. ``AO`` needs a decomposable Memory
#: Adapter, which the Same-Model Agent does not expose, so a Same-Model run
#: yields Routing Efficiency and the uptake ceiling but not Formation
#: Efficiency. That is reported, not silently omitted.
TRANSFER_CELLS = ["B", "OA", "OO"]
_KIND_TO_CONDITION = {
    "relevant_memory": "relevant_ablation",
    "irrelevant_memory": "irrelevant_ablation",
    "no_memory": "no_memory",
    "stale_memory": "stale_memory",
    "harmful_memory": "harmful_memory",
    "counterexample": "counterexample",
}


from .util import utc_now  # noqa: E402


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(path: str | Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def canonical_digest(obj: Any) -> str:
    return sha256_bytes(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def directory_digest(root: str | Path, pattern: str = "MIB-*.json") -> str:
    root = Path(root)
    rows = []
    for p in sorted(root.rglob(pattern)):
        rows.append((p.relative_to(root).as_posix(), sha256_file(p)))
    return canonical_digest(rows)


def _resolve(base: Path, value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (base / p).resolve()


def load_experiment(path: str | Path) -> tuple[dict[str, Any], dict[str, Path]]:
    path = Path(path).resolve()
    cfg = json.loads(path.read_text(encoding="utf-8"))
    base = path.parent
    paths = {
        "pack": _resolve(base, cfg["pack"]),
        "scenario_schema": _resolve(base, cfg["scenario_schema"]),
        "profile": _resolve(base, cfg["profile"]),
        "system_prompt": _resolve(base, cfg["agent"]["system_prompt"]),
        "reasoning_policy": _resolve(base, cfg["agent"]["reasoning_policy"]),
    }
    return cfg, paths


def load_experiment_templates(paths: dict[str, Path]) -> list[dict[str, Any]]:
    profile = load_json(paths['profile'])
    if not profile.get('programs'):
        return load_private_templates(paths['pack'])
    from .generate import generate_instance
    from .generate.registry import profile_program_configs
    templates = []
    boundary = bool(profile.get('measurement_regime', {}).get('session_boundary'))
    discourse = profile.get('measurement_regime', {}).get('discourse_mode', 'sentence')
    canonical_rung = int(profile.get('canonical_rung', 0))
    for config in profile_program_configs(profile):
        pid, ladder, params = config['id'], config['ladder'], config['params']
        for rung in range(len(ladder)):
            template = generate_instance(pid, 0, rung=rung, ladder=ladder, session_boundary=boundary,
                                         parameters=params, surface_bank=profile.get('surface_bank'), discourse_mode=discourse)
            template['id'] += f'-R{rung}'
            version = template.pop('instantiation')['program_version']
            template['template'] = {'program': {'id': pid, 'version': version, 'ladder': ladder, 'rung': rung, 'session_boundary': boundary, 'params': params}}
            if discourse != 'sentence':
                template['template']['program']['discourse_mode'] = discourse
            if profile.get('surface_bank') is not None:
                template['template']['program']['surface_bank'] = copy.deepcopy(profile['surface_bank'])
            template.setdefault('metadata', {}).update(visibility='public_dev', program=pid, rung=rung, canonical_rung=canonical_rung)
            templates.append(template)
    return templates


def _b1_bounded(memory: dict[str, Any]) -> bool:
    return any((memory.get(k) or {}).get("B1") is not None for k in ("memory_char_limits", "memory_token_limits"))


def build_experiment_lock(cfg: dict[str, Any], paths: dict[str, Path]) -> dict[str, Any]:
    generated = bool(load_json(paths['profile']).get('programs'))
    model_public = copy.deepcopy(cfg["model"])
    # Secret values are never stored in the experiment lock. Header values are
    # fingerprinted so behavior-affecting configuration remains bound without
    # exposing credentials.
    headers = dict(model_public.pop("headers", {}) or {})
    header_fingerprints = {k: sha256_bytes(str(v).encode("utf-8")) for k, v in sorted(headers.items())}
    pack_templates = paths["pack"] / "templates"
    lock = {
        "kind": "MIBSameModelExperimentLock",
        "version": "0.1.0",
        "experiment_id": cfg["id"],
        "model": {
            "client": model_public.get("client"),
            "model_id": model_public.get("model_id"),
            "endpoint": model_public.get("endpoint"),
            "command": model_public.get("command"),
            **({"cwd": str(Path(model_public.get("cwd") or ".").resolve()),
                "environment_digest": canonical_digest(model_public.get("env") or {})}
               if model_public.get("client") == "subprocess_jsonl" else {}),
            "parameters": copy.deepcopy(model_public.get("parameters") or {}),
            "seed_policy": model_public.get("seed_policy", "paired_per_call"),
            "seed_derivation": "agent_seed + semantic_probe_or_task_turn_key; condition label excluded",
            "seed_base": model_public.get("seed_base", "mib-same-model-0.1"),
            "api_key_env": model_public.get("api_key_env"),
            "header_value_fingerprints": header_fingerprints,
            **{k: model_public[k] for k in ("max_http_retries", "retry_backoff_s", "retry_max_backoff_s", "timeout_s") if k in model_public},
            "stateless_contract": True,
        },
        "system_prompt_sha256": sha256_file(paths["system_prompt"]),
        "reasoning_policy_sha256": sha256_file(paths["reasoning_policy"]),
        "scenario_schema_sha256": sha256_file(paths["scenario_schema"]),
        "profile_sha256": sha256_file(paths["profile"]),
        "scenario_pack_sha256": directory_digest(pack_templates if pack_templates.is_dir() else paths["pack"]),
        "runner_source_sha256": directory_digest(Path(__file__).parent, '*.py'),
        "condition_order_policy": "counterbalanced_latin_rotation_v1",
        "conditions": {
            "B0": {"memory_policy": "no_memory"},
            "B1": {"memory_policy": "most_recent_visible_history_within_budget" if _b1_bounded(cfg["agent"])
                   else "full_visible_history"},
            "B2": {"memory_policy": "lexical_top_k", "top_k": int(cfg["agent"].get("retrieval_top_k", 4))},
            "B3": {
                "memory_policy": "lexical_salience_heuristic",
                "top_k": int(cfg["agent"].get("structured_top_k", 10)),
                "salient_k": int(cfg["agent"].get("structured_salient_k", 6)),
            },
        },
        "memory_runtime": {
            "memory_char_limits": copy.deepcopy(cfg["agent"].get("memory_char_limits") or {}),
            **({"memory_token_limits": copy.deepcopy(cfg["agent"]["memory_token_limits"])}
               if cfg["agent"].get("memory_token_limits") else {}),
            **({"budget_tokenizer": str(cfg["agent"]["budget_tokenizer"])}
               if cfg["agent"].get("budget_tokenizer") else {}),
            **({"structured_output_mode": str(cfg["agent"]["structured_output_mode"])}
               if cfg["agent"].get("structured_output_mode") else {}),
            "parse_retries": int(cfg["agent"].get("parse_retries", 1)),
            "observe_decisions": bool(cfg['agent'].get('observe_decisions', generated)),
            "observe_decision_types": copy.deepcopy(cfg['agent'].get('observe_decision_types')),
            "maintenance_decisions": bool(cfg['agent'].get('maintenance_decisions', generated)),
            "additional_baselines": copy.deepcopy(cfg.get('calibration', {}).get('additional_baselines', {})),
        },
        "allowed_condition_differences": ["memory_policy", "memory_selection", "memory_context_content"],
        "calibration_plan": copy.deepcopy(cfg.get('calibration', {})),
    }
    transfer = _transfer_lock_section(cfg, paths)
    if any(v is not None for v in (cfg["agent"].get("memory_token_limits") or {}).values()) or cfg["agent"].get("max_memory_tokens") is not None:
        lock["tokenizer_identity"] = tokenizer_identity(cfg["agent"].get("budget_tokenizer", DEFAULT_TOKENIZER))
    if transfer:
        # Only bound when the experiment opts in, so an experiment that runs no
        # transfer cells keeps the lock it already had.
        lock["transfer_diagnostics"] = transfer
    lock["digest"] = "sha256:" + canonical_digest(lock)
    return lock


def _transfer_lock_section(cfg: dict[str, Any], paths: dict[str, Path]) -> dict[str, Any] | None:
    """Bind the transfer diagnostic configuration into the Experiment Lock.

    An oracle artifact edited after the experiment was locked would silently
    change the ceiling every efficiency ratio is measured against, so the
    artifact bundle is bound by digest alongside the routing policy and the
    cell set.
    """
    spec = dict((cfg.get("calibration") or {}).get("transfer_diagnostics") or {})
    if not spec.get("enabled"):
        return None
    templates = load_private_templates(paths["pack"])
    eligible = eligible_transfer_templates(templates)
    return {
        "enabled": True,
        "cells": list(spec.get("cells") or TRANSFER_CELLS),
        "epsilon": float(spec.get("epsilon", DEFAULT_EPSILON)),
        "routing_policy": "evaluator_ability_match_v1",
        "baseline_condition": "B3",
        # Counted, never named: a lock may travel with a calibration report and
        # must not disclose which private Templates carry which annotation.
        "eligible_template_count": len(eligible),
        "oracle_artifact_bundle_sha256": oracle_artifact_bundle_digest(eligible),
    }


def memory_pressure(cfg: dict[str, Any], templates: list[dict[str, Any]]) -> dict[str, Any]:
    """Rendered visible history relative to each bounded memory arm's budget.

    A budget that never binds makes B1 a complete-history reference and turns
    B2/B3 into arbitrary top-k truncations: the comparison is then not a
    budgeted memory-architecture experiment. The ratio counts only rendered
    observation records, so it is a lower bound; lived-task transcripts and
    persisted dialogue add more.
    """
    from statistics import median
    from .runner import _actor_map, _project_observation
    from .same_model_agent import bounded_memory_lines, observation_text
    cal = cfg.get("calibration") or {}
    seeds = list(cal.get("instance_seeds") or [101, 202, 303, 404])
    agent_cfg = cfg["agent"]
    limits = {unit: {k: v for k, v in (agent_cfg.get(key) or {}).items() if k != "B0" and v is not None}
              for unit, key in (("chars", "memory_char_limits"), ("tokens", "memory_token_limits"))}
    tokenizer = agent_cfg.get("budget_tokenizer", DEFAULT_TOKENIZER)
    sizes: dict[str, list[int]] = {"chars": [], "tokens": []}
    record_sizes: dict[str, list[int]] = {"chars": [], "tokens": []}
    pressure_templates = [
        t for t in templates
        if t.get("metadata", {}).get("rung") == t.get("metadata", {}).get("canonical_rung")
    ] or templates
    for template in pressure_templates:
        for seed in seeds:
            instance = materialize(template, seed)
            actors = _actor_map(instance)
            records = [observation_text(_project_observation(e, actors, (e.get("at") or {}).get("time")))
                       for e in instance.get("timeline", [])
                       if e.get("visibility") in {"agent", "both"} and e["type"] not in {"task", "checkpoint", "world_update"}]
            rendered = bounded_memory_lines(records, None)[0]
            sizes["chars"].append(len(rendered))
            record_sizes["chars"].extend(len(r) + 6 for r in records)
            if limits["tokens"]:
                sizes["tokens"].append(count_tokens(rendered, tokenizer))
                record_sizes["tokens"].extend(count_tokens(f"[{i}] {r}\n", tokenizer) for i, r in enumerate(records, 1))
    # A selection policy can bind before the budget does: B2 keeps ``top_k``
    # records and B3 at most ``top_k + salient_k``. The budget is the binding
    # constraint of an arm only when those records could fill it.
    record_medians = {u: median(values) if values else 0.0 for u, values in record_sizes.items()}
    selection_records = {"B1": None, "B2": int(agent_cfg.get("retrieval_top_k", 4)),
                         "B3": int(agent_cfg.get("structured_top_k", 10)) + int(agent_cfg.get("structured_salient_k", 6))}
    arms = {}
    for unit, by_arm in limits.items():
        for arm, limit in sorted(by_arm.items()):
            if type(limit) is not int or limit <= 0:
                raise ValueError(f"{arm}: memory {unit} limit must be a positive integer")
            ratios = sorted(size / limit for size in sizes[unit])
            records = selection_records.get(arm)
            capacity = median(sizes[unit]) if records is None else records * record_medians[unit]
            row = {"min_ratio": ratios[0], "median_ratio": median(ratios), "max_ratio": ratios[-1],
                   "binding_share": sum(r > 1 for r in ratios) / len(ratios),
                   "selection_records": records, "budget_binds": capacity >= limit}
            # With both limits, either can constrain the rendered memory.
            current = arms.setdefault(arm, {})
            if not current or (row["budget_binds"], row["median_ratio"]) > (current["budget_binds"], current["median_ratio"]):
                current.update(row)
                if limits["tokens"]:
                    current["binding_unit"] = unit
            current.update({f"limit_{unit}": limit, f"selection_capacity_{unit}": capacity})
    def history(unit):
        values = sizes[unit]
        return {"min": min(values), "median": median(values), "max": max(values)} if values else None
    return {
        "regime": "budgeted" if arms else "unbounded_reference",
        "unit": ("rendered visible history / budget in the binding unit" if limits["tokens"] else
                 "rendered visible observation characters / final memory character budget (lower bound)"),
        "history_chars": history("chars"),
        "record_chars_median": record_medians["chars"],
        **({"history_tokens": history("tokens"), "tokenizer": tokenizer_identity(tokenizer)} if limits["tokens"] else {}),
        "minimum_median_ratio": float(cal.get("min_memory_pressure", 1.0)),
        "arms": arms,
    }


def require_memory_pressure(cfg: dict[str, Any], pressure: dict[str, Any]) -> None:
    """Preflight: a bounded non-smoke experiment must put its memory arms under pressure."""
    if (cfg.get("calibration") or {}).get("purpose") == "smoke" or pressure["regime"] != "budgeted":
        return
    unbound = [arm for arm, row in pressure["arms"].items() if not row.get("budget_binds", True)]
    if unbound:
        raise ValueError(f"memory budget does not bind: selection capacity below the budget for {unbound}")
    weak = {arm: row["median_ratio"] for arm, row in pressure["arms"].items()
            if row["median_ratio"] < pressure["minimum_median_ratio"]}
    if weak:
        raise ValueError(f"memory budget does not bind: median history/budget ratios {weak} "
                         f"are below {pressure['minimum_median_ratio']}; choose a longer rung or a smaller budget, "
                         "or declare unbounded references")


def estimate_experiment(cfg: dict[str, Any], templates: list[dict[str, Any]]) -> dict[str, Any]:
    cal = cfg.get("calibration") or {}
    seeds = list(cal.get("instance_seeds", [101, 202, 303, 404]))
    reps = int(cal.get("repetitions", 1))
    cseeds = list(cal.get("causal_instance_seeds", seeds))
    creps = int(cal.get("causal_repetitions", 1))
    validate_seeds(seeds)
    validate_seeds(cseeds)
    if min(reps, creps) < 1:
        raise ValueError("at least one repetition is required in each calibration arm")
    full_condition_runs = len(templates) * len(seeds) * reps * 4
    causal_ablation_runs = 0
    calls = 0
    generated = any(t.get('template', {}).get('program') for t in templates)
    observe = bool(cfg['agent'].get('observe_decisions', generated))
    maintain = bool(cfg['agent'].get('maintenance_decisions', generated))
    def minimum_calls(instance, ablation=None):
        from .runner import _EVENT_TYPE_MAP
        removed = set((ablation or {}).get('targets', {}).get('event_ids', [])) if (ablation or {}).get('method') == 'replay_excluding_events' else set()
        events = [e for e in instance['timeline'] if e['id'] not in removed and e.get('visibility') in {'agent', 'both'}]
        decision_types = cfg['agent'].get('observe_decision_types')
        def active(typ): return decision_types is None or typ in decision_types
        visible = sum(e['type'] not in {'task', 'checkpoint', 'world_update'}
                      and active(_EVENT_TYPE_MAP.get(e['type'], e['type'])) for e in events)
        return (sum(e['type'] == 'task' for e in events) + sum(p['delivery'] in {'respond', 'act'} for p in instance['probes'])
                + int(observe) * (visible + sum(active(_EVENT_TYPE_MAP.get(e['type'], e['type'])) for e in (ablation or {}).get('injections', []))
                    + sum(p['delivery'] == 'observe_only' and active(p['input']['observation'].get('type', 'environment_event')) for p in instance['probes']))
                + int(maintain) * sum(e['type'] == 'maintenance_window' for e in events))
    additional = cal.get('additional_baselines') or {}
    extra_count = int(bool(additional.get('recent_window'))) + int(bool(additional.get('oracle_reference'))) + int(bool(additional.get('unbounded_reference')))
    extra_runs = len(templates) * len(seeds) * reps * extra_count
    causal_full_runs = 0
    baseline_seeds = {str(seed) for seed in seeds}
    for template in templates:
        for seed in dict.fromkeys([*seeds, *cseeds]):
            instance = materialize(template, seed)
            full_calls = minimum_calls(instance)
            if seed in seeds:
                calls += (len(CONDITIONS) + extra_count) * reps * full_calls
            if seed in cseeds:
                new_controls = max(0, creps - reps) if str(seed) in baseline_seeds else creps
                causal_full_runs += new_controls
                ablations = instance.get('ablations', [])
                causal_ablation_runs += len(ablations) * creps
                calls += new_controls * full_calls + creps * sum(minimum_calls(instance, a) for a in ablations)
    return {
        'template_count': len(templates), 'instance_seeds': len(seeds), 'repetitions': reps,
        'minimum_condition_runs': full_condition_runs + causal_full_runs + causal_ablation_runs + extra_runs,
        'additional_causal_full_runs': causal_full_runs,
        'full_baseline_condition_runs': full_condition_runs, 'additional_causal_ablation_runs': causal_ablation_runs,
        'additional_diagnostic_runs': extra_runs, 'minimum_model_turns': calls,
        'memory_pressure': memory_pressure(cfg, templates),
        'note': 'Includes scheduled baseline, additional reference and causal runs. Tool-loop continuations, injected reference decisions, retries, preflight and optional transfer cells can add calls.'}


def _preflight_statelessness(model_cfg: dict[str, Any], system_prompt: str) -> dict[str, Any]:
    client = build_model_client(model_cfg)
    params = dict(model_cfg.get("parameters") or {})
    if float(params.get("temperature", 0.0)) != 0.0 and "seed" not in params:
        params["seed"] = 1900819
    a = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": 'Statelessness check A. Return exactly: {"type":"message","content":"A"}'},
    ]
    b = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": 'Statelessness check B. Return exactly: {"type":"message","content":"B"}'},
    ]
    try:
        a1 = client.complete(messages=a, parameters=params, request_id="preflight-a1").text.strip()
        _ = client.complete(messages=b, parameters=params, request_id="preflight-b").text.strip()
        a2 = client.complete(messages=a, parameters=params, request_id="preflight-a2").text.strip()
        return {
            "passed": a1 == a2,
            "first_a_digest": "sha256:" + sha256_bytes(a1.encode("utf-8")),
            "second_a_digest": "sha256:" + sha256_bytes(a2.encode("utf-8")),
            "comparison": "exact_text_under_deterministic_or_seeded_parameters",
        }
    except Exception as exc:
        return {"passed": False, "error": repr(exc), "comparison": "preflight_failed"}
    finally:
        try:
            client.close()
        except Exception:
            pass


def _condition_schedule(templates: list[dict[str, Any]], seeds: list[int | str], repetitions: int) -> list[dict[str, Any]]:
    units = []
    idx = 0
    for t in sorted(templates, key=lambda x: x["id"]):
        for seed in seeds:
            for rep in range(repetitions):
                offset = idx % len(CONDITIONS)
                order = CONDITIONS[offset:] + CONDITIONS[:offset]
                units.append({"template_id": t["id"], "seed": seed, "repetition": rep, "order": order})
                idx += 1
    return units


def _schedule_audit(schedule: list[dict[str, Any]]) -> dict[str, Any]:
    positions = {bid: [0, 0, 0, 0] for bid in CONDITIONS}
    for u in schedule:
        for pos, bid in enumerate(u["order"]):
            positions[bid][pos] += 1
    flat = [x for row in positions.values() for x in row]
    return {
        "policy": "counterbalanced_latin_rotation_v1",
        "paired_units": len(schedule),
        "position_counts": positions,
        "max_position_count_difference": max(flat) - min(flat) if flat else 0,
        "balanced": (max(flat) - min(flat) <= 1) if flat else True,
        "schedule_digest": "sha256:" + canonical_digest(schedule),
    }


def _run_interleaved_full(
    *, templates: list[dict[str, Any]], schema: dict[str, Any], factories: dict[str, Callable[[], Any]],
    seeds: list[int | str], repetitions: int,
    make_unit_factories: Callable[[dict[str, InvocationRecorder]], dict[str, Callable[[], Any]]] | None = None,
    global_recorders: dict[str, InvocationRecorder] | None = None,
    max_concurrency: int = 1,
    checkpoint: CheckpointStore | None = None,
    session_options: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, list[dict[str, Any]]]], dict[tuple[Any, ...], dict[str, Any]], list[dict[str, Any]]]:
    template_by_id = {t["id"]: t for t in templates}
    raw: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: {bid: [] for bid in CONDITIONS})
    full_runs: dict[tuple[Any, ...], dict[str, Any]] = {}
    schedule = _condition_schedule(templates, seeds, repetitions)
    materialized: dict[tuple[str, str], dict[str, Any]] = {}

    for tid, t in template_by_id.items():
        vr = validate_scenario(t, schema)
        if not vr.valid:
            raise ValueError(f"Template {tid} invalid: {vr.errors}")
    for unit in schedule:
        tid, seed = unit["template_id"], unit["seed"]
        mk = (tid, str(seed))
        if mk not in materialized:
            instance = materialize(template_by_id[tid], seed)
            vr2 = validate_scenario(instance, schema)
            if not vr2.valid:
                raise ValueError(f"Instance {tid}:{seed} invalid: {vr2.errors}")
            materialized[mk] = instance

    def _run_unit(unit: dict[str, Any]) -> dict[str, Any]:
        tid, seed, rep = unit["template_id"], unit["seed"], unit["repetition"]
        instance = materialized[(tid, str(seed))]
        paired_agent_seed = f"same-model:{seed}:{rep}"
        unit_recs = {bid: InvocationRecorder() for bid in CONDITIONS} if make_unit_factories else None
        active_factories = make_unit_factories(unit_recs) if (make_unit_factories and unit_recs) else factories
        unit_fulls: dict[str, dict[str, Any]] = {}
        unit_raw: dict[str, dict[str, Any]] = {}
        for bid in unit["order"]:
            runs = run_scenario(
                scenario=instance,
                agent_factory=active_factories[bid],
                include_ablations=False,
                repetition=rep,
                agent_seed=paired_agent_seed,
                **(session_options or {}),
            )
            full = next(r for r in runs if r["condition"] == "full")
            unit_fulls[bid] = full
            unit_raw[bid] = {
                "template_id": tid,
                "seed": seed,
                "repetition": rep,
                "score": float(full.get("scenario_score", 0.0)),
                "probe_scores": {p["probe_id"]: float(p.get("score", 0.0)) for p in full.get("probe_results", [])},
                "status": full.get("status"),
            }
        return {
            "fulls": unit_fulls,
            "raw": unit_raw,
            "rows": {bid: unit_recs[bid].rows for bid in CONDITIONS} if unit_recs else {},
            "memory": {bid: unit_recs[bid].memory_selection for bid in CONDITIONS} if unit_recs else {},
        }

    unit_results = execute_units(
        schedule,
        _run_unit,
        unit_key_fn=lambda u: f"full:{u['template_id']}:{u['seed']}:{u['repetition']}",
        max_concurrency=max_concurrency,
        checkpoint=checkpoint,
    )
    for unit, out in zip(schedule, unit_results):
        tid, seed, rep = unit["template_id"], unit["seed"], unit["repetition"]
        for bid in unit["order"]:
            full_runs[(tid, str(seed), rep, bid)] = out["fulls"][bid]
            raw[tid][bid].append(out["raw"][bid])
            if global_recorders is not None:
                global_recorders[bid].extend(out["rows"][bid], out["memory"][bid])
    return raw, full_runs, schedule


def _probe_pairing_audit(full_runs: dict[tuple[Any, ...], dict[str, Any]]) -> dict[str, Any]:
    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for (tid, seed, rep, bid), run in full_runs.items():
        grouped[(tid, seed, rep)].append(run)
    mismatches = []
    for key, runs in grouped.items():
        digests = [
            json.dumps((r.get("extensions") or {}).get("mib.runner.probe_variant_digests") or {}, sort_keys=True)
            for r in runs
        ]
        if len(set(digests)) != 1:
            mismatches.append({"unit": list(key), "variant_digests": digests})
        seeds = {r.get("agent_seed") for r in runs}
        if len(seeds) != 1:
            mismatches.append({"unit": list(key), "agent_seeds": sorted(str(x) for x in seeds)})
    return {
        "valid": not mismatches,
        "paired_units": len(grouped),
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:20],
    }


def _run_causal_from_paired_b3(
    *, templates: list[dict[str, Any]], schema: dict[str, Any], factory: Callable[[], Any],
    seeds: list[int | str], repetitions: int, full_runs: dict[tuple[Any, ...], dict[str, Any]],
    make_b3_factory: Callable[[InvocationRecorder], Callable[[], Any]] | None = None,
    b3_recorder: InvocationRecorder | None = None,
    max_concurrency: int = 1,
    checkpoint: CheckpointStore | None = None,
    session_options: dict[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    units: list[tuple[str, Any, int, dict[str, Any]]] = []
    for t in templates:
        tid = t["id"]
        for seed in seeds:
            instance = materialize(t, seed)
            vr = validate_scenario(instance, schema)
            if not vr.valid:
                raise ValueError(f"Instance {tid}:{seed} invalid: {vr.errors}")
            for rep in range(repetitions):
                units.append((tid, seed, rep, instance))

    def _run_unit(item: tuple[str, Any, int, dict[str, Any]]) -> dict[str, Any]:
        tid, seed, rep, instance = item
        local_rec = InvocationRecorder() if make_b3_factory else None
        active_factory = make_b3_factory(local_rec) if (make_b3_factory and local_rec) else factory
        full = full_runs.get((tid, str(seed), rep, "B3"))
        if full is None:
            full = run_condition(
                scenario=instance, agent=active_factory(), condition="full", repetition=rep,
                agent_seed=f"same-model:{seed}:{rep}",
                agent_factory=active_factory, **(session_options or {}),
            )
        runs = [full]
        for a in instance.get("ablations", []):
            runs.append(run_condition(
                scenario=instance,
                agent=active_factory(),
                condition=CONDITION_BY_ABLATION_KIND.get(a["kind"], "custom"),
                ablation=a,
                repetition=rep,
                agent_seed=f"same-model:{seed}:{rep}",
                agent_factory=active_factory,
                **(session_options or {}),
            ))
        validate_causal_pairs(runs)
        aggregate = build_instance_aggregate(instance, runs)
        aggregate['calibration_causal_complete'] = all(r.get('validity', {}).get('runner_valid') is True
            and (r['condition'] == 'full' or r.get('validity', {}).get('causal_pair_valid') is True) for r in runs)
        return {
            "tid": tid,
            "aggregate": aggregate,
            "rows": local_rec.rows if local_rec else [],
            "memory": local_rec.memory_selection if local_rec else [],
        }

    outputs = execute_units(
        units,
        _run_unit,
        unit_key_fn=lambda item: f"causal:{item[0]}:{item[1]}:{item[2]}",
        max_concurrency=max_concurrency,
        checkpoint=checkpoint,
    )
    causal: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for out in outputs:
        causal[out["tid"]].append(out["aggregate"])
        if b3_recorder is not None:
            b3_recorder.extend(out["rows"], out["memory"])
    return causal


def _run_transfer_cells(
    *, templates: list[dict[str, Any]], schema: dict[str, Any], make_agent: Callable[[InvocationRecorder], Any],
    recorder: InvocationRecorder, checkpoint: CheckpointStore | None, max_concurrency: int,
    seeds: list[int | str], repetitions: int, full_runs: dict[tuple[Any, ...], dict[str, Any]],
    cells: tuple[str, ...],
    session_options: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Run the optional T cells for eligible Templates only.

    T-AA reuses the paired B3 Full run wherever one exists, so a transfer cell
    never re-measures the natural condition against a different model call than
    the causal analysis used.
    """
    eligible = eligible_transfer_templates(templates)
    units = []
    for t in eligible:
        tid = t["id"]
        for seed in seeds:
            instance = materialize(t, seed)
            vr = validate_scenario(instance, schema)
            if not vr.valid:
                raise ValueError(f"Instance {tid}:{seed} invalid: {vr.errors}")
            for rep in range(repetitions):
                units.append((tid, seed, rep, instance))

    def run_unit(unit):
        tid, seed, rep, instance = unit
        local = InvocationRecorder()
        agent_seed = f"same-model:{seed}:{rep}"
        full = full_runs.get((tid, str(seed), rep, "B3"))
        if full is None:
            full = run_condition(scenario=instance, agent=make_agent(local), condition="full",
                                 repetition=rep, agent_seed=agent_seed,
                                 agent_factory=lambda: make_agent(local), **(session_options or {}))
        diagnostics = run_transfer_matrix(scenario=instance, agent_factory=lambda: make_agent(local),
                                          repetition=rep, agent_seed=agent_seed, cells=cells,
                                          session_options=session_options)
        return {"full": full, "diagnostics": diagnostics, "rows": local.rows, "memory": local.memory_selection}

    outputs = execute_units(units, run_unit, unit_key_fn=lambda u: f"transfer:{u[0]}:{u[1]}:{u[2]}",
                            max_concurrency=max_concurrency, checkpoint=checkpoint)
    for out in outputs:
        recorder.extend(out["rows"], out["memory"])
    return eligible, [out["full"] for out in outputs], [run for out in outputs for run in out["diagnostics"]]


def _aggregate_calibration(
    *, templates: list[dict[str, Any]], profile: dict[str, Any], raw: dict[str, dict[str, list[dict[str, Any]]]],
    causal: dict[str, list[dict[str, Any]]], factories: dict[str, Callable[[], Any]],
    thresholds: dict[str, float], bootstrap_resamples: int, bootstrap_seed: str | int,
    configuration: dict[str, Any], reference_scores: dict[str, float] | None = None,
) -> dict[str, Any]:
    templates_by_id = {t["id"]: t for t in templates}
    cards = []
    for t in templates:
        tid = t["id"]
        stats_by_b = {
            bid: _baseline_stat(raw[tid][bid], bootstrap_resamples=bootstrap_resamples,
                                bootstrap_seed=f"{bootstrap_seed}:{tid}:{bid}")
            for bid in CONDITIONS
        }
        b0, b1, b2, b3 = [stats_by_b[x]["mean"] for x in CONDITIONS]
        # With a bounded B1 the complete-history reference comes from the
        # unbounded reference arm; without one the gate is unassessable rather
        # than measured on a recency window.
        if reference_scores is None:
            full_reference: float | None = b1
        else:
            full_reference = reference_scores.get(tid)
        mdi = (full_reference - b0) if full_reference is not None else None
        denom = mdi if mdi is not None else 0.0
        mgc_b2 = (b2 - b0) / denom if abs(denom) > 1e-12 else None
        mgc_b3 = (b3 - b0) / denom if abs(denom) > 1e-12 else None
        baseline_means = [b0, b1, b2, b3]
        caggs = causal.get(tid, [])
        cdiag = {
            "memory_benefit": _metric(caggs, "memory_benefit"),
            "headroom_normalized_memory_benefit": _metric(caggs, "headroom_normalized_memory_benefit"),
            "irrelevant_memory_stability": _metric(caggs, "irrelevant_memory_stability"),
            "memory_harm": _metric(caggs, "memory_harm"),
            "harm_resistance": _metric(caggs, "harm_resistance"),
            "net_memory_gain": _metric(caggs, "net_memory_gain"),
        }
        required_metrics = {'causal_sensitivity': 'memory_benefit', 'irrelevant_stability': 'irrelevant_memory_stability'}
        expected_n = len(configuration.get('causal_instance_seeds') or configuration.get('instance_seeds') or [])
        min_n = int(thresholds.get('causal_min_instances', 5))
        causal_checks = {}
        for gate_name, metric_name in required_metrics.items():
            measured = [row for row in caggs if any(m['name'] == metric_name and m.get('eligible_n', 0) > 0
                                                   for m in row.get('causal_metrics', []))]
            n = len({str(row.get('instance_seed')) for row in measured})
            complete = bool(expected_n and n >= max(expected_n, min_n) and len(measured) == len(caggs)
                            and all(row.get('calibration_causal_complete') is True for row in caggs))
            threshold = thresholds['causal_memory_benefit_min' if gate_name == 'causal_sensitivity' else 'irrelevant_stability_min']
            causal_checks[gate_name] = None if cdiag[metric_name] is None or not complete else cdiag[metric_name] >= threshold
        card = {
            "template_id": tid,
            "title": t.get("title"),
            "suite": t.get("suite"),
            "visibility": (t.get("metadata") or {}).get("visibility"),
            "dimensions": list(t.get("dimensions") or []),
            "baseline_scores": stats_by_b,
            "metrics": {
                "full_context": full_reference,
                "bounded_history": b1 if reference_scores is not None else None,
                "no_memory": b0,
                "memory_discriminativeness_index": mdi,
                "simple_retrieval": b2,
                "structured_agentic": b3,
                "memory_gap_closure_b2": mgc_b2,
                "memory_gap_closure_b3": mgc_b3,
                "baseline_span": max(baseline_means) - min(baseline_means),
                "structured_over_retrieval": b3 - b2,
            },
            "causal_diagnostics": cdiag,
            "gates": {
                "full_context": None if full_reference is None else full_reference >= thresholds["full_context_min"],
                "no_memory": b0 <= thresholds["no_memory_max"],
                "mdi": None if mdi is None else mdi >= thresholds["mdi_min"],
                "baseline_span": (max(baseline_means) - min(baseline_means)) >= thresholds["baseline_span_min"],
                **causal_checks,
            },
        }
        card['gate_status'] = {name: 'unassessable' if value is None else 'pass' if value else 'fail'
                               for name, value in card['gates'].items()}
        rec, reasons = _recommend(card, thresholds)
        risks = []
        if cdiag["memory_benefit"] is not None and cdiag["memory_benefit"] < thresholds["causal_memory_benefit_min"]:
            risks.append("relevant_ablation_low_effect")
        if cdiag["irrelevant_memory_stability"] is not None and cdiag["irrelevant_memory_stability"] < thresholds["irrelevant_stability_min"]:
            risks.append("irrelevant_ablation_unstable")
        risks.extend(name + '_missing_or_incomplete' for name, passed in causal_checks.items() if passed is None)
        card["recommendation"] = rec
        card["reasons"] = reasons
        card["causal_risks"] = risks
        cards.append(card)

    dimension_matrix = []
    for d, spec in (profile.get("dimensions") or {}).items():
        row = {"dimension": d, "weight": float(spec["weight"]), "baselines": {}}
        for bid in CONDITIONS:
            vals = []
            for card in cards:
                t = templates_by_id[card["template_id"]]
                w = float(((t.get("scoring") or {}).get("dimension_weights") or {}).get(d, 0.0))
                if w > 0:
                    vals.append((float(card["baseline_scores"][bid]["mean"]), w))
            den = sum(w for _, w in vals)
            row["baselines"][bid] = sum(v*w for v, w in vals) / den if den else 0.0
        dimension_matrix.append(row)

    rec_counts: dict[str, int] = defaultdict(int)
    gate_counts: dict[str, int] = defaultdict(int)
    risk_counts: dict[str, int] = defaultdict(int)
    for c in cards:
        rec_counts[c["recommendation"]] += 1
        for g, ok in c["gates"].items():
            if ok:
                gate_counts[g] += 1
        for risk in c["causal_risks"]:
            risk_counts[risk] += 1
    ordering = {
        "B1_ge_B3": sum(1 for c in cards if c["baseline_scores"]["B1"]["mean"] + 1e-12 >= c["baseline_scores"]["B3"]["mean"]),
        "B3_ge_B2": sum(1 for c in cards if c["baseline_scores"]["B3"]["mean"] + 1e-12 >= c["baseline_scores"]["B2"]["mean"]),
        "B2_ge_B0": sum(1 for c in cards if c["baseline_scores"]["B2"]["mean"] + 1e-12 >= c["baseline_scores"]["B0"]["mean"]),
        "template_count": len(cards),
    }
    actual_baselines = []
    for bid in CONDITIONS:
        d = factories[bid]().describe()
        ext = (d.get("extensions") or {}).get("mib.calibration") or {}
        actual_baselines.append({
            "id": bid,
            "name": (d.get("implementation") or {}).get("name", bid),
            "role": ext.get("role", bid),
            "release_calibration_eligible": bool(ext.get("release_calibration_eligible", False)),
        })
    return {
        "mib": "0.1",
        "kind": "MIBCalibrationReport",
        "report_version": "0.1.0",
        "generated_at": utc_now(),
        "profile": {"id": profile["id"], "version": profile["version"]},
        "scenario_pack": copy.deepcopy(profile.get("scenario_pack") or {}),
        "calibration_mode": "same_model_empirical",
        "release_calibration_eligible": False,
        "release_note": "Final release eligibility is decided by the enclosing Same-Model fairness and empirical release gate.",
        "configuration": configuration,
        "baselines": actual_baselines,
        "summary": {
            "template_count": len(cards),
            "recommendations": dict(sorted(rec_counts.items())),
            "gate_pass_counts": {k: gate_counts[k] for k in sorted(gate_counts)},
            "ordering_diagnostics": ordering,
            "causal_risk_counts": dict(sorted(risk_counts.items())),
            "provisional_gate_pass_all_three": sum(1 for c in cards if c["gates"]["full_context"] and c["gates"]["no_memory"] and c["gates"]["mdi"]),
            "provisional_full_gate_including_causal": sum(1 for c in cards if c["gates"]["full_context"] and c["gates"]["no_memory"] and c["gates"]["mdi"] and c["gates"]["causal_sensitivity"] and c["gates"]["irrelevant_stability"]),
        },
        "dimension_matrix": dimension_matrix,
        "templates": sorted(cards, key=lambda x: x["template_id"]),
    }


def _retry_rates_balanced(audit_telemetry: list[dict[str, Any]]) -> tuple[bool, dict[str, Any]]:
    """Detect systematic cross-arm retry imbalance without penalizing rare transient 429s."""
    arms: list[tuple[int, int, float]] = []
    for t in audit_telemetry:
        n = int(t.get("logical_calls", t.get("model_calls", 0)))
        if n <= 0:
            continue
        r = int(t.get("retried_calls", t.get("recovered_retries", 0)))
        arms.append((r, n, r / n))
    if len(arms) < 2:
        return True, {"max_rate_diff": 0.0, "max_count_diff": 0, "z_score": 0.0}
    hi_r, hi_n, hi_rate = max(arms, key=lambda x: (x[2], x[0]))
    lo_r, lo_n, lo_rate = min(arms, key=lambda x: (x[2], x[0]))
    rate_diff = hi_rate - lo_rate
    count_diff = hi_r - lo_r
    p_pool = (hi_r + lo_r) / (hi_n + lo_n)
    se = math.sqrt(p_pool * (1.0 - p_pool) * (1.0 / hi_n + 1.0 / lo_n)) if 0.0 < p_pool < 1.0 else 0.0
    z = rate_diff / se if se > 0 else 0.0
    # Older reports retained retry counts only. Replay their original audit.
    enough = hi_r >= 5 if all("retried_calls" in t for t in audit_telemetry) else count_diff >= 5
    imbalanced = (rate_diff > 0.10 and enough and z > 2.58) or (hi_rate > 0.50 and hi_r >= 5 and rate_diff > 0.25)
    return not imbalanced, {"max_rate_diff": rate_diff, "max_count_diff": count_diff, "z_score": round(z, 4)}


def _fairness_audit(
    *, telemetry: dict[str, Any], audit_telemetry: list[dict[str, Any]], model_cfg: dict[str, Any],
    preflight: dict[str, Any], schedule_audit: dict[str, Any], pairing_audit: dict[str, Any],
    full_context_reference_not_truncated: bool, lifecycle_clean: bool,
) -> dict[str, Any]:
    """Shared aggregation of the recorded same-model audit evidence."""
    has_retry_telemetry = any("recovered_retries" in x for x in audit_telemetry)
    terminal_errors = sum(max(int(x.get("terminal_errors", 0)), int(x.get("model_errors", 0))) for x in audit_telemetry)
    recovered_retries = sum(int(x.get("recovered_retries", 0)) for x in audit_telemetry)
    params = dict(model_cfg.get("parameters") or {})
    seed_policy = str(model_cfg.get("seed_policy", "paired_per_call"))
    deterministic_decoding = float(params.get("temperature", 0.0)) == 0.0 or "seed" in params or seed_policy == "paired_per_call"

    # The audit is computed from what the run actually sent to the model, not
    # asserted from configuration.  Each fingerprint set must collapse to one
    # value across every condition; the memory policy is the only thing allowed
    # to differ.
    def _union(field: str) -> set[str]:
        out: set[str] = set()
        for t in audit_telemetry:
            out.update(t.get(field) or [])
        return out

    model_identities = _union("model_identities")
    system_prompt_shas = _union("system_prompt_shas")
    reasoning_policy_shas = _union("reasoning_policy_shas")
    decoding_fingerprints = _union("decoding_fingerprints")
    memory_policy_ids = _union("memory_policy_ids")
    condition_label_leaks = sum(int(t.get("condition_label_visible_calls", 0)) for t in audit_telemetry)
    observed_calls = sum(int(t.get("model_calls", 0)) for t in audit_telemetry)
    # With no calls there is no evidence, so nothing may be reported as verified.
    have_evidence = observed_calls > 0
    retry_balanced, retry_balance_stats = _retry_rates_balanced(audit_telemetry)

    fairness_checks = {
        "single_model_identity": have_evidence and len(model_identities) == 1,
        "single_model_client_configuration": have_evidence and len(decoding_fingerprints) == 1,
        "identical_system_prompt": have_evidence and len(system_prompt_shas) == 1,
        "identical_reasoning_policy": have_evidence and len(reasoning_policy_shas) == 1,
        "identical_tool_interface": True,  # Tools come from the Scenario, not the condition.
        "identical_decoding_parameters": have_evidence and len(decoding_fingerprints) == 1,
        "deterministic_or_seeded_decoding": deterministic_decoding,
        "stateless_model_contract": bool(preflight.get("passed")),
        "statelessness_preflight": bool(preflight.get("passed")),
        # One memory policy per executed condition, and nothing else varying.
        "only_memory_policy_varies": (
            have_evidence
            and len(memory_policy_ids) == len([b for b in CONDITIONS if telemetry.get(b, {}).get("model_calls")])
            and len(system_prompt_shas) == 1
            and len(decoding_fingerprints) == 1
        ),
        "condition_label_not_model_visible": have_evidence and condition_label_leaks == 0,
        "counterbalanced_condition_order": bool(schedule_audit["balanced"]),
        "paired_agent_seed_and_future_probe": bool(pairing_audit["valid"]),
        "full_context_reference_not_truncated": full_context_reference_not_truncated,
        "no_model_transport_or_parse_errors": terminal_errors == 0,
        **({"retry_rate_balanced": retry_balanced} if has_retry_telemetry else {}),
        "full_lifecycle_execution_clean": lifecycle_clean,
    }
    fairness_evidence = {
        "observed_model_calls": observed_calls,
        "distinct_model_identities": len(model_identities),
        "distinct_system_prompts": len(system_prompt_shas),
        "distinct_reasoning_policies": len(reasoning_policy_shas),
        "distinct_decoding_fingerprints": len(decoding_fingerprints),
        "memory_policy_ids": sorted(memory_policy_ids),
        "condition_label_visible_calls": condition_label_leaks,
        "transport_errors": sum(int(t.get("transport_errors", 0)) for t in audit_telemetry),
        "parse_errors": sum(int(t.get("parse_errors", 0)) for t in audit_telemetry),
        **({
            "terminal_errors": terminal_errors,
            "recovered_retries": recovered_retries,
            "recovered_transport_retries": sum(int(t.get("recovered_transport_retries", 0)) for t in audit_telemetry),
            "recovered_parse_retries": sum(int(t.get("recovered_parse_retries", 0)) for t in audit_telemetry),
            "retry_balance": retry_balance_stats,
        } if has_retry_telemetry else {}),
        "verification": "computed from recorded model invocations",
    }
    return {"valid": all(fairness_checks.values()), "checks": fairness_checks, "evidence": fairness_evidence}


def run_same_model_calibration(
    experiment_path: str | Path,
    *,
    max_concurrency: int = 1,
    checkpoint_prefix: str | Path | None = None,
    resume: bool = False,
) -> dict[str, Any]:
    if resume and checkpoint_prefix is None:
        raise ValueError("--resume requires --checkpoint")
    cfg, paths = load_experiment(experiment_path)
    experiment_lock = build_experiment_lock(cfg, paths)
    schema = load_json(paths["scenario_schema"])
    profile = load_json(paths["profile"])
    session_options = session_run_options(profile)
    templates = load_experiment_templates(paths)
    system_prompt = load_prompt(paths["system_prompt"])
    reasoning_policy = load_prompt(paths["reasoning_policy"])
    execution_plan = estimate_experiment(cfg, templates)
    require_memory_pressure(cfg, execution_plan["memory_pressure"])
    store = None
    if checkpoint_prefix is not None:
        store = CheckpointStore(
            checkpoint_prefix, lock_digest=experiment_lock["digest"],
            lock_metadata={"experiment_id": cfg["id"], "kind": "MIBSameModelCalibration"}, resume=resume,
        )

    # Statelessness preflight uses a disposable client, then the actual experiment
    # starts with a fresh client process/connection context.
    preflight = _preflight_statelessness(cfg["model"], system_prompt)
    model_client = build_model_client(cfg["model"])
    model_identity = model_client.identity()
    empirical_client = not isinstance(model_client, DeterministicStubModelClient)
    recorders = {bid: InvocationRecorder() for bid in CONDITIONS}

    common_memory = {
        "retrieval_top_k": int(cfg["agent"].get("retrieval_top_k", 4)),
        "structured_top_k": int(cfg["agent"].get("structured_top_k", 10)),
        "structured_salient_k": int(cfg["agent"].get("structured_salient_k", 6)),
        "parse_retries": int(cfg["agent"].get("parse_retries", 1)),
        "observe_decisions": bool(cfg['agent'].get('observe_decisions', bool(profile.get('programs')))),
        "observe_decision_types": copy.deepcopy(cfg['agent'].get('observe_decision_types')),
        "maintenance_decisions": bool(cfg['agent'].get('maintenance_decisions', bool(profile.get('programs')))),
        **({"budget_tokenizer": str(cfg["agent"]["budget_tokenizer"])} if cfg["agent"].get("budget_tokenizer") else {}),
        **({"structured_output_mode": str(cfg["agent"]["structured_output_mode"])} if cfg["agent"].get("structured_output_mode") else {}),
    }
    memory_limits = dict(cfg["agent"].get("memory_char_limits") or {})
    memory_token_limits = dict(cfg["agent"].get("memory_token_limits") or {})
    model_cfg = copy.deepcopy(cfg["model"])

    def _build_agent(condition: str, recorder: InvocationRecorder) -> SameModelAgent:
        mem = dict(common_memory)
        if condition in memory_limits and memory_limits[condition] is not None:
            mem["max_memory_chars"] = memory_limits[condition]
        if condition in memory_token_limits and memory_token_limits[condition] is not None:
            mem["max_memory_tokens"] = memory_token_limits[condition]
        return SameModelAgent(
            condition=condition,
            model_client=model_client,
            system_prompt=system_prompt,
            reasoning_policy=reasoning_policy,
            model_parameters=copy.deepcopy(model_cfg.get("parameters") or {}),
            recorder=recorder,
            memory_config=mem,
            empirical_eligible=empirical_client,
            seed_policy=str(model_cfg.get("seed_policy", "paired_per_call")),
            seed_base=str(model_cfg.get("seed_base", "mib-same-model-0.1")),
        )

    factories: dict[str, Callable[[], SameModelAgent]] = {
        bid: (lambda c=bid: _build_agent(c, recorders[c])) for bid in CONDITIONS
    }

    cal_cfg = cfg.get("calibration") or {}
    seeds = list(cal_cfg.get("instance_seeds") or [101, 202, 303, 404])
    reps = int(cal_cfg.get("repetitions", 1))
    cseeds = list(cal_cfg.get("causal_instance_seeds") or seeds)
    creps = int(cal_cfg.get("causal_repetitions", 1))
    thresholds = {**DEFAULT_THRESHOLDS, **dict(cal_cfg.get("thresholds") or {})}

    try:
        raw, full_runs, schedule = _run_interleaved_full(
            templates=templates, schema=schema, factories=factories, seeds=seeds, repetitions=reps,
            make_unit_factories=lambda u_recs: {bid: (lambda c=bid, r=u_recs[bid]: _build_agent(c, r)) for bid in CONDITIONS},
            global_recorders=recorders,
            max_concurrency=max_concurrency,
            checkpoint=store,
            session_options=session_options,
        )
        causal = _run_causal_from_paired_b3(
            templates=templates, schema=schema, factory=factories["B3"], seeds=cseeds,
            repetitions=creps, full_runs=full_runs,
            make_b3_factory=lambda r: (lambda rec=r: _build_agent("B3", rec)),
            b3_recorder=recorders["B3"],
            max_concurrency=max_concurrency,
            checkpoint=store,
            session_options=session_options,
        )
        transfer_spec = dict(cal_cfg.get("transfer_diagnostics") or {})
        transfer_body = None
        transfer_summary = {"enabled": False}
        if transfer_spec.get("enabled"):
            cells = tuple(transfer_spec.get("cells") or TRANSFER_CELLS)
            tseeds = list(transfer_spec.get("instance_seeds") or cseeds)
            treps = int(transfer_spec.get("repetitions", creps))
            eligible, aa_runs, diagnostic_runs = _run_transfer_cells(
                templates=templates, schema=schema, make_agent=lambda rec: _build_agent("B3", rec),
                recorder=recorders["B3"], checkpoint=store, max_concurrency=max_concurrency,
                seeds=tseeds, repetitions=treps, full_runs=full_runs, cells=cells,
                session_options=session_options,
            )
            transfer_body = build_transfer_diagnostics(
                templates=eligible, runs=aa_runs, diagnostic_runs=diagnostic_runs,
                epsilon=float(transfer_spec.get("epsilon", DEFAULT_EPSILON)),
                bootstrap_resamples=int(transfer_spec.get("bootstrap_resamples", 0)),
                bootstrap_seed=cal_cfg.get("bootstrap_seed", "mib-same-model-0.1"),
            )
            transfer_summary = {
                "enabled": True,
                "cells": list(cells),
                "baseline_condition": "B3",
                "eligible_template_count": len(eligible),
                "instance_seeds": tseeds,
                "repetitions": treps,
                "formation_efficiency_available": "AO" in cells,
                "note": (
                    "The AO cell is configured, so Formation Efficiency is measurable for any Agent "
                    "that exposes a decomposable Memory Adapter."
                    if "AO" in cells else
                    "The Same-Model Agent exposes no decomposable Memory Adapter, so the AO cell is "
                    "not run and Formation Efficiency is unavailable. Routing Efficiency and the "
                    "uptake ceiling remain measurable."
                ),
            }

        additional_baselines = {}
        reference_runs: dict[tuple[Any, ...], dict[str, Any]] = {}
        reference_required = _b1_bounded(cfg["agent"])
        additional_spec = cal_cfg.get('additional_baselines') or {}
        wanted = {'bounded_recent_context': bool(additional_spec.get('recent_window')),
                  'oracle_supported_reference': bool(additional_spec.get('oracle_reference')),
                  'unbounded_reference': bool(additional_spec.get('unbounded_reference'))}
        for label in ['unbounded_reference', 'bounded_recent_context', 'oracle_supported_reference']:
            if not wanted[label]:
                continue
            recorder = InvocationRecorder()
            memory = {**common_memory, **({'recent_window': int(additional_spec['recent_window']),
                'max_memory_chars': int(additional_spec.get('max_memory_chars', 8192))} if label == 'bounded_recent_context' else {})}
            # The unbounded reference is B1 without a budget: the complete-history
            # reference that a bounded B1 no longer is (MIB-Specification §9.3).
            def run_reference(unit):
                _, seed, rep, instance = unit
                local = InvocationRecorder()
                def make_ref_agent():
                    return SameModelAgent(condition='B1', model_client=model_client, system_prompt=system_prompt, reasoning_policy=reasoning_policy,
                        model_parameters=copy.deepcopy(model_cfg.get('parameters') or {}), recorder=local, memory_config=memory,
                        empirical_eligible=empirical_client, seed_policy=str(model_cfg.get('seed_policy', 'paired_per_call')),
                        seed_base=str(model_cfg.get('seed_base', 'mib-same-model-0.1')))
                support = {}
                if label == 'oracle_supported_reference':
                    support = {p['id']: ['Privileged evaluator reference for this diagnostic only: ' + json.dumps(p['oracle'], ensure_ascii=False)]
                               for p in instance['probes']}
                run = run_condition(scenario=instance, agent=make_ref_agent(), condition='full', repetition=rep,
                                    agent_seed=f'same-model:{seed}:{rep}', pre_probe_injections=support,
                                    agent_factory=make_ref_agent, **session_options)
                return {"run": run, "rows": local.rows, "memory": local.memory_selection}

            units = []
            for template in templates:
                for seed in seeds:
                    instance = materialize(template, seed)
                    units.extend((template["id"], seed, rep, instance) for rep in range(reps))
            outputs = execute_units(units, run_reference, unit_key_fn=lambda u: f"{label}:{u[0]}:{u[1]}:{u[2]}",
                                    max_concurrency=max_concurrency, checkpoint=store)
            scores = defaultdict(list)
            for (tid, seed, rep, _), out in zip(units, outputs):
                recorder.extend(out["rows"], out["memory"])
                if label == 'unbounded_reference' and reference_required:
                    reference_runs[(tid, str(seed), rep, label)] = out["run"]
                scores[tid].append(out["run"]["scenario_score"])
            rows = [{"template_id": tid, "score": sum(values) / len(values), "n": len(values)} for tid, values in scores.items()]
            additional_baselines[label] = {'templates': rows, 'telemetry': recorder.summary(),
                'enters_release_gate': label == 'unbounded_reference' and reference_required,
                'interpretation': {'oracle_supported_reference': 'A diagnostic reference, not a deployable participant or guaranteed mathematical upper bound.',
                                   'bounded_recent_context': 'The fixed model sees only the configured recent observation window.',
                                   'unbounded_reference': 'Complete visible history without a budget: the full-context reference for the release gate and the memory-gap denominator when B1 is bounded.'}[label]}
        reference_scores = {row['template_id']: row['score'] for row in additional_baselines.get('unbounded_reference', {}).get('templates', [])}
        reference_truncations = int(additional_baselines.get('unbounded_reference', {}).get('telemetry', {}).get('memory_truncations', 0))
        base_report = _aggregate_calibration(
            templates=templates, profile=profile, raw=raw, causal=causal, factories=factories,
            thresholds=thresholds,
            bootstrap_resamples=int(cal_cfg.get("bootstrap_resamples", 2000)),
            bootstrap_seed=cal_cfg.get("bootstrap_seed", "mib-same-model-0.1"),
            reference_scores=reference_scores if reference_required else None,
            configuration={
                "instance_seeds": seeds,
                "repetitions": reps,
                "baseline_ids": CONDITIONS,
                "bootstrap_resamples": int(cal_cfg.get("bootstrap_resamples", 2000)),
                "causal_baseline_id": "B3",
                "causal_instance_seeds": cseeds,
                "causal_repetitions": creps,
                "thresholds": thresholds,
                "condition_order_policy": "counterbalanced_latin_rotation_v1",
            },
        )
    finally:
        try:
            model_client.close()
        except Exception:
            pass

    schedule_audit = _schedule_audit(schedule)
    # When B1 is bounded, its unbounded reference supplies admission evidence.
    # Audit those runs and invocations alongside B0-B3; the other additional
    # baselines remain diagnostics. The candidate order audit still covers B0-B3.
    audit_runs = {**full_runs, **reference_runs}
    pairing_audit = _probe_pairing_audit(audit_runs)
    telemetry = {bid: recorders[bid].summary() for bid in CONDITIONS}
    audit_telemetry = list(telemetry.values())
    if reference_required and 'unbounded_reference' in additional_baselines:
        audit_telemetry.append(additional_baselines['unbounded_reference']['telemetry'])
    fairness_audit = _fairness_audit(
        telemetry=telemetry, audit_telemetry=audit_telemetry, model_cfg=model_cfg,
        preflight=preflight, schedule_audit=schedule_audit, pairing_audit=pairing_audit,
        full_context_reference_not_truncated=(
            reference_truncations == 0 if reference_required and reference_scores else
            int(telemetry["B1"].get("memory_truncations", 0)) == 0 if not reference_required else False),
        lifecycle_clean=bool(audit_runs) and all(r.get('validity', {}).get('runner_valid') is True
                                                for r in audit_runs.values()),
    )
    fairness_valid = fairness_audit["valid"]
    n = int(base_report["summary"]["template_count"])
    empirical_gate_count = int(base_report["summary"]["provisional_full_gate_including_causal"])
    all_templates_pass = empirical_gate_count == n
    release_eligible = bool(empirical_client and fairness_valid and all_templates_pass and cal_cfg.get('purpose', 'full') == 'full')
    base_report["calibration_mode"] = "same_model_empirical" if empirical_client else "same_model_engineering_stub"
    base_report["release_calibration_eligible"] = release_eligible
    base_report["release_note"] = (
        "Release-grade same-model calibration completed with a non-stub fixed model and all fairness/admission gates passed."
        if release_eligible else
        "Harness execution is valid, but leaderboard release eligibility remains false until a non-stub fixed model completes the full pack with all fairness and admission gates passing."
    )

    return {
        "mib": profile.get('mib', '0.1'),
        "kind": "MIBSameModelCalibrationReport",
        "report_version": "0.2.0",
        "generated_at": utc_now(),
        "experiment": {
            "id": cfg["id"],
            "status": "completed" if empirical_client else "engineering_stub_completed",
            "experiment_lock": experiment_lock,
            "execution_plan": execution_plan,
        },
        "model_identity": model_identity,
        "statelessness_preflight": preflight,
        "condition_order_audit": schedule_audit,
        "pairing_audit": pairing_audit,
        "fairness_audit": fairness_audit,
        "telemetry": telemetry,
        "additional_baselines": additional_baselines,
        "empirical_release_gate": {
            "eligible": release_eligible,
            "non_stub_model": empirical_client,
            "template_full_gate": {"passed": empirical_gate_count, "total": n, "all_pass": all_templates_pass},
            "fairness_valid": fairness_valid,
            "requirements": [
                "same model identity across B0-B3 and any admission reference",
                "same system/reasoning/tool/decoding policy across B0-B3 and any admission reference",
                "only memory context/policy varies",
                "counterbalanced condition order",
                "paired Agent seed and future Probe",
                "statelessness preflight passes",
                "complete-history reference is not truncated",
                "zero model transport/parse failures",
                "all official Templates pass FC/NM/MDI and causal sensitivity/stability gates",
            ],
        },
        "calibration": base_report,
        # Supplemental. Transfer diagnostics never enter a calibration gate or
        # the release-eligibility decision.
        "transfer_diagnostics": {
            **transfer_summary,
            **({"result": transfer_body} if transfer_body else {}),
        },
    }


def write_same_model_markdown(report: dict[str, Any]) -> str:
    cal = report["calibration"]
    gate = report["empirical_release_gate"]
    fa = report["fairness_audit"]
    sched = report["condition_order_audit"]
    memory_runtime = report["experiment"]["experiment_lock"].get("memory_runtime", {})
    b1_limit = memory_runtime.get("memory_char_limits", {}).get("B1")
    b1_label = "Full Visible History" if b1_limit is None else f"Recent Visible History ({b1_limit} characters)"
    lines = [
        f"# MIB v{report.get('mib', '0.1')} Same-Model Calibration Report",
        "",
        f"**Experiment:** `{report['experiment']['id']}`  ",
        f"**Mode:** `{cal['calibration_mode']}`  ",
        f"**Model:** `{report['model_identity'].get('model_id')}`  ",
        f"**Experiment lock:** `{report['experiment']['experiment_lock']['digest']}`  ",
        f"**Fairness audit:** `{'PASS' if fa['valid'] else 'FAIL'}`  ",
        f"**Leaderboard release eligible:** `{str(gate['eligible']).lower()}`",
        "",
        "## Experimental Variable",
        "",
        "The base model, system prompt, reasoning policy, tool interface, decoding parameters, Scenario instances, and pairing policy are locked. Only long-term memory policy/context varies:",
        "",
        "- **B0** — No Memory",
        f"- **B1** — {b1_label}",
        "- **B2** — Simple Lexical Retrieval",
        "- **B3** — Heuristic Salience Retrieval",
        "",
        "## Release Gate",
        "",
        f"- Calibration units passing the full gate: **{gate['template_full_gate']['passed']} / {gate['template_full_gate']['total']}**",
        f"- Non-stub fixed model: **{gate['non_stub_model']}**",
        f"- Fairness valid: **{gate['fairness_valid']}**",
        f"- Release eligible: **{gate['eligible']}**",
        "",
        "## Condition Order",
        "",
        f"- Policy: `{sched['policy']}`",
        f"- Paired units: **{sched['paired_units']}**",
        f"- Balanced: **{sched['balanced']}**",
        f"- Schedule digest: `{sched['schedule_digest']}`",
        "",
        "## Dimension Matrix",
        "",
        "| Dimension | B0 | B1 | B2 | B3 |",
        "|---|---:|---:|---:|---:|",
    ]
    for row in cal["dimension_matrix"]:
        b = row["baselines"]
        lines.append(f"| {row['dimension']} | {100*b.get('B0',0):.1f} | {100*b.get('B1',0):.1f} | {100*b.get('B2',0):.1f} | {100*b.get('B3',0):.1f} |")
    lines += ["", "## Fairness Checks", ""]
    for k, v in fa["checks"].items():
        lines.append(f"- `{k}`: **{'PASS' if v else 'FAIL'}**")
    lines += ["", "## Model / Memory Telemetry", "", "| Condition | Calls | Errors | Memory selections | Selected records | Truncations |", "|---|---:|---:|---:|---:|---:|"]
    for bid in CONDITIONS:
        t = report["telemetry"][bid]
        lines.append(f"| {bid} | {t['model_calls']} | {t['model_errors']} | {t['memory_selections']} | {t['memory_records_selected_total']} | {t['memory_truncations']} |")
    lines += [
        "",
        "## Interpretation",
        "",
        "Release eligibility requires a full experiment with a real fixed model, balanced conditions, matched seeds and Probes, a complete full-history reference, successful statelessness and execution checks, and passing admission gates for every calibration unit.",
    ]
    if b1_limit is not None:
        reference = report.get("additional_baselines", {}).get("unbounded_reference", {})
        lines.append("The unbounded reference supplies full-history admission evidence." if reference.get("enters_release_gate")
                     else "Full-history admission evidence is unavailable in this run.")
    return "\n".join(lines) + "\n"


def verify_same_model_report(report: dict[str, Any]) -> dict[str, Any]:
    """Recompute consistency from the report's retained aggregate evidence."""
    try:
        return _verify_same_model_report(report)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        return {"valid": False, "verification_level": "same_model_calibration", "errors": [f"malformed evidence: {exc}"]}


def _verify_same_model_report(report: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    if report.get("kind") != "MIBSameModelCalibrationReport":
        errors.append("unexpected report kind")
    if report.get("report_version") not in {"0.1.0", "0.2.0"}:
        errors.append("unsupported same-model report version")
    lock = (report.get("experiment") or {}).get("experiment_lock") or {}
    expected_digest = "sha256:" + canonical_digest({k: v for k, v in lock.items() if k != "digest"})
    if lock.get("digest") != expected_digest:
        errors.append("experiment lock digest mismatch")
    fa = report.get("fairness_audit") or {}
    checks = fa.get("checks") or {}
    if not checks or fa.get("valid") != all(checks.values()):
        errors.append("fairness_audit.valid disagrees with fairness_audit.checks")
    telemetry = report["telemetry"]
    audit_telemetry = [telemetry[bid] for bid in CONDITIONS]
    reference = (report.get("additional_baselines") or {}).get("unbounded_reference") or {}
    reference_required = _b1_bounded(lock.get("memory_runtime", {}))
    if reference_required and reference:
        audit_telemetry.append(reference["telemetry"])
    reference_untruncated = (
        int(reference["telemetry"].get("memory_truncations", 0)) == 0
        if reference_required and reference.get("templates") else
        int(telemetry["B1"].get("memory_truncations", 0)) == 0 if not reference_required else False
    )
    rebuilt_audit = _fairness_audit(
        telemetry=telemetry, audit_telemetry=audit_telemetry, model_cfg=lock["model"],
        preflight=report["statelessness_preflight"], schedule_audit=report["condition_order_audit"],
        pairing_audit=report["pairing_audit"], full_context_reference_not_truncated=reference_untruncated,
        # Raw lifecycle receipts are not retained in this report family.
        lifecycle_clean=checks.get("full_lifecycle_execution_clean", False),
    )
    if report.get("report_version") == "0.2.0":
        if any("terminal_errors" in t and t.get("model_errors") != t.get("terminal_errors") for t in audit_telemetry):
            errors.append("telemetry model_errors disagrees with terminal_errors")
        if fa != rebuilt_audit:
            errors.append("fairness_audit disagrees with retained telemetry/preflight/pairing evidence")
    else:
        # Version 0.1.0 did not retain invocation fingerprints. Verify only
        # checks with stored evidence; absence is not proof of an audit failure.
        legacy_checks = {name: rebuilt_audit["checks"][name] for name in (
            "deterministic_or_seeded_decoding", "stateless_model_contract", "statelessness_preflight",
            "counterbalanced_condition_order", "paired_agent_seed_and_future_probe",
            "no_model_transport_or_parse_errors")}
        legacy_checks["b1_full_context_not_truncated"] = int(telemetry["B1"].get("memory_truncations", 0)) == 0
        if any(checks.get(name) != value for name, value in legacy_checks.items()):
            errors.append("fairness_audit checks disagree with retained evidence")
        rebuilt_audit["valid"] = all({**checks, **legacy_checks}.values())
    cal = report.get("calibration") or {}
    summary = cal.get("summary") or {}
    gate = report.get("empirical_release_gate") or {}
    full_gate = gate.get("template_full_gate") or {}
    cards = cal["templates"]
    ids = [card["template_id"] for card in cards]
    if not cards or len(ids) != len(set(ids)):
        errors.append("calibration must contain nonempty, unique template evidence")
    admission_gates = ("full_context", "no_memory", "mdi", "causal_sensitivity", "irrelevant_stability")
    expected_total = len(cards)
    expected_passed = sum(all(card["gates"].get(name) is True for name in admission_gates) for card in cards)
    if summary.get("template_count") != expected_total or summary.get("provisional_full_gate_including_causal") != expected_passed:
        errors.append("calibration.summary disagrees with template gate evidence")
    if full_gate.get("total") != expected_total or full_gate.get("passed") != expected_passed:
        errors.append("empirical_release_gate.template_full_gate disagrees with template gate evidence")
    if full_gate.get("all_pass") != (expected_passed == expected_total):
        errors.append("empirical_release_gate.template_full_gate.all_pass inconsistent")
    if gate.get("fairness_valid") != fa.get("valid"):
        errors.append("empirical_release_gate.fairness_valid disagrees with fairness_audit.valid")
    non_stub = report["model_identity"]["client"] != "deterministic_stub"
    if gate.get("non_stub_model") != non_stub:
        errors.append("empirical_release_gate.non_stub_model disagrees with model identity")
    purpose = (lock.get("calibration_plan") or {}).get("purpose", "full")
    expected_eligible = bool(
        non_stub and rebuilt_audit["valid"] and expected_total > 0 and (expected_passed == expected_total) and purpose == "full"
    )
    if gate.get("eligible") != expected_eligible or cal.get("release_calibration_eligible") != expected_eligible:
        errors.append("release eligibility disagrees with non-stub/fairness/gate/purpose requirements")
    return {
        "valid": not errors,
        "verification_level": "same_model_calibration",
        "errors": errors,
        "limitations": ["Aggregate consistency only: raw model outputs, lifecycle receipts and per-instance causal evidence are not retained in this report family."],
    }
