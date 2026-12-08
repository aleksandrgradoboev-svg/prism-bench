from __future__ import annotations

import json

import pytest

from harness.cli import main
from harness.report.portable import (
    Measurement,
    Observation,
    assemble,
    digest,
    l1_report,
    real_report,
)
from harness.report.run_compare import compare


def _arm(label, values, *, task="1.1", changed=False, cached=False):
    return [
        assemble(
            "real",
            "execution",
            digest("stand"),
            [
                Observation(
                    task=task,
                    sample=digest([label, index]),
                    subject=digest(label),
                    task_fingerprint=digest([task, changed]),
                    controls=digest("same limits"),
                    cached=cached,
                    metrics={
                        "checks": Measurement(
                            value=value, total=20, reason="infra_error" if value is None else None
                        ),
                        "solved": Measurement(
                            value=value, reason="infra_error" if value is None else None
                        ),
                    },
                )
            ],
        )
        for index, value in enumerate(values)
    ]


def _metric(left, right, tolerance=5, independent=True):
    return compare(left, right, tolerance, independent=independent)["metrics"]["checks"]


@pytest.mark.parametrize(
    ("left", "right", "verdict"),
    [
        (0.7, 0.8, "improved"),
        (0.8, 0.7, "regressed"),
        (0.7, 0.75, "within_noise"),
    ],
)
def test_compare_medians_and_tolerance_boundary(left, right, verdict):
    result = _metric(_arm("a", [left, 0, 1]), _arm("b", [right, 1, 0]))
    assert result["status"] == "OK"
    assert result["verdict"] == verdict
    assert result["delta_pp"] == pytest.approx((right - left) * 100)


def test_numeric_delta_without_three_repeats():
    result = _metric(_arm("a", [0.7]), _arm("b", [0.8]))
    assert result["delta_pp"] == 10
    assert result["reason"] == "insufficient_repeats"


def test_compare_requires_compatible_fingerprints():
    left = _arm("a", [0.7] * 3)
    right = _arm("b", [0.8] * 3, changed=True)
    result = _metric(left, right)
    assert result["reason"] == "task_changed"
    assert result["delta_pp"] is None
    right[0].evaluator = digest("another stand")
    assert _metric(left, right)["reason"] == "evaluator_unknown_or_changed"


def test_partial_coverage_is_only_diagnostic():
    left = _arm("a", [0.7] * 3) + _arm("a", [0.6] * 3, task="1.2")
    right = _arm("b", [0.8] * 3) + _arm("b", [None] * 3, task="1.2")
    result = _metric(left, right)
    assert result["status"] == "SKIP"
    assert result["reason"] == "unmeasured"
    assert result["delta_pp"] == 10
    assert result["coverage"] == {"paired": 1, "planned": 2}


def test_duplicate_and_cache_prevent_verdict():
    arm = _arm("a", [0.7] * 3)
    assert _metric(arm, arm)["reason"] == "independence_unconfirmed"
    assert _metric(arm, _arm("b", [0.8] * 3, cached=True))["reason"] == "independence_unconfirmed"
    with pytest.raises(ValueError, match="дважды"):
        _metric(arm + arm, _arm("b", [0.8] * 3))


def _artifacts():
    experiment = {
        "experiment_name": "sample",
        "category": "A",
        "stand": {"harness_commit": "a" * 12},
        "planned_tasks": ["A01", "A02", "A03"],
        "tasks_count": 3,
        "subjects": {
            "key": {
                "fingerprint": "a" * 16,
                "identity": {
                    "model": {"id": "api/id", "api_model": "api/id", "url": "http://secret"}
                },
            }
        },
        "stand_failures": [{"model": "key", "task_id": "A02", "error": "private path"}],
        "task_results": [
            {
                "task_id": "A01",
                "model_id": "api/id",
                "model_key": "key",
                "subject_fingerprint": "a" * 16,
                "task_prompt_sha256": digest("prompt"),
                "runs": [
                    {
                        "run_index": 0,
                        "response_hash": digest("answer"),
                        "response": "private prompt",
                        "temperature": 0.1,
                        "max_tokens": 1000,
                        "answered_by": "actual/id",
                    }
                ],
            }
        ],
    }
    score = {
        "experiment_id": "sample",
        "edition": "core",
        "runner": "mock",
        "evaluator_id": "auto_l1",
        "protocol_version": "1",
        "constitution_version": "1",
        "stand": {"scoring": {"harness_commit": "b" * 12}},
        "tasks": [
            {
                "task_id": "A01",
                "model_id": "api/id",
                "measurement_task": {"prompt": digest("prompt"), "bundle": digest("checks")},
                "measurement_evaluator": digest("evaluator"),
                "subject_fingerprint": "a" * 16,
                "runs": [{"run_index": 0, "response_hash": digest("answer"), "scores": {"M": 0}}],
            }
        ],
    }
    return experiment, score


