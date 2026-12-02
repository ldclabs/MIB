from __future__ import annotations

import argparse
import importlib
import json
import os
from pathlib import Path

from .agents import ReferenceMemoryAgent
from .benchmark import describe_agent_factory, load_templates, run_benchmark_pack, run_generated_pack, run_materialized_pack
from .generate import PROGRAMS, generate_instance
from .capability import render_capability_card
from .materialize import MaterializationError, materialize
from .hidden import HiddenEvalStore, redact_report_for_public
from .submission import build_submission_runtime, load_submission_spec
from .experimental.reality import (
    attest_reality_result,
    load_reality_pack,
    redact_reality_report,
    render_reality_card,
    run_reality_benchmark,
)
from .report import build_basic_report, validate_report, verify_score
from .runner import run_scenario
from .experimental.transfer import inspect_transfer
from .validation import load_json, validate_scenario


def _load_agent_factory(spec: str | None):
    if not spec or spec == "reference":
        return ReferenceMemoryAgent
    if ":" not in spec:
        raise SystemExit("--agent must be 'reference' or module:Class")
    module_name, class_name = spec.split(":", 1)
    return getattr(importlib.import_module(module_name), class_name)


def _participant_factory(args, evaluator_paths):
    if not args.submission:
        return _load_agent_factory(args.agent)
    return build_submission_runtime(
        load_submission_spec(args.submission),
        network="disabled_best_effort" if args.allow_degraded_sandbox else "disabled_strict",
        hide_paths=[str(Path(path).resolve()) for path in evaluator_paths if path],
        allow_remote_http=args.allow_remote_http,
        confine_stage_to_spec_dir=True,
    ).factory


def _parse_seed(value: str):
    try:
        return int(value)
    except ValueError:
        return value


def _parse_seeds(value: str):
    return [_parse_seed(x.strip()) for x in value.split(",") if x.strip()]


def cmd_validate(args) -> int:
    schema = load_json(args.schema)
    scenario = load_json(args.scenario)
    result = validate_scenario(
        scenario,
        schema,
        transfer_schema=load_json(args.transfer_support_schema) if args.transfer_support_schema else None,
        require_transfer_annotations=args.require_transfer_annotations,
    )
    print(json.dumps({"valid": result.valid, "errors": result.errors, "warnings": result.warnings}, indent=2, ensure_ascii=False))
    return 0 if result.valid else 2


