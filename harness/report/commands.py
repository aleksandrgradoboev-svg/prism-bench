"""Команды экспорта и сравнения офлайн."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from harness.report.portable import Report, l1_report, read_json, real_report, spec_report
from harness.report.run_compare import compare


def write_json(payload: dict, output: Path | None, *, protected=()) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if output is None:
        print(text, end="")
        return
    if output.resolve() in {path.resolve() for path in protected if path}:
        raise ValueError("файл отчёта совпадает с входным файлом")
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=output.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(text)
        temporary.replace(output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def cmd_report(args) -> int:
    try:
        if bool(args.experiment) != bool(args.score):
            raise ValueError("--experiment и --score указываются вместе")
        if args.model and not args.experiment:
            raise ValueError("--model используется только с --experiment")
        if args.task_id and not args.spec:
            raise ValueError("--task-id используется только с --spec")
        if args.experiment:
            report = l1_report(read_json(args.experiment), read_json(args.score), args.model)
        elif args.real_run:
            report = real_report(read_json(args.real_run))
        else:
            report = spec_report(read_json(args.spec), args.task_id)
        write_json(
            report.model_dump(),
            args.out,
            protected=(
                args.experiment,
                args.score,
                args.real_run,
                args.spec,
            ),
        )
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"отчёт: {error}", file=sys.stderr)
        return 2
    return 0


def cmd_compare(args) -> int:
    inputs = [args.baseline, *args.baseline_run], [args.variant, *args.variant_run]
    try:
        data = [[read_json(path) for path in arm] for arm in inputs]
        if any(
            type(item.get("schema_version")) is not int or item["schema_version"] != 1
            for arm in data
            for item in arm
        ):
            raise ValueError("несовместимая версия формата отчёта")
        reports = [[Report.model_validate(item) for item in arm] for arm in data]
        if args.tolerance_pp is not None and not 0 <= args.tolerance_pp <= 100:
            raise ValueError("допуск должен быть от 0 до 100 процентных пунктов")
        result = compare(*reports, args.tolerance_pp, independent=args.independent)
        write_json(result, args.out, protected=inputs[0] + inputs[1])
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"сравнение: {error}", file=sys.stderr)
        return 2

    if args.summary:
        labels = {
            "improved": "выросло",
            "regressed": "упало",
            "within_noise": "в пределах шума",
        }
        if not result["metrics"]:
            print(f"SKIP: {result['reason']}", file=sys.stderr)
        for name, item in result["metrics"].items():
            delta = item["delta_pp"]
            change = f" {delta:+g} п. п." if delta is not None else ""
            state = (
                labels[item["verdict"]] if item["status"] == "OK" else f"SKIP ({item['reason']})"
            )
            coverage = item["coverage"]
            print(
                f"{name}:{change} · {state} · {coverage['paired']}/{coverage['planned']} задач",
                file=sys.stderr,
            )
    return 0


def add_report_commands(sub) -> None:
    export = sub.add_parser("report", help="собрать переносимый JSON-отчёт из артефактов прогона")
    source = export.add_mutually_exclusive_group(required=True)
    source.add_argument("--experiment", type=Path, help="JSON генерации")
    source.add_argument("--real-run", type=Path, help="JSON прогона 1С или архивный пакет")
    source.add_argument("--spec", type=Path, help="JSON оценки постановки")
    export.add_argument("--score", type=Path, help="JSON оценки L1 для --experiment")
    export.add_argument("--model", help="точный ключ модели, если в эксперименте их несколько")
    export.add_argument("--task-id", help="идентификатор задачи для старой оценки постановки")
    export.add_argument("--out", type=Path, help="записать JSON в файл вместо stdout")
    export.set_defaults(func=cmd_report)

    diff = sub.add_parser("compare", help="сравнить сопоставимые задачи в переносимых отчётах")
    diff.add_argument("baseline", type=Path, help="отчёт базового плеча")
    diff.add_argument("variant", type=Path, help="отчёт сравниваемого плеча")
    diff.add_argument(
        "--baseline-run", type=Path, action="append", default=[], help="дополнительный отчёт базы"
    )
    diff.add_argument(
        "--variant-run",
        type=Path,
        action="append",
        default=[],
        help="дополнительный отчёт варианта",
    )
    diff.add_argument("--tolerance-pp", type=float, help="допуск в процентных пунктах")
    diff.add_argument(
        "--independent", action="store_true", help="подтвердить независимость повторов без кеша"
    )
    diff.add_argument("--summary", action="store_true", help="показать читаемую сводку в stderr")
    diff.add_argument("--out", type=Path, help="записать JSON в файл вместо stdout")
    diff.set_defaults(func=cmd_compare)