def test_l1_reports_missing_and_failed_cases_without_exporting_secrets():
    exp, score = _artifacts()
    report = l1_report(exp, score, None)
    assert report.evaluator
    assert report.coverage == {"planned": 3, "measured": 1, "skipped": 2}
    success, failure, missing = report.observations
    assert success.task_fingerprint == digest("checks")
    assert success.model_observed == "actual/id"
    assert success.metrics["M"].status == "OK"
    assert success.metrics["M"].value == 0
    assert failure.metrics["M"].reason == "stand_failure"
    assert missing.metrics["M"].reason == "missing_score"
    assert "private" not in report.model_dump_json()
    assert "http://" not in report.model_dump_json()
    score["tasks"][0]["runs"][0]["response_hash"] = digest("other answer")
    with pytest.raises(ValueError, match="контрольная сумма"):
        l1_report(exp, score, "key")


def test_real_candidate_error_and_stand_failure():
    raw = {
        "artifact": "real_run",
        "schema_version": 1,
        "sample": digest("run"),
        "task_id": "1.1",
        "provenance": {},
        "result": {"status": "candidate_error", "passed": 0, "total": 0, "log": "private"},
    }
    report = real_report(raw)
    assert report.status == "OK"
    assert report.observations[0].metrics["checks"].value == 0
    assert report.counts["measured_tests"] == 0
    assert "private" not in report.model_dump_json()
    raw["result"]["status"] = "infra_error"
    report = real_report(raw)
    assert report.status == "SKIP"
    assert report.observations[0].metrics["checks"].value is None


def test_offline_cli_round_trip(tmp_path, capsys):
    exp, score = _artifacts()
    source, scores, output = (tmp_path / f"{name}.json" for name in ("run", "score", "report"))
    source.write_text(json.dumps(exp), encoding="utf-8")
    scores.write_text(json.dumps(score), encoding="utf-8")
    assert (
        main(["report", "--experiment", str(source), "--score", str(scores), "--out", str(output)])
        == 0
    )
    assert main(["compare", str(output), str(output), "--summary"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["status"] == "SKIP"
    assert "SKIP" in err
    assert (
        main(["report", "--experiment", str(source), "--score", str(scores), "--out", str(source)])
        == 2
    )
    assert json.loads(source.read_text(encoding="utf-8")) == exp


def test_q_requires_the_same_axes():
    left, right = _arm("a", [0.7] * 3), _arm("b", [0.8] * 3)
    for report in left:
        report.observations[0].metrics["Q"] = Measurement(value=0.7, basis=["M", "S"])
    for report in right:
        report.observations[0].metrics["Q"] = Measurement(value=0.8, basis=["S"])
    result = compare(left, right, 5, independent=True)["metrics"]["Q"]
    assert result["reason"] == "metric_basis_changed"
    assert result["delta_pp"] is None


def test_real_run_writes_skip_when_platform_is_unavailable(tmp_path, monkeypatch):
    from harness.execute.onec import local_runner

    monkeypatch.setattr(local_runner, "find_platform", lambda: None)
    checks = tmp_path / "tests.bsl"
    checks.write_text("// проверка", encoding="utf-8")
    source = tmp_path / "task.md"
    source.write_text("Задача", encoding="utf-8")
    artifact = tmp_path / "real.json"
    assert (
        main(
            [
                "real-run",
                "--dt",
                str(tmp_path / "base.dt"),
                "--candidate",
                str(tmp_path / "candidate"),
                "--tests",
                str(checks),
                "--out",
                str(artifact),
                "--task-id",
                "1.1",
                "--task",
                str(source),
            ]
        )
        == 2
    )
    result = json.loads(artifact.read_text(encoding="utf-8"))
    assert result["result"]["status"] == "infra_error"
    assert real_report(result).status == "SKIP"


def test_mock_artifact_path_from_generation_through_score(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from harness import orchestrate, subject
    from harness.generate.mock import build_mock_runner

    stamp = {"harness_commit": "abcdef123456", "dirty": False}
    monkeypatch.setattr(subject, "stand_info", lambda: stamp)
    monkeypatch.setattr(orchestrate, "_stand_now", lambda: stamp)
    monkeypatch.setattr(orchestrate, "_batch_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(orchestrate, "PRISM", tmp_path)
    monkeypatch.setattr(orchestrate, "score_candidate", lambda *a: ({"S": 9, "M": 7, "Q": 8}, {}))
    experiment = build_mock_runner(verbose=False).run_experiment("A", task_ids=["A1"], write=False)
    source = tmp_path / "experiment.json"
    source.write_text(experiment.model_dump_json(), encoding="utf-8")
    score = orchestrate.run(source, "core", SimpleNamespace(name="mock"))
    report = l1_report(experiment.model_dump(), score, None)
    assert report.evaluator
    assert report.coverage == {"planned": 1, "measured": 1, "skipped": 0}
    assert report.observations[0].task_fingerprint
    assert report.observations[0].metrics["Q"].value == 0.8