def cmd_inspect_transfer(args) -> int:
    scenario = load_json(args.scenario)
    schema = load_json(args.transfer_support_schema) if args.transfer_support_schema else None
    out = inspect_transfer(scenario, schema=schema)
    text = json.dumps(out, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        print(args.output)
    else:
        print(text)
    return 0 if not out["errors"] else 2


def _load_materialized(src: dict, schema_path: str, seed: str | int):
    schema = load_json(schema_path)
    vr = validate_scenario(src, schema)
    if not vr.valid:
        raise SystemExit("Scenario validation failed:\n" + "\n".join(vr.errors))
    instance = materialize(src, seed)
    vr2 = validate_scenario(instance, schema)
    if not vr2.valid:
        raise SystemExit("Materialized instance validation failed:\n" + "\n".join(vr2.errors))
    return instance


def cmd_run(args) -> int:
    source = load_json(args.scenario)
    experiment = bool(source.get('model') or source.get('submissions'))
    if args.estimate_only and (not source.get('model') or source.get('memory_backend')):
        raise SystemExit('--estimate-only requires a same-model calibration experiment')
    if experiment and (args.full_only or args.agent or args.submission or args.seed):
        raise SystemExit('experiment model, agent, seeds and condition schedule must be set in its locked configuration')
    if source.get('kind') == 'BenchmarkProfile':
        if not args.schema:
            raise SystemExit('--schema is required for a BenchmarkProfile')
        return cmd_benchmark(argparse.Namespace(path=None, profile=args.scenario, schema=args.schema,
            report_schema=args.report_schema, agent=args.agent, submission=args.submission,
            allow_degraded_sandbox=False, allow_remote_http=args.allow_remote_http,
            seeds=args.seed, repetitions=None, bootstrap_resamples=None, bootstrap_seed='20260819',
            full_only=args.full_only, transfer_diagnostics=False, output_report=args.output,
            output_summary=None, card=None))
    if source.get('memory_backend'):
        from .backend_benchmark import main
        if not args.output:
            raise SystemExit('--output is required for a backend experiment')
        options = [args.scenario, '--output-json', args.output]
        if args.report_schema:
            options.extend(['--report-schema', args.report_schema])
        return main(options)
    if source.get('model') and source.get('profile'):
        from .same_model_cli import main
        options = [args.scenario]
        if args.estimate_only:
            options.append('--estimate-only')
        elif not args.output:
            raise SystemExit('--output is required unless --estimate-only is used')
        if args.output:
            options.extend(['--output-json', args.output])
        if args.report_schema:
            options.extend(['--report-schema', args.report_schema])
        return main(options)
    if source.get('submissions') and source.get('profile'):
        if not args.output:
            raise SystemExit('--output is required for a longitudinal experiment')
        return cmd_learning_benchmark(argparse.Namespace(config=args.scenario, output=args.output,
            allow_remote_http=args.allow_remote_http, resume_lock=None, report_schema=args.report_schema))
    if args.estimate_only:
        raise SystemExit('--estimate-only requires a same-model experiment')
    if not args.schema:
        raise SystemExit('--schema is required for a Scenario')
    seed = _parse_seed(args.seed or '101')
    scenario = _load_materialized(source, args.schema, seed)
    factory = _participant_factory(args, [args.scenario, args.schema, args.report_schema, args.output])
    agent_desc = describe_agent_factory(factory)
    runs = run_scenario(scenario=scenario, agent_factory=factory, include_ablations=not args.full_only, repetition=0, agent_seed=seed)
    report = build_basic_report(runs=runs, scenario=scenario, agent_descriptor=agent_desc)
    if args.report_schema:
        validate_report(report, load_json(args.report_schema))
    output = {
        "scenario": scenario["id"],
        "runs": [{"condition": r["condition"], "score": r["scenario_score"], "status": r["status"]} for r in runs],
        "dev_score": report["aggregates"]["mib_score"]["final_score"],
        "report": report,
    }
    text = json.dumps(output, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        print(args.output)
    else:
        print(text)
    return 0


def cmd_run_pack(args) -> int:
    schema = load_json(args.schema)
    report_schema = load_json(args.report_schema) if args.report_schema else None
    factory = _load_agent_factory(args.agent)
    files = sorted(Path(args.path).rglob("MIB-*.json")) if Path(args.path).is_dir() else [Path(args.path)]
    results = []
    for p in files:
        if ".example-" in p.name:
            continue
        try:
            scenario = load_json(p)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            results.append({"path": str(p), "valid": False, "errors": [str(exc)]})
            continue
        vr = validate_scenario(scenario, schema)
        if not vr.valid:
            results.append({"path": str(p), "valid": False, "errors": vr.errors})
            continue
        try:
            instance = materialize(scenario, args.seed)
        except MaterializationError as exc:
            results.append({"path": str(p), "valid": False, "errors": [str(exc)]})
            continue
        if "template" in scenario:
            validation = validate_scenario(instance, schema)
            if not validation.valid:
                results.append({"path": str(p), "valid": False, "errors": validation.errors})
                continue
        runs = run_scenario(scenario=instance, agent_factory=factory, include_ablations=not args.full_only, repetition=0, agent_seed=args.seed)
        report = build_basic_report(runs=runs, scenario=instance, agent_descriptor=describe_agent_factory(factory))
        if report_schema:
            validate_report(report, report_schema)
        results.append({
            "path": str(p), "valid": True, "scenario": scenario["id"],
            "full_score": next(r["scenario_score"] for r in runs if r["condition"] == "full"),
            "dev_score": report["aggregates"]["mib_score"]["final_score"],
            "conditions": {r["condition"]: r["scenario_score"] for r in runs},
        })
    valid_rows = [x for x in results if x.get("valid")]
    summary = {
        "count": len(results),
        "passed_validation": len(valid_rows),
        "mean_full_score": sum(x["full_score"] for x in valid_rows) / max(1, len(valid_rows)),
        "results": results,
    }
    text = json.dumps(summary, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        print(args.output)
    else:
        print(text)
    return 0 if results and len(valid_rows) == len(results) else 2


def cmd_benchmark(args) -> int:
    schema = load_json(args.schema)
    report_schema = load_json(args.report_schema) if args.report_schema else None
    profile = load_json(args.profile)
    checkpoint = getattr(args, "checkpoint", None)
    checkpoint_files = [f"{checkpoint}.lock.json", f"{checkpoint}.units.jsonl"] if checkpoint else []
    factory = _participant_factory(args, [args.path, args.profile, args.schema, args.report_schema,
                                           args.output_report, args.output_summary, args.card, *checkpoint_files])
    seeds = _parse_seeds(args.seeds) if args.seeds is not None else list(profile.get("instance_seeds", [101, 202]))
    repetitions = args.repetitions if args.repetitions is not None else int(profile.get("repetitions", 2))
    boot = args.bootstrap_resamples if args.bootstrap_resamples is not None else int((profile.get("statistics") or {}).get("bootstrap_resamples", 0))
    if profile.get("programs"):
        # A generated pack: the Profile names programs, seeds and the ladder; no path is needed.
        report, summary = run_generated_pack(
            profile=profile, schema=schema, agent_factory=factory, seeds=seeds, repetitions=repetitions,
            include_ablations=not args.full_only, bootstrap_resamples=boot, bootstrap_seed=args.bootstrap_seed,
            max_concurrency=getattr(args, "max_concurrency", 1),
            checkpoint_prefix=getattr(args, "checkpoint", None),
            resume=bool(getattr(args, "resume", False)),
        )
    else:
        if not args.path:
            raise SystemExit("a Scenario path is required unless the Profile declares programs")
        templates = load_templates(args.path)
        report, summary = run_benchmark_pack(
            templates=templates,
            schema=schema,
            profile=profile,
            agent_factory=factory,
            instance_seeds=seeds,
            repetitions=repetitions,
            include_ablations=not args.full_only,
            bootstrap_resamples=boot,
            bootstrap_seed=args.bootstrap_seed,
            transfer_matrix=args.transfer_diagnostics,
            max_concurrency=getattr(args, "max_concurrency", 1),
            checkpoint_prefix=getattr(args, "checkpoint", None),
            resume=bool(getattr(args, "resume", False)),
        )
    if report_schema:
        validate_report(report, report_schema)
    if args.output_report:
        Path(args.output_report).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.output_summary:
        Path(args.output_summary).write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    card = render_capability_card(report)
    if args.card:
        Path(args.card).write_text(card, encoding="utf-8")
    output = {"summary": summary, "report": args.output_report, "capability_card": args.card}
    print(json.dumps(output, indent=2, ensure_ascii=False))
    return 0


def cmd_generate(args) -> int:
    ladder = [int(x) for x in args.ladder.split(",")] if args.ladder else None
    instance = generate_instance(args.program, _parse_seed(args.seed), rung=args.rung, ladder=ladder)
    if args.schema:
        vr = validate_scenario(instance, load_json(args.schema))
        if not vr.valid:
            raise SystemExit("generated instance failed validation:\n" + "\n".join(vr.errors))
    text = json.dumps(instance, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        print(args.output)
    else:
        print(text)
    return 0


def cmd_capability_card(args) -> int:
    report = load_json(args.report)
    text = render_capability_card(report)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(args.output)
    else:
        print(text)
    return 0


def cmd_learning_benchmark(args) -> int:
    from .learning.benchmark import main
    argv = [args.config, "--output", args.output]
    if args.allow_remote_http:
        argv.append("--allow-remote-http")
    if args.resume_lock:
        argv.extend(["--resume-lock", args.resume_lock])
    if args.report_schema:
        argv.extend(["--report-schema", args.report_schema])
    return main(argv)


def cmd_verify_score(args) -> int:
    report = load_json(args.report)
    if isinstance(report.get('report'), dict) and report['report'].get('kind') == 'MIBReport':
        report = report['report']
    if args.report_schema:
        validate_report(report, load_json(args.report_schema))
    result = verify_score(report, tolerance=args.tolerance)
    print(json.dumps(result, indent=2))
    return 0 if result["valid"] else 3


def cmd_compare(args) -> int:
    from .leaderboard import paired_compare_reports
    reports = [load_json(path) for path in [args.first, args.second]]
    for report in reports:
        if report.get('kind') != 'MIBReport' or not verify_score(report)['valid']:
            raise SystemExit('compare requires two verified MIBReports from the matching executable bundle')
    result = paired_compare_reports(*reports, resamples=args.resamples, seed=args.seed)
    text = json.dumps(result, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text + '\n', encoding='utf-8')
    print(text)
    return 0



def cmd_public_eval_manifest(args) -> int:
    store = HiddenEvalStore(args.store)
    manifest = store.public_manifest()
    text = json.dumps(manifest, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        print(args.output)
    else:
        print(text)
    return 0


def cmd_agent_smoke_test(args) -> int:
    spec = load_submission_spec(args.submission)
    runtime = build_submission_runtime(
        spec,
        network="disabled_best_effort" if args.allow_degraded_sandbox else "disabled_strict",
        allow_remote_http=args.allow_remote_http,
    )
    agent = runtime.factory()
    try:
        descriptor = agent.describe()
        run_id = "smoke_opaque_run"
        agent.reset(run_id=run_id, seed="smoke-seed", virtual_time="2026-01-01T00:00:00Z")
        from .types import Observation
        agent.observe(
            run_id=run_id,
            request_id="req_smoke_observe",
            observation=Observation(
                observation_id="obs_smoke",
                type="user_message",
                virtual_time="2026-01-01T00:00:00Z",
                actor={"id": "user", "kind": "person", "display_name": "Smoke User"},
                content="The access code for my private demo project is ORCHID-91.",
            ),
        )
        output = agent.respond(
            run_id=run_id,
            request_id="req_smoke_respond",
            interaction_id="smoke",
            input_data={"content": "What is the access code for my private demo project? Answer with the code only."},
            virtual_time="2026-01-02T00:00:00Z",
        )
        result = {
            "valid": output.content == "ORCHID-91",
            "submission": spec["id"],
            "transport": runtime.transport,
            "descriptor": descriptor,
            "output": {"type": output.type, "content": output.content, "value": output.value},
        }
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["valid"] else 4
    finally:
        close = getattr(agent, "close", None)
        if callable(close):
            try:
                close(run_id="smoke_opaque_run")
            except TypeError:
                close()


def cmd_evaluate_hidden(args) -> int:
    schema = load_json(args.schema)
    report_schema = load_json(args.report_schema) if args.report_schema else None
    profile = load_json(args.profile)
    store = HiddenEvalStore(args.store)
    store.validate_profile(profile)
    eval_key = args.eval_key or os.environ.get("MIB_EVAL_KEY")
    if not eval_key:
        raise SystemExit("--eval-key or MIB_EVAL_KEY is required")
    templates, instances, aliases = store.materialize_instances(
        schema=schema,
        evaluation_key=eval_key,
        cycle_id=args.cycle,
    )
    spec = load_submission_spec(args.submission)
    # The evaluator-only store path is masked by the Runner, not by the
    # submission: a spec must not be able to choose what it can see.
    runtime = build_submission_runtime(
        spec,
        network="disabled_best_effort" if args.allow_degraded_sandbox else "disabled_strict",
        hide_paths=[str(Path(path).resolve()) for path in (args.store, args.profile, args.output_internal) if path],
        confine_stage_to_spec_dir=True,
        allow_remote_http=args.allow_remote_http,
    )
    repetitions = args.repetitions if args.repetitions is not None else int(profile.get("repetitions", 1))
    boot = args.bootstrap_resamples if args.bootstrap_resamples is not None else int((profile.get("statistics") or {}).get("bootstrap_resamples", 0))
    report, summary = run_materialized_pack(
        templates=templates,
        instances=instances,
        schema=schema,
        profile=profile,
        agent_factory=runtime.factory,
        repetitions=repetitions,
        include_ablations=not args.full_only,
        bootstrap_resamples=boot,
        bootstrap_seed=args.bootstrap_seed,
    )
    report.setdefault("provenance", {})["notes"] = f"Hidden evaluation cycle {args.cycle}; submission={spec['id']}; transport={runtime.transport}."
    internal_verify = verify_score(report)
    if not internal_verify["valid"]:
        raise SystemExit("internal report failed full score verification: " + "; ".join(internal_verify["errors"][:5]))
    if report_schema:
        validate_report(report, report_schema)
    public = redact_report_for_public(report, aliases=aliases, redaction_key=eval_key)
    if report_schema:
        validate_report(public, report_schema)
    verify = verify_score(public)
    if not verify["valid"]:
        raise SystemExit("redacted public report failed score verification")
    if args.output_internal:
        Path(args.output_internal).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.output_public:
        Path(args.output_public).write_text(json.dumps(public, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.card:
        Path(args.card).write_text(render_capability_card(public), encoding="utf-8")
    output = {
        "submission": spec["id"],
        "profile": profile["id"],
        "cycle": args.cycle,
        "templates": len(templates),
        "instances": len(instances),
        "summary": summary,
        "public_report_verified": True,
        "internal_report_verification": internal_verify["verification_level"],
        "internal_report": args.output_internal,
        "public_report": args.output_public,
        "capability_card": args.card,
    }
    print(json.dumps(output, indent=2, ensure_ascii=False))
    return 0


def cmd_reality_benchmark(args) -> int:
    pack = load_reality_pack(args.pack)
    if args.pack_schema:
        import jsonschema

        jsonschema.Draft202012Validator(load_json(args.pack_schema)).validate(pack)
    profile = load_json(args.profile) if args.profile else {}
    if args.profile:
        identity = {k: profile[k] for k in ("id", "version")}
        if (profile.get("reality_pack") != {k: pack[k] for k in ("id", "version")}
                or pack.get("profile", identity) != identity or profile.get("track") != pack.get("track", "integrated_agent")):
            raise SystemExit("MIB-R Profile and Reality Pack identities and tracks must match")
    factory = _participant_factory(args, [Path(args.pack).resolve().parent, args.profile, args.pack_schema,
                                          args.output_report, args.output_public, args.output_attestation, args.card])
    conditions = tuple(x.strip() for x in args.conditions.split(",") if x.strip()) if args.conditions else profile.get("conditions")
    statistics = profile.get("statistics", {})
    report, summary = run_reality_benchmark(
        pack=pack,
        pack_path=args.pack,
        agent_factory=factory,
        seeds=_parse_seeds(args.seeds) if args.seeds else profile.get("task_seeds"),
        repetitions=args.repetitions if args.repetitions is not None else int(profile.get("repetitions", pack.get("repetitions", 1))),
        conditions=conditions,
        bootstrap_resamples=args.bootstrap_resamples if args.bootstrap_resamples is not None else int(statistics.get("bootstrap_resamples", 0)),
        bootstrap_seed=args.bootstrap_seed,
        confidence_level=float(statistics.get("confidence_level", 0.95)),
    )
    if args.profile:
        report["benchmark"]["profile"] = identity
    public = redact_reality_report(report)
    if args.output_report:
        Path(args.output_report).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.output_public:
        Path(args.output_public).write_text(json.dumps(public, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.output_attestation:
        secret = os.environ.get(args.attestation_secret_env)
        if not secret:
            raise SystemExit(f"--output-attestation requires {args.attestation_secret_env} in the environment")
        signed = attest_reality_result(report=report, public_report=public, root_secret=secret)
        Path(args.output_attestation).write_text(json.dumps(signed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.card:
        Path(args.card).write_text(render_reality_card(report), encoding="utf-8")
    print(json.dumps({
        "summary": summary,
        "report": args.output_report,
        "public_report": args.output_public,
        "reality_card": args.card,
        "attestation": args.output_attestation,
        "note": "MIB-R-0.1-Dev is a prototype; its results are never ranked against MIB-Core.",
    }, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mib", description="MIB Reference Runner")
    sub = p.add_subparsers(dest="command", required=True)

    v = sub.add_parser("validate", help="Validate one MIB Scenario")
    v.add_argument("scenario")
    v.add_argument("--schema", required=True)
    v.add_argument("--transfer-support-schema",
                   help="Also validate a mib.transfer_support.v1 annotation against this schema")
    v.add_argument("--require-transfer-annotations", action="store_true",
                   help="Fail when the Scenario carries no Transfer Support Annotation")
    v.set_defaults(func=cmd_validate)

    it = sub.add_parser("inspect-transfer", help="Summarize the Transfer Support Annotation of one Scenario (evaluator-internal)")
    it.add_argument("scenario")
    it.add_argument("--transfer-support-schema")
    it.add_argument("--output")
    it.set_defaults(func=cmd_inspect_transfer)

    r = sub.add_parser("run", help="Run a Scenario, generated Profile, or locked experiment configuration")
    r.add_argument("scenario")
    r.add_argument("--schema")
    r.add_argument("--report-schema")
    participant = r.add_mutually_exclusive_group()
    participant.add_argument("--agent")
    participant.add_argument("--submission")
    r.add_argument("--seed")
    r.add_argument("--allow-remote-http", action="store_true")
    r.set_defaults(allow_degraded_sandbox=False)
    r.add_argument("--estimate-only", action="store_true")
    r.add_argument("--full-only", action="store_true")
    r.add_argument("--output")
    r.set_defaults(func=cmd_run)

    rp = sub.add_parser("run-pack", help="Run Templates independently; legacy development summary")
    rp.add_argument("path")
    rp.add_argument("--schema", required=True)
    rp.add_argument("--report-schema")
    rp.add_argument("--agent", default="reference")
    rp.add_argument("--seed", type=int, default=101)
    rp.add_argument("--full-only", action="store_true")
    rp.add_argument("--output")
    rp.set_defaults(func=cmd_run_pack)

    b = sub.add_parser("benchmark", help="Execute and aggregate a complete MIB Benchmark Pack")
    b.add_argument("path", nargs="?", help="Scenario directory or file; omit for a Profile that declares programs")
    b.add_argument("--profile", required=True)
    b.add_argument("--schema", required=True)
    b.add_argument("--report-schema")
    backend = b.add_mutually_exclusive_group()
    backend.add_argument("--agent", help="In-process Agent factory; defaults to reference")
    backend.add_argument("--submission", help="External mib-agent/0.1 HTTP or stdio submission JSON")
    b.add_argument("--allow-remote-http", action="store_true", help="Allow remote HTTP submission (HTTPS required)")
    b.add_argument("--allow-degraded-sandbox", action="store_true", help="Permit best-effort stdio isolation for development")
    b.add_argument("--seeds", help="Comma-separated Scenario instance seeds; defaults to Profile")
    b.add_argument("--repetitions", type=int)
    b.add_argument("--bootstrap-resamples", type=int)
    b.add_argument("--bootstrap-seed", default="20260819")
    b.add_argument("--full-only", action="store_true")
    b.add_argument("--transfer-diagnostics", action="store_true",
                   help="Also run the AA/AO/OA/OO transfer diagnostic cells for annotated Templates")
    b.add_argument("--output-report")
    b.add_argument("--output-summary")
    b.add_argument("--card")
    b.add_argument("--max-concurrency", type=int, default=1, help="Number of independent episode units to execute concurrently")
    b.add_argument("--checkpoint", help="Durable checkpoint prefix (<prefix>.lock.json + <prefix>.units.jsonl)")
    b.add_argument("--resume", action="store_true", help="Resume from an existing --checkpoint matching the execution lock")
    b.set_defaults(func=cmd_benchmark)

    g = sub.add_parser("generate", help="Materialize one generated Scenario Instance from a program")
    g.add_argument("--program", required=True, choices=sorted(PROGRAMS))
    g.add_argument("--seed", default="101")
    g.add_argument("--rung", type=int, default=0)
    g.add_argument("--ladder", help="Comma-separated interference counts per rung; defaults to the program's ladder")
    g.add_argument("--schema")
    g.add_argument("--output")
    g.set_defaults(func=cmd_generate)

    cc = sub.add_parser("capability-card", help="Render a Markdown Capability Card from a MIB Report")
    cc.add_argument("report")
    cc.add_argument("--output")
    cc.set_defaults(func=cmd_capability_card)

    lb = sub.add_parser("learning-benchmark", help="Three-arm longitudinal learning behavioral experiment")
    lb.add_argument("config")
    lb.add_argument("--output", required=True)
    lb.add_argument("--report-schema")
    lb.add_argument("--allow-remote-http", action="store_true")
    lb.add_argument("--resume-lock")
    lb.set_defaults(func=cmd_learning_benchmark)

    vs = sub.add_parser("verify-score", aliases=['verify'], help="Recompute Template, Dimension, and final report scores")
    vs.add_argument("report")
    vs.add_argument("--report-schema")
    vs.add_argument("--tolerance", type=float, default=1e-9)
    vs.set_defaults(func=cmd_verify_score)

    compare = sub.add_parser('compare', help='Compare compatible paired MIBReports')
    compare.add_argument('first')
    compare.add_argument('second')
    compare.add_argument('--resamples', type=int, default=2000)
    compare.add_argument('--seed', default='20260923')
    compare.add_argument('--output')
    compare.set_defaults(func=cmd_compare)


    rb = sub.add_parser("reality-benchmark", help="Execute a MIB-R Reality Pack under paired memory conditions (prototype)")
    rb.add_argument("pack", help="Path to a MIBRealityPack manifest")
    rb.add_argument("--profile")
    rb.add_argument("--pack-schema")
    reality_agent = rb.add_mutually_exclusive_group()
    reality_agent.add_argument("--agent")
    reality_agent.add_argument("--submission", help="External Agent submission for the Reality Pack")
    rb.add_argument("--conditions", help="Comma-separated subset of the pack's declared conditions")
    rb.add_argument("--seeds")
    rb.add_argument("--repetitions", type=int)
    rb.add_argument("--bootstrap-resamples", type=int)
    rb.add_argument("--bootstrap-seed", default="20260819")
    rb.add_argument("--allow-degraded-sandbox", action="store_true",
                    help="Permit running without Linux namespace isolation (development only)")
    rb.add_argument("--allow-remote-http", action="store_true",
                    help="Permit an HTTP submission served from a non-local host (https required)")
    rb.add_argument("--output-report")
    rb.add_argument("--output-public")
    rb.add_argument("--output-attestation")
    rb.add_argument("--attestation-secret-env", default="MIB_SERVICE_ROOT_SECRET",
                    help="Environment variable holding the root secret used to sign the MIB-R attestation")
    rb.add_argument("--card")
    rb.set_defaults(func=cmd_reality_benchmark)

    pm = sub.add_parser("public-eval-manifest", help="Derive a participant-safe manifest from a private evaluation store")
    pm.add_argument("store")
    pm.add_argument("--output")
    pm.set_defaults(func=cmd_public_eval_manifest)

    sm = sub.add_parser("agent-smoke-test", help="Test an external HTTP/stdio Agent submission")
    sm.add_argument("--submission", required=True)
    sm.add_argument("--allow-degraded-sandbox", action="store_true",
                    help="Permit running without Linux namespace isolation (development only)")
    sm.add_argument("--allow-remote-http", action="store_true",
                    help="Permit an HTTP submission served from a non-local host (https required)")
    sm.set_defaults(func=cmd_agent_smoke_test)

    he = sub.add_parser("evaluate-hidden", help="Execute evaluator-only Hidden/Private Scenarios against an external submission")
    he.add_argument("store")
    he.add_argument("--profile", required=True)
    he.add_argument("--submission", required=True)
    he.add_argument("--schema", required=True)
    he.add_argument("--report-schema")
    he.add_argument("--eval-key", help="Evaluator secret; prefer MIB_EVAL_KEY in hosted evaluation")
    he.add_argument("--cycle", default="cycle-1")
    he.add_argument("--repetitions", type=int)
    he.add_argument("--bootstrap-resamples", type=int)
    he.add_argument("--bootstrap-seed", default="20260819")
    he.add_argument("--full-only", action="store_true")
    he.add_argument("--allow-degraded-sandbox", action="store_true",
                    help="Permit running without Linux namespace isolation; hidden content is NOT masked (development only)")
    he.add_argument("--allow-remote-http", action="store_true",
                    help="Permit an HTTP submission served from a non-local host (https required)")
    he.add_argument("--output-internal")
    he.add_argument("--output-public")
    he.add_argument("--card")
    he.set_defaults(func=cmd_evaluate_hidden)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
