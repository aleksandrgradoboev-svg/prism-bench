"""Проверка полного пути от mock-генерации до оценки внутри образа."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.generate.mock import MOCK_ID, build_mock_runner
from harness.orchestrate import score_report

TASKS = {"A": "A1", "B": "B12"}


def smoke(category: str) -> None:
    task_id = TASKS[category]
    with TemporaryDirectory(prefix="prism-smoke-") as temporary:
        root = Path(temporary)
        runner = build_mock_runner(verbose=False)
        runner.results_dir = root
        experiment = runner.run_experiment(category, task_ids=[task_id])
        if experiment.stand_failures or len(experiment.task_results) != 1:
            raise SystemExit(f"{task_id}: mock-генерация не дала одного результата")
        pair = experiment.task_results[0]
        if (
            pair.task_id != task_id
            or pair.model_id != MOCK_ID
            or len(pair.runs) != 1
            or not pair.runs[0].success
        ):
            raise SystemExit(f"{task_id}: некорректный результат mock-генерации")
        report = score_report(
            root / f"{experiment.experiment_name}.json", out_path=root / "score.json"
        )
        groups = json.loads(report.read_text(encoding="utf-8"))["tasks"]
        if len(groups) != 1 or groups[0]["task_id"] != task_id or len(groups[0]["runs"]) != 1:
            raise SystemExit(f"{task_id}: оценщик вернул неожиданный набор результатов")
        meaning = groups[0]["runs"][0]["scores"].get("M")
        if meaning != 10:
            raise SystemExit(f"{task_id}: ожидалось M=10, получено {meaning!r}")
        print(f"{task_id}: mock-генерация и оценка пройдены, M={meaning}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--category", choices=TASKS, default="A")
    smoke(parser.parse_args().category)
