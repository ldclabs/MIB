"""Fixed-opportunity twin evidence; repetitions stay inside Instances.

Measurement 0.5.0 gates on the content-following effect: for every frozen
changed-probe opportunity, whether the output carries the twin value under
the twin history minus whether it already carried that value under the
original history. The denominator is fixed, correctness never selects it,
and a system with no memory or a constant answer has an expected effect of
zero, independent of its accuracy. Joint twin success (both answers fully
correct) remains a diagnostic; it approximates accuracy squared and is not a
dependence test. Conditional tracking remains a diagnostic in scoring.py.

Supported inference methods (``profile.memory_dependence.inference_method``):
- ``stratified_instance_cluster_percentile`` (default, 0.5.0 compatibility):
  empirical stratified Instance-cluster percentile bootstrap.
- ``stratified_paired_permutation``: exact sign-flip permutation test for
  small instance counts (<= 14) or deterministic Monte Carlo sign-flip
  permutation for larger packs, with permutation-inverted confidence lower
  bound and exact/MC p-value against H0: CFE <= 0.
- ``hierarchical_beta_binomial``: conjugate Jeffreys Beta-Binomial posterior
  over paired twin/full follow indicators across fixed Program strata,
  avoiding [1.0, 1.0] small-sample interval degeneracy.

Supported gate scopes (``profile.memory_dependence.gate_scope``):
- ``per_dimension`` (default): every weighted dimension's own lower bound
  must meet ``floor``.
- ``pooled_with_positive_dimensions``: the pooled cross-dimension CFE lower
  bound must meet ``floor`` (and permutation p <= 1 - confidence_level when
  using permutation inference), every weighted dimension must meet coverage
  and minimum instance counts, and every weighted dimension's point estimate
  must be strictly greater than ``min_dimension_cfe`` (default 0.0).
"""
from __future__ import annotations

import random
from collections import defaultdict
from typing import Any

from .scoring import TWIN_CONDITIONS, mean, ci_percentile

METRIC = 'joint_twin_success'
CFE_METRIC = 'content_following_effect'
DEFAULT_INFERENCE_METHOD = 'stratified_instance_cluster_percentile'
INFERENCE_METHODS = frozenset({
    DEFAULT_INFERENCE_METHOD,
    'stratified_paired_permutation',
    'hierarchical_beta_binomial',
})
DEFAULT_GATE_SCOPE = 'per_dimension'
GATE_SCOPES = frozenset({
    DEFAULT_GATE_SCOPE,
    'pooled_with_positive_dimensions',
})
_EXACT_PERMUTATION_MAX_INSTANCES = 14


def counterfactual_plan(scenario):
    probes = {p['id']: p for p in scenario.get('probes', [])}
    return [{'ablation_id': a['id'], 'probe_id': pid, 'dimensions': probes[pid].get('dimensions', [])}
            for a in scenario.get('ablations', [])
            if a['kind'] in {'counterfactual_content', 'counterfactual_policy'}
            for pid in sorted(set(a.get('probes', []))) if float(probes[pid].get('weight', 1)) > 0]


def joint_evidence(runs):
    rows = defaultdict(list)
    # Runs from measurement 0.5.0 carry cross-oracle matches; older reports
    # keep exactly their original evidence rows.
    with_cross = any(
        'counterfactual_cross' in p or 'follows' in (p.get('counterfactual') or {})
        for r in runs for p in r.get('probe_results', [])
    )
    for full in (r for r in runs if r['condition'] == 'full'):
        plan = full.get('validity', {}).get('counterfactual_plan', [])
        base = {p['probe_id']: p for p in full.get('probe_results', [])}
        twins = {r.get('ablation_id'): r for r in runs
                 if r['condition'] in TWIN_CONDITIONS and r['repetition'] == full['repetition']}
        for opportunity in plan:
            twin = twins.get(opportunity['ablation_id'], {})
            probe = next((p for p in twin.get('probe_results', []) if p['probe_id'] == opportunity['probe_id']), {})
            original = base.get(opportunity['probe_id'], {})
            valid = (full.get('validity', {}).get('runner_valid') is True
                     and twin.get('validity', {}).get('runner_valid') is True
                     and twin.get('validity', {}).get('causal_pair_valid') is True
                     and original.get('outcome') == probe.get('outcome') == 'scored'
                     and float(probe.get('weight', 0)) > 0)
            success = valid and float(original.get('score', 0)) >= 1 and float(probe.get('score', 0)) >= 1
            follows_twin = valid and bool((probe.get('counterfactual') or {}).get('follows'))
            follows_full = valid and bool((original.get('counterfactual_cross') or {}).get(opportunity['ablation_id']))
            for dimension in opportunity['dimensions']:
                rows[dimension].append((int(valid), int(success), int(follows_twin), int(follows_full)))
    out = []
    for d, values in sorted(rows.items()):
        row = {'dimension': d, 'total_n': len(values), 'valid_n': sum(v[0] for v in values),
               'successes': sum(v[1] for v in values), 'joint_score': mean([v[1] for v in values])}
        if with_cross:
            row.update(twin_follow_n=sum(v[2] for v in values), full_follow_n=sum(v[3] for v in values),
                       content_following_effect=mean([v[2] - v[3] for v in values]))
        out.append(row)
    return out


