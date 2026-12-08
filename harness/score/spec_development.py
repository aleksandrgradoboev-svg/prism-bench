"""Парная оценка результатов одной руки разработки по проверкам 9б-2."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from harness.execute.onec import local_runner as lr
from harness.execute.onec import realistic as rl
from harness.execute.onec.real_case import load_check, run_check
from harness.execute.onec.runner import OneCRunResult


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate: Path
    developer_fingerprint: str = Field(pattern=r"^[A-Fa-f0-9]{16,64}$")


class Comparison(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: Path
    spec_sha256: str = Field(pattern=r"^[A-Fa-f0-9]{64}$")
    baseline: Submission
    with_spec: Submission
    dt: Path
    mode: Literal["server", "client", "rights", "effective-rights"]
    checks: Path
    etalon: Path | None = None
    ibcmd: Path | None = None


def _utility(baseline: OneCRunResult, with_spec: OneCRunResult) -> dict:
    result = {"baseline": baseline.model_dump(), "with_spec": with_spec.model_dump()}
    scores = []
    for run in (baseline, with_spec):
        if run.status == "candidate_error":
            scores.append(0.0)
        elif run.status == "ok" and run.total > 0 and 0 <= run.passed <= run.total:
            scores.append(run.passed / run.total)
        else:
            return {
                "status": "no_result",
                "reason": "нет измеримого результата одного из плеч",
                **result,
            }
    if baseline.status == with_spec.status == "ok" and baseline.total != with_spec.total:
        return {"status": "no_result", "reason": "плечи выполнили разное число проверок", **result}
    return {
        "status": "ok",
        "baseline_score": scores[0],
        "with_spec_score": scores[1],
        "delta_points": (scores[1] - scores[0]) * 100,
        **result,
    }


def compare_development(path: Path, answer_sha256: str, work_root: Path) -> dict:
    case = Comparison.model_validate_json(path.read_text(encoding="utf-8-sig"))
    if case.spec_sha256.casefold() != answer_sha256:
        raise ValueError("парная проверка относится к другой версии постановки")
    if (
        case.baseline.developer_fingerprint.casefold()
        != case.with_spec.developer_fingerprint.casefold()
    ):
        raise ValueError(
            "у исходного задания и задания с постановкой разные отпечатки разработчика"
        )
    parent = path.resolve().parent
    task_sha256 = rl.file_sha256(parent / case.task)
    check = load_check(
        case.mode,
        parent / case.checks,
        parent / case.etalon if case.etalon else None,
        parent / case.ibcmd if case.ibcmd else None,
    )
    candidates = [parent / submission.candidate for submission in (case.baseline, case.with_spec)]
    for candidate in candidates:
        if not candidate.is_dir():
            raise ValueError(f"каталог результата разработчика не найден: {candidate}")
    exe = lr.find_platform()
    if exe is None:
        return {"status": "no_result", "reason": lr.unavailable_reason()}

    template = rl.prepare_template(parent / case.dt, work_root / "templates", exe)
    provenance = {
        "developer_fingerprint": case.baseline.developer_fingerprint.casefold(),
        "task_sha256": task_sha256,
        "dt_sha256": template.dt_sha256,
        "platform": template.platform,
        "mode": check.mode,
        "checks_sha256": check.sha256,
        "etalon_sha256": rl.tree_sha256(check.etalon) if check.etalon is not None else None,
        "baseline_candidate_sha256": rl.tree_sha256(candidates[0]),
        "with_spec_candidate_sha256": rl.tree_sha256(candidates[1]),
    }
    with TemporaryDirectory(prefix="spec-", dir=work_root) as directory:
        root = Path(directory)
        baseline, _ = run_check(
            exe, template, root / "baseline", candidates[0], check, root / "etalon"
        )
        with_spec, _ = run_check(
            exe, template, root / "with-spec", candidates[1], check, root / "etalon"
        )
    return {**_utility(baseline, with_spec), "provenance": provenance}
