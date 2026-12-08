"""Сравнение покрытия и медиан по одинаковым задачам."""

from __future__ import annotations

from collections import defaultdict
from statistics import median

from harness.report.portable import Observation, Report


def _cohort(reports: list[Report]) -> dict[str, list[Observation]]:
    rows = defaultdict(list)
    seen = set()
    for report in reports:
        for row in report.observations:
            key = (row.task, row.sample)
            if key in seen:
                raise ValueError("один замер дважды включён в одно плечо")
            seen.add(key)
            rows[row.task].append(row)
    return dict(rows)


def _single(values: set) -> bool:
    return len(values) == 1 and None not in values


def _fingerprints(rows: list[Observation]) -> set:
    return {row.task_fingerprint for row in rows}


def _verdict(delta: float, tolerance: float) -> str:
    if abs(delta) <= tolerance:
        return "within_noise"
    return "improved" if delta > 0 else "regressed"


def _result(delta: float | None, reason: str | None, tolerance: float | None) -> dict:
    if reason or delta is None or tolerance is None:
        return {"status": "SKIP", "reason": reason or "missing_tolerance", "delta_pp": delta}
    return {"status": "OK", "verdict": _verdict(delta, tolerance), "delta_pp": delta}


def _task_metric(
    axis: str, left: list[Observation], right: list[Observation], setup_issue: str | None
) -> dict:
    pair = (left, right)
    metrics = [[row.metrics[axis] for row in rows if axis in row.metrics] for rows in pair]
    measured = [[item.value for item in arm if item.value is not None] for arm in metrics]
    center = [median(arm) if arm else None for arm in measured]
    totals = {item.total for arm in metrics for item in arm if item.total is not None}
    issue = setup_issue
    if not left or not right:
        issue = "task_missing"
    elif issue is None and not _single(_fingerprints(left + right)):
        issue = (
            "task_fingerprint_missing" if None in _fingerprints(left + right) else "task_changed"
        )
    elif issue is None and not _single({row.controls for row in left + right}):
        issue = "controls_unknown_or_changed"
    elif issue is None and len(totals) > 1:
        issue = "test_count_changed"
    if (
        issue is None
        and len({tuple(item.basis) for arm in metrics for item in arm if item.value is not None})
        > 1
    ):
        issue = "metric_basis_changed"
    comparable = issue is None
    delta = (
        round((center[1] - center[0]) * 100, 10)
        if comparable and all(value is not None for value in center)
        else None
    )
    if issue is None and delta is None:
        issue = "unmeasured"
    if issue is None and any(
        len(values) != len(rows) for rows, values in zip(pair, measured, strict=True)
    ):
        issue = "partial_coverage"
    return {
        "status": "OK" if issue is None else "SKIP",
        "reason": issue,
        "delta_pp": delta,
        "checks": next(iter(totals)) if len(totals) == 1 else None,
        "baseline": center[0],
        "variant": center[1],
        "baseline_measured": len(measured[0]),
        "variant_measured": len(measured[1]),
    }


def _telemetry(cohort: dict[str, list[Observation]], name: str) -> dict:
    return {
        task: [row.telemetry[name] for row in rows if name in row.telemetry]
        for task, rows in sorted(cohort.items())
        if any(name in row.telemetry for row in rows)
    }


def compare(
    baseline: list[Report], variant: list[Report], tolerance: float | None, *, independent: bool
) -> dict:
    reports = baseline + variant
    cohorts = [_cohort(arm) for arm in (baseline, variant)]
    if len({(rep.kind, rep.scope) for rep in reports}) != 1:
        return {"schema_version": 1, "status": "SKIP", "reason": "scope_changed", "metrics": {}}
    task_ids = sorted(set(cohorts[0]) | set(cohorts[1]))
    rows = [row for arm in cohorts for observations in arm.values() for row in observations]
    evaluator_issue = (
        None if _single({rep.evaluator for rep in reports}) else "evaluator_unknown_or_changed"
    )
    axes = sorted({axis for row in rows for axis in row.metrics})
    results = {}
    subjects = [{row.subject for items in arm.values() for row in items} for arm in cohorts]
    observed = [
        {row.model_observed for items in arm.values() for row in items if row.model_observed}
        for arm in cohorts
    ]
    same_samples = {(task, row.sample) for task, items in cohorts[0].items() for row in items} & {
        (task, row.sample) for task, items in cohorts[1].items() for row in items
    }
    for axis in axes:
        per_task = {
            task: _task_metric(
                axis, cohorts[0].get(task, []), cohorts[1].get(task, []), evaluator_issue
            )
            for task in task_ids
            if any(axis in row.metrics for arm in cohorts for row in arm.get(task, []))
        }
        comparable = [item for item in per_task.values() if item["delta_pp"] is not None]
        # Доля пройденных тестов взвешена числом проверок каждой задачи; прочие метрики
        # усредняются по задачам с одинаковым весом.
        checks_known = (
            axis == "checks" and comparable and all(item["checks"] for item in comparable)
        )
        weights = [item["checks"] if checks_known else 1 for item in comparable]
        delta = (
            round(
                sum(
                    item["delta_pp"] * weight
                    for item, weight in zip(comparable, weights, strict=True)
                )
                / sum(weights),
                10,
            )
            if weights
            else None
        )
        issue = evaluator_issue
        if issue is None and axis == "checks" and comparable and not checks_known:
            issue = "test_count_unknown"
        if issue is None and any(item["reason"] for item in per_task.values()):
            reasons = {item["reason"] for item in per_task.values() if item["reason"]}
            issue = next(iter(reasons)) if len(reasons) == 1 else "partial_coverage"
        if issue is None and (
            not all(_single(s) for s in subjects) or any(len(m) > 1 for m in observed)
        ):
            issue = "subject_unknown_or_mixed"
        if issue is None and (
            min(
                min(item["baseline_measured"], item["variant_measured"])
                for item in per_task.values()
            )
            < 3
        ):
            issue = "insufficient_repeats"
        if issue is None and (same_samples or any(row.cached for row in rows) or not independent):
            issue = "independence_unconfirmed"
        results[axis] = {
            **_result(delta, issue, tolerance),
            "coverage": {"paired": len(comparable), "planned": len(per_task)},
            "tasks": per_task,
        }

    any_verdict = any(result["status"] == "OK" for result in results.values())
    return {
        "schema_version": 1,
        "status": "OK" if any_verdict else "SKIP",
        "reason": None if any_verdict else evaluator_issue or "no_metric_verdict",
        "tolerance_pp": tolerance,
        "kind": reports[0].kind,
        "scope": reports[0].scope,
        "baseline_subjects": sorted(s for s in subjects[0] if s),
        "variant_subjects": sorted(s for s in subjects[1] if s),
        "baseline_observed_models": sorted(observed[0]),
        "variant_observed_models": sorted(observed[1]),
        "metrics": results,
        "telemetry": {
            name: {
                "baseline": _telemetry(cohorts[0], name),
                "variant": _telemetry(cohorts[1], name),
            }
            for name in ("seconds", "tokens", "reported_cost")
        },
    }