def _stratified_bootstrap_ci(
    strata: dict[str, list[float]],
    *,
    level: float,
    resamples: int,
    seed: str,
) -> dict[str, Any]:
    rng = random.Random(seed)
    boot = [
        mean([mean([rng.choice(scores) for _ in scores]) for scores in strata.values()])
        for _ in range(resamples)
    ]
    ci = ci_percentile(boot, level, DEFAULT_INFERENCE_METHOD, resamples, seed)
    ci['degenerate'] = len(set(boot)) == 1
    return ci


def _weighted_items(strata: dict[str, list[float]]) -> list[tuple[float, float]]:
    """Return (weight, value) pairs matching equal-stratum mean."""
    num_strata = len(strata)
    if not num_strata:
        return []
    out: list[tuple[float, float]] = []
    for scores in strata.values():
        if not scores:
            continue
        w = 1.0 / (num_strata * len(scores))
        for val in scores:
            out.append((w, float(val)))
    return out


def _permutation_pvalue(
    items: list[tuple[float, float]],
    *,
    theta0: float,
    resamples: int,
    seed: str,
) -> tuple[float, bool, int]:
    """One-sided paired sign-flip p-value for H0: stratified mean <= theta0."""
    contribs = [w * (val - theta0) for w, val in items]
    observed = sum(contribs)
    m = len(contribs)
    if m == 0:
        return 1.0, True, 0
    eps = 1e-12
    if m <= _EXACT_PERMUTATION_MAX_INSTANCES:
        # Exact enumeration over all 2^m sign assignments via iterative expansion.
        sums = [0.0]
        for a in contribs:
            sums = [s + a for s in sums] + [s - a for s in sums]
        ge = sum(1 for s in sums if s >= observed - eps)
        total = len(sums)
        return ge / total, True, total
    rng = random.Random(seed)
    ge = 0
    for _ in range(resamples):
        s = 0.0
        for a in contribs:
            s += a if rng.getrandbits(1) else -a
        if s >= observed - eps:
            ge += 1
    # Phipson-Smyth exact Monte Carlo p-value correction.
    return (ge + 1) / (resamples + 1), False, resamples


def _stratified_permutation_ci(
    strata: dict[str, list[float]],
    *,
    level: float,
    resamples: int,
    seed: str,
) -> tuple[dict[str, Any], float]:
    """Paired sign-flip permutation p-value (at H0=0) and inverted lower bound."""
    items = _weighted_items(strata)
    point = sum(w * v for w, v in items)
    alpha = 1.0 - level
    p_zero, exact, draws = _permutation_pvalue(items, theta0=0.0, resamples=resamples, seed=seed)

    # Invert the one-sided level-alpha sign-flip test on shifted differences
    # d_i - theta0 to obtain a conservative lower bound in [-1.0, point].
    # Under H0: mu = theta0, decreasing theta0 increases observed - perm_null.
    lo_bound = -1.0
    hi_bound = point
    p_lo, _, _ = _permutation_pvalue(items, theta0=lo_bound, resamples=resamples, seed=seed)
    if p_lo > alpha:
        lower = -1.0
    else:
        for _ in range(28):
            mid = 0.5 * (lo_bound + hi_bound)
            p_mid, _, _ = _permutation_pvalue(items, theta0=mid, resamples=resamples, seed=seed)
            if p_mid <= alpha:
                lo_bound = mid
            else:
                hi_bound = mid
        lower = lo_bound

    # Mirror for upper bound by testing negated values.
    neg_items = [(w, -v) for w, v in items]
    lo_u, hi_u = -1.0, -point
    p_u_lo, _, _ = _permutation_pvalue(neg_items, theta0=lo_u, resamples=resamples, seed=seed + ':u')
    if p_u_lo > alpha:
        upper = 1.0
    else:
        for _ in range(28):
            mid = 0.5 * (lo_u + hi_u)
            p_mid, _, _ = _permutation_pvalue(neg_items, theta0=mid, resamples=resamples, seed=seed + ':u')
            if p_mid <= alpha:
                lo_u = mid
            else:
                hi_u = mid
        upper = -lo_u

    vals = [v for _, v in items]
    ci = {
        'method': 'stratified_paired_permutation',
        'level': level,
        'one_sided_alpha': alpha,
        'lower': max(-1.0, min(point, lower)),
        'upper': min(1.0, max(point, upper)),
        'exact': exact,
        'resamples': draws,
        'seed': seed,
        'p_value': p_zero,
        'degenerate': len(set(vals)) <= 1,
    }
    return ci, p_zero


