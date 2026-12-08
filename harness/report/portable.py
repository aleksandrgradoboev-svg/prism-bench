"""Переносимый отчёт о замерах и сравнение двух наборов наблюдений."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Version = Literal[1]
Identifier = Annotated[str, Field(pattern=r"^[\w.-]+(?:/[\w.+:@-]+)*$", max_length=160)]
Name = Annotated[str, Field(pattern=r"^[\w][\w.-]*$", max_length=160)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{7,64}$")]
Fraction = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Nonnegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Reason = Literal[
    "missing_score",
    "stand_failure",
    "unmeasured",
    "no_result",
    "infra_error",
    "candidate_error",
    "no_entry",
    "format_error",
    "cache_hit",
]


class Portable(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Measurement(Portable):
    value: Fraction | None = None
    status: Literal["OK", "SKIP"] = "SKIP"
    reason: Reason | None = None
    passed: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, gt=0)
    basis: list[Name] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_measurement(self):
        if self.value is None and self.reason is None:
            raise ValueError("пропуск требует причины")
        if self.passed is not None and (self.total is None or self.passed > self.total):
            raise ValueError("некорректное число пройденных проверок")
        self.status = "OK" if self.value is not None else "SKIP"
        return self


class Observation(Portable):
    task: Name
    sample: Digest
    task_fingerprint: Digest | None = None
    controls: Digest | None = None
    subject: Digest | None = None
    model_requested: Identifier | None = None
    model_observed: Identifier | None = None
    agent: Identifier | None = None
    cached: bool = False
    telemetry: dict[Literal["seconds", "tokens", "reported_cost"], Nonnegative] = Field(
        default_factory=dict
    )
    metrics: dict[Name, Measurement] = Field(min_length=1)


class Report(Portable):
    schema_version: Version = 1
    kind: Literal["l1", "real", "spec"]
    scope: Name
    evaluator: Digest | None = None
    corpus: Digest | None = None
    fingerprint: Digest | None = None
    status: Literal["OK", "SKIP"] = "SKIP"
    reason: Literal["unmeasured"] | None = "unmeasured"
    coverage: dict[Literal["planned", "measured", "skipped"], int] = Field(default_factory=dict)
    counts: dict[str, int] = Field(default_factory=dict)
    observations: list[Observation] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_samples(self):
        keys = {(row.task, row.sample) for row in self.observations}
        if len(keys) != len(self.observations):
            raise ValueError("один и тот же замер задачи указан дважды")
        return self


def read_json(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("ожидается JSON-объект")
    return data


def digest(value) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def task_bundle(path: Path) -> str:
    """Содержимое задачи, фикстур и проверок без привязки к абсолютному пути."""
    files = {}
    for file in sorted(path.rglob("*")):
        if file.is_file():
            raw = file.read_bytes()
            if file.suffix in {".yaml", ".md", ".bsl", ".json"}:
                raw = raw.replace(b"\r\n", b"\n")
            files[file.relative_to(path).as_posix()] = hashlib.sha256(raw).hexdigest()
    return digest(files)


def safe_id(value) -> str | None:
    if (
        isinstance(value, str)
        and len(value) <= 160
        and re.fullmatch(r"[\w.-]+(?:/[\w.+:@-]+)*", value)
        and not any(part in {".", ".."} for part in value.split("/"))
    ):
        return value
    return None


def stand_commit(stand: dict) -> str | None:
    commit = stand.get("harness_commit")
    # В релизном контейнере .git отсутствует, но commit передан при сборке.
    if stand.get("dirty") is True or not isinstance(commit, str):
        return None
    return commit if re.fullmatch(r"[a-f0-9]{7,64}", commit) else None


def assemble(kind: str, scope: str, evaluator: str | None, rows: list[Observation]) -> Report:
    rows = sorted(rows, key=lambda row: (row.task, row.sample))
    entries = sorted({(row.task, row.task_fingerprint or "") for row in rows})
    corpus = digest(entries) if entries and all(sha for _, sha in entries) else None
    measured = sum(any(m.value is not None for m in row.metrics.values()) for row in rows)
    subjects = sorted({row.subject for row in rows if row.subject})
    counts = {}
    if kind == "real":
        checks = [row.metrics["checks"] for row in rows]
        solved = [row.metrics["solved"].value for row in rows]
        counts = {
            "passed_tests": sum(metric.passed or 0 for metric in checks),
            "measured_tests": sum(
                metric.total or 0 for metric in checks if metric.value is not None
            ),
            "known_planned_tests": sum(metric.total or 0 for metric in checks),
            "fully_solved": sum(value == 1 for value in solved),
            "measured_tasks": sum(value is not None for value in solved),
        }
    return Report(
        counts=counts,
        kind=kind,
        scope=scope,
        evaluator=evaluator,
        corpus=corpus,
        fingerprint=digest(subjects) if subjects and all(row.subject for row in rows) else None,
        observations=rows,
        status="OK" if measured else "SKIP",
        reason=None if measured else "unmeasured",
        coverage={"planned": len(rows), "measured": measured, "skipped": len(rows) - measured},
    )


def _runs(groups: list[dict]) -> dict:
    rows = {}
    for group in groups:
        for run in group["runs"]:
            key = (group["task_id"], group["model_id"], run["run_index"])
            if key in rows:
                raise ValueError("повторяющаяся запись задачи, модели и номера прогона")
            rows[key] = (group, run)
    return rows


def l1_evaluator(category: str, generation: dict, score: dict) -> str | None:
    scoring = score.get("stand", {}).get("scoring", {})
    setup = {
        key: score.get(key)
        for key in (
            "edition",
            "evaluator_id",
            "runner",
            "syntax_analyzer",
            "protocol_version",
            "constitution_version",
        )
    }
    setup["platform"] = scoring.get("onec_platform") if category != "A" else None
    setup["generation"] = stand_commit(generation)
    setup["scoring"] = stand_commit(scoring)
    comparable = all(
        setup[key]
        for key in (
            "edition",
            "evaluator_id",
            "runner",
            "protocol_version",
            "constitution_version",
            "generation",
            "scoring",
        )
    )
    return digest(setup) if comparable and (category == "A" or setup["platform"]) else None


def l1_report(experiment: dict, score: dict, model: str | None) -> Report:
    if not experiment.get("experiment_name") or experiment["experiment_name"] != score.get(
        "experiment_id"
    ):
        raise ValueError("генерация и оценка относятся к разным экспериментам")
    all_runs = _runs(experiment["task_results"])
    scored = _runs(score["tasks"])
    subjects = experiment.get("subjects", {})
    failures = {(f["task_id"], f["model"]) for f in experiment.get("stand_failures", [])}

    def model_key(key: tuple, group: dict) -> str:
        if group.get("model_key"):
            return group["model_key"]
        matches = [
            name
            for name, subject in subjects.items()
            if (subject.get("identity", {}).get("model") or {}).get("id") == key[1]
        ]
        return matches[0] if len(matches) == 1 else key[1]

    by_model = {key: model_key(key, group) for key, (group, _) in all_runs.items()}
    models = set(by_model.values()) | {key[1] for key in failures} | set(subjects)
    if model is None and len(models) == 1:
        model = next(iter(models))
    if model not in models:
        raise ValueError("укажите --model с точным ключом одной модели из эксперимента")
    if scored.keys() - all_runs.keys():
        raise ValueError("в оценке есть записи без исходного прогона")

    category = experiment["category"]
    evaluators = {
        group.get("measurement_evaluator")
        for key, (group, _) in scored.items()
        if by_model[key] == model
    }
    evaluator = next(iter(evaluators)) if len(evaluators) == 1 else None
    axes = sorted(
        {
            axis
            for _, run in scored.values()
            for axis in run["scores"]
            if axis in {"S", "M", "O", "P", "Q"}
        }
    ) or ["Q"]
    identity = subjects.get(model, {})
    source = identity.get("identity", {})
    rows = []
    present = set()
    for key, (group, run) in all_runs.items():
        task, model_id, index = key
        if by_model[key] != model:
            continue
        present.add(task)
        evaluation = scored.get(key)
        outcome = evaluation[1] if evaluation else {}
        if evaluation and (run.get("response_hash") or None) != (
            outcome.get("response_hash") or None
        ):
            raise ValueError("контрольная сумма ответа в генерации и оценке расходится")
        if evaluation and (evaluation[0].get("subject_fingerprint") or None) != (
            group.get("subject_fingerprint") or None
        ):
            raise ValueError("отпечаток испытуемого в генерации и оценке расходится")
        reason = (
            "stand_failure"
            if run.get("invalid") or run.get("success") is False
            else "missing_score"
            if not evaluation
            else "unmeasured"
        )
        metrics = {}
        for axis in axes:
            value = outcome.get("scores", {}).get(axis)
            metrics[axis] = (
                Measurement(
                    value=value / 10,
                    basis=sorted(
                        a
                        for a, v in outcome["scores"].items()
                        if a in {"S", "M", "O", "P"} and v is not None
                    )
                    if axis == "Q"
                    else [],
                )
                if value is not None and reason != "stand_failure"
                else Measurement(reason=reason)
            )
        limits = {name: run.get(name) for name in ("temperature", "max_tokens", "reasoning_effort")}
        provenance = evaluation[0].get("measurement_task", {}) if evaluation else {}
        generated_prompt = group.get("task_prompt_sha256")
        task_fp = (
            provenance.get("bundle")
            if generated_prompt and provenance.get("prompt") == generated_prompt
            else None
        )
        agent = source.get("agent") or {}
        rows.append(
            Observation(
                task=task,
                sample=digest([experiment["experiment_name"], key]),
                task_fingerprint=task_fp,
                subject=group.get("subject_fingerprint") or None,
                controls=digest(limits)
                if limits["max_tokens"] and limits["temperature"] is not None
                else None,
                model_requested=safe_id((source.get("model") or {}).get("api_model"))
                or safe_id(model),
                model_observed=safe_id(run.get("answered_by")),
                agent=safe_id(agent.get("name")),
                metrics=metrics,
                cached=bool(run.get("tokens_cached")),
                telemetry={
                    name: run[field]
                    for name, field in (
                        ("seconds", "elapsed_time"),
                        ("tokens", "tokens_total"),
                        ("reported_cost", "cost_reported"),
                    )
                    if run.get(field) is not None
                },
            )
        )
    absent = (
        set(experiment.get("planned_tasks", []))
        - present
        - {task for task, model_id in failures if model_id == model}
    )
    for task in sorted(absent):
        rows.append(
            Observation(
                task=task,
                sample=digest([experiment["experiment_name"], task, model, "missing"]),
                subject=identity.get("fingerprint") or None,
                metrics={axis: Measurement(reason="missing_score") for axis in axes},
            )
        )
    for task, model_id in sorted(failures):
        if model_id == model and task not in present:
            rows.append(
                Observation(
                    task=task,
                    sample=digest([experiment["experiment_name"], task, model, "failure"]),
                    subject=identity.get("fingerprint") or None,
                    metrics={axis: Measurement(reason="stand_failure") for axis in axes},
                )
            )
    expected = experiment.get("tasks_count", 0)
    if expected > len(present | absent | {task for task, key in failures if key == model}):
        # У старого эксперимента могут отсутствовать даже ID потерянных задач.
        evaluator = None
    if category == "T":
        selected_scores = {key: item for key, item in scored.items() if by_model[key] == model}
        rows = _truth_pairs(experiment["experiment_name"], model, rows, selected_scores)
    return assemble("l1", category, evaluator, rows)


def _execution_metrics(raw: dict) -> dict[str, Measurement]:
    status = raw.get("status")
    passed, total = raw.get("passed"), raw.get("total")
    if (
        status == "ok"
        and type(passed) is int
        and type(total) is int
        and 0 <= passed <= total
        and total
    ):
        return {
            "checks": Measurement(value=passed / total, passed=passed, total=total),
            "solved": Measurement(value=float(passed == total), passed=passed, total=total),
        }
    if status in {"candidate_error", "no_entry"}:
        count = total if type(total) is int and total > 0 else None
        return {
            name: Measurement(value=0, reason=status, passed=0 if count else None, total=count)
            for name in ("checks", "solved")
        }
    reason = "infra_error" if status == "infra_error" else "no_result"
    count = total if type(total) is int and total > 0 else None
    return {name: Measurement(reason=reason, total=count) for name in ("checks", "solved")}


def _telemetry(source: dict, elapsed_field: str, tokens_field: str | None = None) -> dict:
    telemetry = {}
    if source.get(elapsed_field) is not None:
        telemetry["seconds"] = source[elapsed_field]
    if tokens_field and source.get(tokens_field) is not None:
        telemetry["tokens"] = source[tokens_field]
    elif source.get("tokens_input") is not None and source.get("tokens_output") is not None:
        telemetry["tokens"] = source["tokens_input"] + source["tokens_output"]
    if source.get("cost_reported") is not None:
        telemetry["reported_cost"] = source["cost_reported"]
    return telemetry


def real_report(raw: dict) -> Report:
    if "cases" in raw:  # Архивный пакет реалистичных задач с одним замером на задачу.
        artifact = digest(raw)
        rows = [
            Observation(
                task=task,
                sample=digest(["real-archive", artifact, task]),
                task_fingerprint=digest([case["task_sha256"], case["checks_sha256"]])
                if case.get("task_sha256") and case.get("checks_sha256")
                else None,
                model_requested=safe_id(raw.get("model_key")),
                model_observed=safe_id(case.get("model_returned")),
                telemetry=_telemetry(case, "elapsed_sec"),
                metrics=_execution_metrics(case),
            )
            for task, case in raw["cases"].items()
        ]
        return assemble("real", "execution", None, rows)

    if raw.get("schema_version") != 1 or raw.get("artifact") != "real_run":
        raise ValueError("ожидается артефакт real-run --out или архивный пакет с cases")
    provenance = raw["provenance"]
    commit = stand_commit(provenance.get("stand", {}))
    platform = provenance.get("platform")
    mode = provenance.get("mode")
    task_hash = provenance.get("task_sha256")
    checks_hash = provenance.get("checks_sha256")
    evaluator = (
        digest([commit, platform, provenance["dt_sha256"]])
        if commit and platform and provenance.get("dt_sha256")
        else None
    )
    task_fp = (
        digest(
            [
                task_hash,
                checks_hash,
                mode,
                provenance.get("etalon_sha256"),
                provenance.get("ibcmd_sha256"),
            ]
        )
        if task_hash and checks_hash and mode
        else None
    )
    generation = raw.get("generation") or {}
    outcome = generation.get("outcome") or {}
    controls = [generation.get("budget"), generation.get("reasoning_effort")]
    row = Observation(
        task=raw["task_id"],
        sample=raw["sample"],
        task_fingerprint=task_fp,
        subject=provenance.get("subject"),
        controls=digest(controls) if controls[0] else provenance.get("controls"),
        model_requested=safe_id(generation.get("requested_model")),
        model_observed=safe_id(outcome.get("answered_by")),
        agent=safe_id(generation.get("agent")),
        telemetry=_telemetry(outcome, "elapsed"),
        metrics=_execution_metrics(raw["result"]),
        cached=bool(outcome.get("tokens_cached")),
    )
    return assemble("real", "execution", evaluator, [row])


def spec_report(raw: dict, task: str | None) -> Report:
    task = task or raw.get("task_id")
    if not task:
        raise ValueError("для оценки постановки укажите --task-id")
    provenance = raw.get("provenance") or {}
    if raw.get("task_id") and raw["task_id"] != task:
        raise ValueError("идентификатор задачи расходится с оценкой постановки")
    commit = stand_commit(provenance.get("stand", {}))
    index = raw.get("index_sha256")
    evaluator = digest([commit, index]) if commit and index else None
    task_fp = (
        digest([provenance["task_sha256"], provenance["reference_sha256"]])
        if (provenance.get("task_sha256") and provenance.get("reference_sha256"))
        else None
    )
    reason = "format_error" if raw.get("status") == "format_error" else "unmeasured"
    utility = raw.get("utility") or {}
    data = {
        "name_accuracy": raw.get("name_accuracy", {}).get("accuracy"),
        "coverage_precision": raw.get("coverage", {}).get("precision"),
        "coverage_recall": raw.get("coverage", {}).get("recall"),
    }
    # Эффект постановки имеет другую шкалу (разность двух долей), оставляем оба плеча.
    if utility.get("status") == "ok":
        data.update(
            development_baseline=utility.get("baseline_score"),
            development_with_spec=utility.get("with_spec_score"),
        )
        bench = utility.get("provenance") or {}
        binding = {
            key: bench.get(key)
            for key in (
                "dt_sha256",
                "platform",
                "mode",
                "checks_sha256",
                "etalon_sha256",
                "developer_fingerprint",
            )
        }
        if (
            task_fp
            and evaluator
            and all(
                binding[key]
                for key in (
                    "dt_sha256",
                    "platform",
                    "mode",
                    "checks_sha256",
                    "developer_fingerprint",
                )
            )
        ):
            task_fp = digest([task_fp, binding])
        else:
            task_fp = None
    row = Observation(
        task=task,
        sample=raw.get("sample") or digest(raw),
        task_fingerprint=task_fp,
        subject=provenance.get("subject"),
        controls=provenance.get("controls"),
        metrics={
            key: Measurement(value=value) if value is not None else Measurement(reason=reason)
            for key, value in data.items()
        },
    )
    return assemble("spec", "specification", evaluator, [row])


def task_prompt_sha256(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _truth_pairs(
    experiment: str, model: str, rows: list[Observation], scored: dict
) -> list[Observation]:
    by_sample = {row.sample: row for row in rows}
    from_scores = defaultdict(dict)
    consumed = set()
    for key, (_, run) in scored.items():
        _, _, index = key
        truth = run.get("truth")
        if not truth:
            continue
        row = by_sample[digest([experiment, key])]
        group = from_scores[(truth["pair_id"], index)]
        half = truth["half"]
        if half in group:
            raise ValueError("половина пары T указана дважды")
        group[half] = (row, truth)
        consumed.add(row.sample)
    pairs = []
    for (task, index), halves in from_scores.items():
        ordered = [halves[half] for half in ("minus", "plus") if half in halves]
        left = ordered[0][0]
        pair_rows = [row for row, _ in ordered]
        both = len(pair_rows) == 2
        valid = both and not any(
            any(metric.reason == "stand_failure" for metric in row.metrics.values())
            for row in pair_rows
        )
        complete = valid and (
            halves["plus"][1].get("measured", True) or halves["plus"][1].get("refused")
        )
        result = (
            Measurement(value=float(all(truth["ok"] for _, truth in ordered)))
            if complete
            else Measurement(reason="unmeasured")
        )
        pairs.append(
            Observation(
                task=task,
                sample=digest([experiment, task, model, index]),
                task_fingerprint=digest([row.task_fingerprint for row in pair_rows])
                if both and all(row.task_fingerprint for row in pair_rows)
                else None,
                controls=left.controls if both and left.controls == pair_rows[1].controls else None,
                subject=left.subject if both and left.subject == pair_rows[1].subject else None,
                model_requested=left.model_requested,
                model_observed=left.model_observed
                if both and left.model_observed == pair_rows[1].model_observed
                else None,
                agent=left.agent,
                cached=any(row.cached for row in pair_rows),
                telemetry={
                    field: sum(row.telemetry[field] for row in pair_rows)
                    for field in left.telemetry
                    if both and field in pair_rows[1].telemetry
                },
                metrics={"truth_pair": result},
            )
        )
    for row in rows:
        if row.sample not in consumed:
            pairs.append(
                row.model_copy(
                    update={
                        "metrics": {
                            "truth_pair": Measurement(
                                reason="stand_failure"
                                if any(m.reason == "stand_failure" for m in row.metrics.values())
                                else "unmeasured"
                            )
                        }
                    }
                )
            )
    return pairs