def _hierarchical_beta_binomial_ci(
    strata_rates: dict[str, list[tuple[float, float]]],
    *,
    level: float,
    resamples: int,
    seed: str,
    prior_alpha: float = 0.5,
    prior_beta: float = 0.5,
    paired_diff: bool = True,
) -> dict[str, Any]:
    """Stratified conjugate Beta-Binomial posterior interval over fixed Program strata.

    Uses a symmetric neutral prior Beta(prior_alpha, prior_beta) on both twin
    and full follow probabilities per stratum (prior E[CFE] = 0), avoiding
    degenerate [1.0, 1.0] intervals at small N while keeping zero-memory false
    positives near zero.
    """
    a0 = max(1e-6, float(prior_alpha))
    b0 = max(1e-6, float(prior_beta))
    stratum_params: list[tuple[float, float, float, float]] = []
    for rows in strata_rates.values():
        n_s = float(len(rows))
        if n_s <= 0:
            continue
        kt = sum(max(0.0, min(1.0, r[0])) for r in rows)
        kf = sum(max(0.0, min(1.0, r[1])) for r in rows)
        stratum_params.append((a0 + kt, b0 + max(0.0, n_s - kt), a0 + kf, b0 + max(0.0, n_s - kf)))

    rng = random.Random(seed)
    n_strata = len(stratum_params)
    draws: list[float] = []
    for _ in range(max(200, resamples)):
        acc = 0.0
        for at, bt, af, bf in stratum_params:
            pt = rng.betavariate(at, bt)
            pf = rng.betavariate(af, bf) if paired_diff else 0.0
            acc += pt - pf
        draws.append(acc / n_strata)
    draws.sort()
    # One-sided lower tail at (1 - level) matches directional dependence testing;
    # symmetric two-sided upper tail at level keeps the credible band informative.
    alpha = 1.0 - level
    lo_idx = max(0, min(len(draws) - 1, int(alpha * (len(draws) - 1))))
    hi_idx = max(0, min(len(draws) - 1, int((1.0 - alpha / 2.0) * (len(draws) - 1))))
    return {
        'method': 'hierarchical_beta_binomial',
        'level': level,
        'one_sided_alpha': alpha,
        'lower': draws[lo_idx],
        'upper': draws[hi_idx],
        'posterior_mean': mean(draws),
        'prior_alpha': a0,
        'prior_beta': b0,
        'resamples': len(draws),
        'seed': seed,
        'degenerate': False,
    }


def _infer_ci(
    *,
    method: str,
    strata: dict[str, list[float]],
    strata_rates: dict[str, list[tuple[float, float]]],
    level: float,
    resamples: int,
    seed: str,
    prior_alpha: float,
    prior_beta: float,
    paired_diff: bool,
) -> tuple[dict[str, Any], float | None]:
    if method == DEFAULT_INFERENCE_METHOD:
        return _stratified_bootstrap_ci(strata, level=level, resamples=resamples, seed=seed), None
    if method == 'stratified_paired_permutation':
        return _stratified_permutation_ci(strata, level=level, resamples=resamples, seed=seed)
    if method == 'hierarchical_beta_binomial':
        return (
            _hierarchical_beta_binomial_ci(
                strata_rates,
                level=level,
                resamples=resamples,
                seed=seed,
                prior_alpha=prior_alpha,
                prior_beta=prior_beta,
                paired_diff=paired_diff,
            ),
            None,
        )
    raise ValueError(f'unsupported memory_dependence inference_method: {method!r}')


def joint_dependence(instances, profile, field='joint_score', metric=METRIC):
    """Stratified Instance-cluster gate for one per-Instance evidence field.

    ``total_n`` and ``eligible_n`` count run-level changed-probe pairs across
    repetitions, whereas ``independent_instances`` and ``eligible_instances``
    count independent Instances (with repetitions averaged inside each Instance
    before inference).
    """
    policy = profile['memory_dependence']
    floor = float(policy.get('floor', .5))
    level = float(policy.get('confidence_level', .95))
    resamples = int(policy.get('bootstrap_resamples', 2000))
    method = str(policy.get('inference_method', DEFAULT_INFERENCE_METHOD))
    gate_scope = str(policy.get('gate_scope', DEFAULT_GATE_SCOPE))
    prior_alpha = float(policy.get('prior_alpha', 0.5))
    prior_beta = float(policy.get('prior_beta', 0.5))
    min_dim_cfe = float(policy.get('min_dimension_cfe', 0.0))
    if not 0 < level < 1 or resamples < 1:
        raise ValueError('invalid joint dependence confidence policy')
    if method not in INFERENCE_METHODS:
        raise ValueError(f'unsupported inference_method: {method!r}')
    if gate_scope not in GATE_SCOPES:
        raise ValueError(f'unsupported gate_scope: {gate_scope!r}')

    paired_diff = field == CFE_METRIC
    use_extended_fields = method != DEFAULT_INFERENCE_METHOD or gate_scope != DEFAULT_GATE_SCOPE
    base_seed = str(policy.get('bootstrap_seed', 'joint-twin-v1' if metric == METRIC else 'content-following-v1'))
    min_instances = int(policy.get('min_instances', 5))
    min_coverage = float(policy.get('min_coverage', 1))

    dimensions = []
    per_instance: dict[int, list[tuple[float, float, float, bool]]] = defaultdict(list)
    pooled_total = 0
    pooled_valid = 0

    for d, spec in profile.get('dimensions', {}).items():
        if float(spec.get('weight', 0)) <= 0:
            continue
        strata = defaultdict(list)
        strata_rates: dict[str, list[tuple[float, float]]] = defaultdict(list)
        total = valid = 0
        complete_instances = 0
        for index, inst in enumerate(instances):
            row = next((r for r in inst.get('joint_dependence_evidence', []) if r['dimension'] == d), None)
            if row is None or not row['total_n']:
                continue
            # A failed full run has no cross-oracle output, but its frozen
            # opportunities still count. Missing metric evidence contributes
            # zero effect and no valid pairs, never a smaller denominator.
            val = float(row.get(field, 0.0))
            strata[inst['template_id']].append(val)
            denom = float(row['total_n'])
            if paired_diff:
                pt = float(row.get('twin_follow_n', 0)) / denom if field in row else 0.0
                pf = float(row.get('full_follow_n', 0)) / denom if field in row else 0.0
            else:
                pt = float(row.get('successes', 0)) / denom if field in row else 0.0
                pf = 0.0
            strata_rates[inst['template_id']].append((pt, pf))

            if use_extended_fields:
                per_instance[index].append((val, pt, pf, field in row and row['valid_n'] == row['total_n']))

            total += row['total_n']
            pooled_total += row['total_n']
            if field in row:
                valid += row['valid_n']
                pooled_valid += row['valid_n']
                is_complete = int(row['valid_n'] == row['total_n'])
                complete_instances += is_complete

        n = sum(map(len, strata.values()))
        value = mean([mean(scores) for scores in strata.values()]) if n else None
        ci = None
        p_val = None
        if n and valid:
            seed = base_seed + ':' + d
            ci, p_val = _infer_ci(
                method=method,
                strata=strata,
                strata_rates=strata_rates,
                level=level,
                resamples=resamples,
                seed=seed,
                prior_alpha=prior_alpha,
                prior_beta=prior_beta,
                paired_diff=paired_diff,
            )
        coverage = valid / total if total else 0
        if not valid:
            ok = None
        elif gate_scope == 'pooled_with_positive_dimensions':
            ok = (
                complete_instances >= min_instances
                and coverage >= min_coverage
                and value is not None
                and value > min_dim_cfe
            )
        else:
            ok = (
                complete_instances >= min_instances
                and coverage >= min_coverage
                and ci is not None
                and ci['lower'] >= floor
                and (p_val is None or p_val <= (1.0 - level) + 1e-12)
            )
        dim_row: dict[str, Any] = {
            'dimension': d,
            'eligible': ok,
            'eligible_n': valid,
            'total_n': total,
            'coverage': coverage,
            'eligible_instances': complete_instances,
            'independent_instances': n,
            metric: value,
            'instance_tracking_lower_bound': ci['lower'] if ci else None,
            'ci': ci,
        }
        if p_val is not None:
            dim_row['p_value'] = p_val
        dimensions.append(dim_row)

    assessable = any(d['eligible'] is not None for d in dimensions)
    overall_value = mean([d[metric] for d in dimensions if d[metric] is not None]) if assessable else None

    pooled_block = None
    if use_extended_fields:
        # Dimensions measured on the same Instance receive the same draw/sign.
        pooled_strata: dict[str, list[float]] = defaultdict(list)
        pooled_strata_rates: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for index in sorted(per_instance):
            rows = per_instance[index]
            tid = instances[index]['template_id']
            pooled_strata[tid].append(mean([r[0] for r in rows]))
            pooled_strata_rates[tid].append((mean([r[1] for r in rows]), mean([r[2] for r in rows])))
        pooled_n = len(per_instance)
        pooled_ci = None
        pooled_p = None
        if pooled_n and pooled_valid:
            pooled_ci, pooled_p = _infer_ci(
                method=method,
                strata=pooled_strata,
                strata_rates=pooled_strata_rates,
                level=level,
                resamples=resamples,
                seed=base_seed + ':pooled',
                prior_alpha=prior_alpha,
                prior_beta=prior_beta,
                paired_diff=paired_diff,
            )
        pooled_cov = pooled_valid / pooled_total if pooled_total else 0.0
        pooled_ok = (
            None
            if not pooled_valid or pooled_ci is None
            else (
                pooled_cov >= min_coverage
                and pooled_ci['lower'] >= floor
                and (pooled_p is None or pooled_p <= (1.0 - level) + 1e-12)
            )
        )
        pooled_block = {
            metric: mean([mean(scores) for scores in pooled_strata.values()]) if pooled_valid else None,
            'lower_bound': pooled_ci['lower'] if pooled_ci else None,
            'ci': pooled_ci,
            **({'p_value': pooled_p} if pooled_p is not None else {}),
            'eligible_n': pooled_valid,
            'total_n': pooled_total,
            'coverage': pooled_cov,
            'eligible_instances': sum(all(r[3] for r in rows) for rows in per_instance.values()),
            'independent_instances': pooled_n,
            'eligible': pooled_ok,
        }

    if not assessable:
        overall_eligible = None
    elif gate_scope == 'pooled_with_positive_dimensions':
        overall_eligible = (
            pooled_block is not None
            and pooled_block['eligible'] is True
            and all(d['eligible'] is True for d in dimensions)
        )
    else:
        overall_eligible = all(d['eligible'] is True for d in dimensions)

    scope_note = (
        'Fixed Program strata; empirical Instance bootstrap. Degenerate/small-sample intervals do not establish population certainty.'
        if method == DEFAULT_INFERENCE_METHOD
        else (
            'Fixed Program strata; exact/Monte-Carlo paired sign-flip permutation test and inverted lower bound.'
            if method == 'stratified_paired_permutation'
            else 'Fixed Program strata; conjugate Jeffreys Beta-Binomial posterior credible bound over paired follow rates.'
        )
    )
    result: dict[str, Any] = {
        'metric': metric,
        'floor': floor,
        metric: overall_value,
        'eligible': overall_eligible,
        'eligible_n': sum(d['eligible_n'] for d in dimensions),
        'total_n': sum(d['total_n'] for d in dimensions),
        'dimensions': dimensions,
        'interval_scope': scope_note,
    }
    if use_extended_fields:
        result['inference_method'] = method
        result['gate_scope'] = gate_scope
        result['pooled'] = pooled_block
    return result


def assess_dependence(instances, metrics, profile):
    from .aggregation import canonical_instances, tracking_totals
    from .scoring import aggregate_dependence_evidence, memory_dependence
    units = canonical_instances(instances, profile)
    legacy = memory_dependence(metrics, profile, aggregate_dependence_evidence(units) if profile.get('programs') else None,
                               tracking_totals(units) if profile.get('programs') else None)
    metric = profile.get('memory_dependence', {}).get('metric')
    if metric == METRIC:
        legacy.update(joint_dependence(units, profile))
    elif metric == CFE_METRIC:
        joint = joint_dependence(units, profile)
        legacy.update(joint_dependence(units, profile, field=CFE_METRIC, metric=CFE_METRIC))
        legacy[METRIC] = joint[METRIC]
        for row in legacy['dimensions']:
            row[METRIC] = next((j[METRIC] for j in joint['dimensions'] if j['dimension'] == row['dimension']), None)
    return legacy
