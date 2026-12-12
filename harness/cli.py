"""Точка входа пользователя: `prism <команда>`.

Тонкий диспетчер — бизнес-логики тут нет, только разбор аргументов и вызов:
  prism doctor   — готовность окружения: инструменты осей, ключи моделей (без сети)
  prism ping     — живой минимальный запрос к моделям (проверка ключа/связи)
  prism generate — сгенерировать код кандидатов моделями по изданию → results/
                   (--mock — сухой прогон конвейера без сети)
  prism score    — авто-оценка L1 готовых генераций по изданию → results/auto/
  prism check    — целостность: контракты метрики, задания, эталоны, инструменты
  prism submit   — упаковать прогон для шеринга (хеш совместимости) / принять чужой
  prism tasks    — пересобрать видимый банк задач (tasks/README.md) из task.yaml

Зарегистрирован как консольный скрипт в pyproject ([project.scripts] prism).
Запуск без установки:  python3 -m harness.cli <команда>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from harness import check, orchestrate
from harness.report.commands import add_report_commands
from harness.ui import ACCENT, brand_title, console, print_logo, print_status_sections

try:  # версия из метаданных установленного пакета (pyproject [project].version)
    from importlib.metadata import version as _pkg_version

    VERSION = _pkg_version("prism-bench")
except Exception:  # не установлен как пакет (запуск из исходников) — не падаем
    VERSION = "dev"

# Русификация стандартных строк argparse (заголовки справки и тексты ошибок). argparse
# берёт их через модульный gettext-хелпер `_`; подменяем его словарём-переводчиком. Важно
# сделать это ДО создания парсеров — дефолтные группы («команды»/«параметры») и текст -h
# вычисляются в момент конструирования ArgumentParser.
_HELP_RU: dict[str, str] = {
    "usage: ": "использование: ",
    "positional arguments": "команды",
    "options": "параметры",
    "optional arguments": "параметры",
    "show this help message and exit": "показать эту справку и выйти",
    "show program's version number and exit": "показать версию и выйти",
    "the following arguments are required: %s": "не хватает обязательных аргументов: %s",
    "unrecognized arguments: %s": "неизвестные аргументы: %s",
    "argument %s: %s": "аргумент %s: %s",
    "argument %(argument_name)s: %(message)s": "аргумент %(argument_name)s: %(message)s",
    "invalid choice: %(value)r (choose from %(choices)s)": (
        "недопустимое значение %(value)r (допустимо: %(choices)s)"
    ),
    "invalid %(type)s value: %(value)r": "недопустимое значение %(type)s: %(value)r",
    "expected one argument": "ожидался один аргумент",
    "expected at least one argument": "ожидался хотя бы один аргумент",
    "ambiguous option: %(option)s could match %(matches)s": (
        "неоднозначная опция: %(option)s подходит под %(matches)s"
    ),
    "%(prog)s: error: %(message)s\n": "%(prog)s: ошибка: %(message)s\n",
    "unknown parser %(parser_name)r (choices: %(choices)s)": (
        "неизвестная команда %(parser_name)r (доступно: %(choices)s)"
    ),
}
argparse._ = lambda message: _HELP_RU.get(message, message)  # type: ignore[attr-defined]


def _argument_error_ru(self: argparse.ArgumentError) -> str:
    """Русский текст ошибки аргумента: префикс «argument» в ArgumentError.__str__ зашит
    без gettext (Python 3.10), поэтому словарём не ловится — локализуем сам __str__."""
    if self.argument_name is None:
        return str(self.message)
    return f"аргумент {self.argument_name}: {self.message}"


argparse.ArgumentError.__str__ = _argument_error_ru  # type: ignore[method-assign]


def _add_runtime_flags(parser: argparse.ArgumentParser) -> None:
    """Флаги исполнения (дублируют env PRISM_CONCURRENCY/RUNNER/BSL) — общие для score/check."""
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        metavar="N",
        help="параллельных прогонов (поверх env PRISM_CONCURRENCY; по умолчанию ≤4)",
    )
    parser.add_argument(
        "--runner",
        choices=["local", "docker"],
        default=None,
        help="песочница оси M (поверх env PRISM_RUNNER)",
    )
    parser.add_argument(
        "--bsl",
        choices=["local", "docker"],
        default=None,
        help="инструмент осей S/O — BSL LS (поверх env PRISM_BSL)",
    )


def _apply_runtime_flags(args: argparse.Namespace) -> None:
    """CLI-флаги исполнения → переменные окружения (флаг приоритетнее env).

    Параллелизм и выбор песочниц управляются через env (PRISM_CONCURRENCY/RUNNER/BSL);
    флаг просто выставляет соответствующий env, поэтому механизм исполнения остаётся один.
    """
    if getattr(args, "concurrency", None):
        os.environ["PRISM_CONCURRENCY"] = str(args.concurrency)
    if getattr(args, "runner", None):
        os.environ["PRISM_RUNNER"] = args.runner
    if getattr(args, "bsl", None):
        os.environ["PRISM_BSL"] = args.bsl


def cmd_generate(args: argparse.Namespace) -> int:
    if args.mock:  # сухой прогон конвейера: без сети и ключей (имитация модели mock/echo)
        from harness.generate.mock import build_mock_runner

        brand_title(f"генерация · имитация ({args.mock})")
        console.print("  [dim]без сети и ключей · модель mock/echo[/dim]\n", highlight=False)
        exp = build_mock_runner(args.mock, verbose=True).run_experiment(
            args.category, task_ids=args.tasks, edition_name=args.edition
        )
        console.print(
            f"\n  [green]→ results/{exp.experiment_name}.json[/green]  "
            f"[dim]({exp.tasks_count} задач × 1 модель · имитация)[/dim]",
            highlight=False,
        )
        console.print(
            f"  [dim]дальше:[/dim] prism score --experiment results/{exp.experiment_name}.json",
            highlight=False,
        )
        return 0

    from harness.generate.run import GenerationRunner

    manifest = None
    if args.subject:  # НАША правка (этап 5): испытуемый из манифеста subjects/<имя>.yaml
        from harness.subject import load_manifest

        manifest = load_manifest(args.subject)
        clash = [
            flag
            for flag, given, want in (
                ("--models", args.models, [manifest.model]),
                ("--navigator", args.navigator, manifest.navigator),
                ("--edition", args.edition if args.edition != "core" else None, manifest.edition),
                ("--agent", args.agent, manifest.agent),
                ("--tools", args.tools, manifest.tools),
            )
            if given and given != want
        ]
        if clash:
            raise SystemExit(
                f"--subject {args.subject}: слои задаёт манифест, флаги {', '.join(clash)} "
                f"с ним расходятся — уберите их"
            )
        args.models, args.navigator, args.edition, args.agent, args.tools = (
            [manifest.model],
            manifest.navigator,
            manifest.edition,
            manifest.agent,
            manifest.tools,
        )

    runner = GenerationRunner(
        concurrency=args.concurrency,
        max_cost=args.max_cost,
        retries=args.retries,
        verbose=True,
        navigator=args.navigator,  # НАША правка (этап 3)
        agent=args.agent,  # НАША правка (этап 6): только с изданием mode: agent
        tools=args.tools,  # НАША правка (этап 6б): доп. MCP-сервисы агента
    )

    if args.dry_run:  # предполётная оценка стоимости, без сети
        est = runner.estimate(args.category, model_keys=args.models, task_ids=args.tasks)
        brand_title("генерация · смета стоимости")
        console.print(
            f"  ≈ {est['pairs']} пар · [bold]${est['total']:.4f}[/bold]  "
            f"[dim](грубая верхняя оценка, цены на {est['as_of'] or '—'})[/dim]",
            highlight=False,
        )
        for mid, cost in est["by_model"].items():
            console.print(f"    [dim]{mid}[/dim]  ${cost:.4f}", highlight=False)
        if est["unknown_price"]:
            console.print(
                f"  [yellow]● нет цены (бюджет недосчитан): "
                f"{', '.join(est['unknown_price'])}[/yellow]",
                highlight=False,
            )
        return 0

    brand_title("генерация")
    exp = runner.run_experiment(
        args.category,
        model_keys=args.models,
        task_ids=args.tasks,
        edition_name=args.edition,
        resume=args.resume,
        manifest=manifest,
    )
    for key, s in exp.subjects.items():  # НАШЕ (этап 5)
        console.print(
            f"  [dim]испытуемый[/dim] {s['manifest'] or key} [dim]· отпечаток[/dim] {s['fingerprint']}",
            highlight=False,
        )
    console.print(
        f"\n  [green]→ results/{exp.experiment_name}.json[/green]  "
        f"[dim]({exp.tasks_count} задач × {len(exp.models_used)} моделей · "
        f"токенов {exp.total_tokens} · ${exp.total_cost:.4f})[/dim]",
        highlight=False,
    )
    return 0


def cmd_rebuild(args: argparse.Namespace) -> int:
    from harness.generate.run import GenerationRunner

    name = args.experiment  # принимаем имя, путь к json или к .parts
    if name.endswith(".parts"):
        name = name[: -len(".parts")]
    elif name.endswith(".json"):
        name = name[: -len(".json")]
    name = Path(name).name  # отрезаем results/ при пути

    exp = GenerationRunner().rebuild_from_parts(name)
    brand_title("пересборка рулона из чекпойнтов")
    console.print(
        f"  [green]→ results/{exp.experiment_name}.json[/green]  "
        f"[dim]({exp.tasks_count} задач × {len(exp.models_used)} моделей · "
        f"пар {len(exp.task_results)} · токенов {exp.total_tokens})[/dim]",
        highlight=False,
    )
    console.print(f"  [dim]модели:[/dim] {', '.join(exp.models_used)}", highlight=False)
    return 0


def _edition_of(path, given: str | None) -> str:
    """НАШЕ (этап 6б): издание оценки — явное --edition, иначе из испытуемых эксперимента, иначе core.

    Раньше умолчание флага писало edition=core в оценку эксперимента издания agent: баллы те же
    (оси одни), но провенанс врал, какое издание мерили.
    """
    if given:
        return given
    try:
        exp = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "core"
    names = {
        ((s.get("identity") or {}).get("edition") or {}).get("name")
        for s in (exp.get("subjects") or {}).values()
    } - {None}
    return names.pop() if len(names) == 1 else "core"


def cmd_score(args: argparse.Namespace) -> int:
    _apply_runtime_flags(args)
    if args.experiment:  # явный набор генераций — считаем именно его
        orchestrate.score_report(
            args.experiment,
            _edition_of(args.experiment, args.edition),
            args.out,
            full=args.full,
            model_keys=args.models,
            task_ids=args.task,
        )
        return 0
    if args.out:  # без --experiment пишем в свой auto_l1 на категорию → один --out неоднозначен
        raise SystemExit("--out требует явного --experiment")
    experiments = orchestrate.newest_experiments()  # свежий прогон КАЖДОЙ категории (A и B)
    if not experiments:
        raise SystemExit("в results/ нет experiment_*.json — сначала `prism generate`")
    for i, (_cat, path) in enumerate(experiments.items()):
        if i:
            console.print()
        orchestrate.score_report(
            path,
            _edition_of(path, args.edition),
            None,
            full=args.full,
            model_keys=args.models,
            task_ids=args.task,
        )
    return 0


def cmd_score_spec(args: argparse.Namespace) -> int:
    """Этап 9б-3: механическая оценка техпостановки."""
    import hashlib
    import sqlite3
    from uuid import uuid4

    from harness.loaders import PRISM
    from harness.score.spec_development import compare_development
    from harness.score.spec_inventory import load_index
    from harness.score.specification import SpecReference, parse_answer, score_spec
    from harness.subject import stand_info

    task = getattr(args, "task", None)
    try:
        provenance = (
            {
                "task_sha256": hashlib.sha256(task.read_bytes()).hexdigest() if task else None,
                "reference_sha256": hashlib.sha256(Path(args.reference).read_bytes()).hexdigest(),
                "stand": stand_info(),
                "subject": getattr(args, "subject_fingerprint", None),
                "controls": getattr(args, "controls_fingerprint", None),
            }
            if task
            else None
        )
    except OSError as error:
        print(f"данные для отчёта постановки: {error}", file=sys.stderr)
        return 2

    def write_report(report: dict, code: int) -> int:
        if provenance is not None:
            report.update(
                sample=uuid4().hex, task_id=getattr(args, "task_id", None), provenance=provenance
            )
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return code

    try:
        raw = Path(args.answer).read_bytes()
    except OSError as error:
        return write_report({"status": "no_result", "reason": str(error)}, 2)
    try:
        answer, prose = parse_answer(raw.decode("utf-8-sig"))
    except ValueError as error:
        return write_report({"status": "format_error", "reason": str(error)}, 1)
    try:
        inventory = load_index(Path(args.index))
        etalon = SpecReference.model_validate_json(
            Path(args.reference).read_text(encoding="utf-8-sig")
        )
        report = score_spec(answer, prose, etalon, inventory)
    except (OSError, ValueError, sqlite3.Error) as error:
        return write_report({"status": "no_result", "reason": str(error)}, 2)

    answer_sha256 = hashlib.sha256(raw).hexdigest()
    report["answer_sha256"] = answer_sha256
    if args.comparison:
        try:
            report["utility"] = compare_development(
                Path(args.comparison), answer_sha256, PRISM / "work" / "_onec" / "real"
            )
        except (OSError, ValueError, RuntimeError) as error:
            report["utility"] = {"status": "no_result", "reason": str(error)}
    else:
        report["utility"] = {"status": "not_run"}
    return write_report(report, 0)


def cmd_leaderboard(args: argparse.Namespace) -> int:
    orchestrate.leaderboard_report(args.experiment, full=args.full)
    return 0


def cmd_tasks(args: argparse.Namespace) -> int:
    from rich.table import Table

    from harness.loaders import load_tasks
    from harness.report import catalog

    path = catalog.write()
    tasks = load_tasks()
    brand_title("банк задач")

    # НАША правка: категория T в списке; сортировка по числу в id (T-половины «T01.minus»)
    def _order(t):
        m = re.match(r"[A-Z]+(\d+)(.*)", t.id)
        return (int(m.group(1)), m.group(2)) if m else (0, t.id)

    for cat, title in (("A", "алгоритмика"), ("B", "платформа"), ("T", "правдивость (НАША)")):
        rows = sorted((t for t in tasks if t.category == cat), key=_order)
        if not rows:
            continue
        console.print(f"  [dim]категория {cat} · {title} · {len(rows)}[/dim]", highlight=False)
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="bold", width=4)  # id (для --task / --tasks)
        grid.add_column()  # имя
        grid.add_column(style="dim")  # сложность
        for t in rows:
            grid.add_row(t.id, t.name, t.difficulty or "")
        console.print(grid)
        console.print()
    a = sum(t.category == "A" for t in tasks)
    b = sum(t.category == "B" for t in tasks)
    console.print(
        f"  [dim]→ {path.relative_to(path.parents[1])} пересобран · "
        f"всего {len(tasks)} (A: {a}, B: {b}, T: {len(tasks) - a - b})[/dim]\n",
        highlight=False,
    )
    return 0


def cmd_docs(args: argparse.Namespace) -> int:
    from harness.report import leaderboard_md

    changed = leaderboard_md.write()
    for p in changed:
        console.print(f"→ {p.name} обновлён", style="green", highlight=False)
    console.print("  таблицы лидерборда и счётные бейджи пересобраны из results/auto/", style="dim")
    return 0


def cmd_charts(args: argparse.Namespace) -> int:
    from harness.report import charts

    if not charts.check_matplotlib_available():
        console.print(
            "matplotlib не установлен. Поставьте группу графиков: uv sync --group charts",
            style="red",
        )
        return 1
    made = charts.generate(args.out, top=args.top)
    if not made:
        console.print("нет оценок в results/auto/ — сначала прогоните prism score", style="red")
        return 1
    for p in made:
        console.print(f"→ {p}", style="green", highlight=False)
    console.print(
        f"  {len(made)} файлов (SVG + PNG) — publication-quality графики SMOP", style="dim"
    )
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    _apply_runtime_flags(args)
    only = set(args.task) if args.task else None
    sections, ok = check.run_checks(only=only, category=args.category)
    brand_title("проверка целостности")
    print_status_sections(sections)
    fails = sum(st == "fail" for s in sections for st, _ in s["items"])
    warns = sum(st == "warn" for s in sections for st, _ in s["items"])
    warn_tail = f"   [yellow]предупреждений: {warns}[/yellow]" if warns else ""
    if ok:
        console.print(f"  [dim]итог[/dim]   [green]● целостность в порядке[/green]{warn_tail}\n")
    else:
        console.print(f"  [dim]итог[/dim]   [red]● нарушений: {fails}[/red]{warn_tail}\n")
    return 0 if ok else 1


def cmd_nav_src(args: argparse.Namespace) -> int:
    """НАША команда: выгрузки задач для индексатора навигатора (этап 3)."""
    from harness.navigators.sources import build_sources

    names = build_sources(only=set(args.task) if args.task else None)
    console.print(f"  → work/nav/src: выгрузок {len(names)} (задачи B и T, минус и плюс отдельно)")
    return 0


def cmd_run_code_serve(args: argparse.Namespace) -> int:
    """НАША команда (этап 6б): MCP-сервер run_code — сервис `run-code` в compose."""
    from harness.runcode.server import serve

    serve(args.bind, args.port)
    return 0


def cmd_real_generate(args: argparse.Namespace) -> int:
    from harness.agents.real_task import generate_candidate, generate_module

    full = args.subject is not None
    if full and (args.agent or args.model or args.template):
        console.print(
            "--subject задаёт испытуемого целиком: --agent, --model и --template не нужны "
            "(расширение в полной среде собирает агент)",
            markup=False,
        )
        return 2
    if full and not args.project:
        console.print("--subject требует --project: проект базы задачи в навигаторе", markup=False)
        return 2
    if args.wall_s is not None and (not full or args.wall_s <= 0):
        console.print(
            "--wall-s — предел времени хода полной среды (с --subject), секунд больше нуля",
            markup=False,
        )
        return 2
    if not full and not (args.agent and args.model and args.template):
        console.print(
            "нужен --subject (полная среда) или --agent, --model и --template", markup=False
        )
        return 2
    try:
        if full:
            ready = generate_candidate(
                args.task,
                args.out,
                subject=args.subject,
                project=args.project,
                wall_s=args.wall_s,
            )
        else:
            ready = generate_module(
                args.task, args.template, args.out, agent_name=args.agent, model_key=args.model
            )
    except (OSError, ValueError) as error:
        console.print(str(error), markup=False)
        return 1
    console.print(f"Результат: {args.out / 'generation.json'}", markup=False)
    return 0 if ready else 1


def cmd_real_nav_src(args: argparse.Namespace) -> int:
    """НАША команда (11.12.2026): выгрузка конфигурации базы реалистичного трека для навигатора.

    work/nav/real/<имя> — отдельно от выгрузок синтетических задач (nav-src их стирает); индекс
    собирает navigator-index, имя проекта навигатора = <имя> (real-generate --project)."""
    from harness.execute.onec import local_runner as lr
    from harness.execute.onec import realistic as rl
    from harness.loaders import PRISM

    if not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,63}", args.name):
        console.print("--name: латиница, цифры, точка, дефис, подчёркивание", markup=False)
        return 2
    if not args.dt:
        console.print("нужен --dt или переменная PRISM_REAL_DT", markup=False)
        return 2
    exe = lr.find_platform()
    if exe is None:
        console.print(lr.unavailable_reason(), markup=False)
        return 2
    root = PRISM / "work" / "_onec" / "real"
    try:
        template = rl.prepare_template(Path(args.dt), root / "templates", exe)
        mark = rl.dump_config_sources(template, PRISM / "work" / "nav" / "real" / args.name, exe)
    except (OSError, RuntimeError) as error:
        console.print(f"выгрузка: {error}", markup=False)
        return 1
    console.print(
        f"work/nav/real/{args.name}: модулей {mark['modules']}, DT {mark['dt_sha256'][:16]}, "
        f"платформа {mark['platform']}; дальше — docker compose run --rm navigator-index",
        markup=False,
    )
    return 0


def cmd_real_run(args: argparse.Namespace) -> int:
    """НАША команда (этап 9б-1): ход расширения кандидата на базе из DT (реалистичный трек)."""
    from uuid import uuid4

    from harness.execute.onec import local_runner as lr
    from harness.execute.onec import realistic as rl
    from harness.execute.onec.real_case import load_check, run_check
    from harness.execute.onec.runner import OneCRunResult
    from harness.loaders import PRISM
    from harness.report.commands import write_json
    from harness.report.portable import digest, read_json
    from harness.subject import stand_info

    output = getattr(args, "out", None)
    task = getattr(args, "task", None)
    task_id = getattr(args, "task_id", None)
    generation_path = getattr(args, "generation", None)
    if output and (not task_id or not re.fullmatch(r"[\w][\w.-]{0,159}", task_id)):
        print("--out требует допустимый --task-id", file=sys.stderr)
        return 2
    if any((task, task_id, generation_path)) and not output:
        print("--task, --task-id и --generation используются вместе с --out", file=sys.stderr)
        return 2
    if generation_path and not task:
        print("--generation требует исходный текст задачи (--task)", file=sys.stderr)
        return 2

    mode, path = next(
        (mode, path)
        for mode, path in (
            ("server", args.tests),
            ("client", args.client_tests),
            ("rights", args.rights),
            ("effective-rights", args.effective_rights),
        )
        if path is not None
    )
    try:
        check = load_check(
            mode,
            Path(path),
            Path(args.etalon) if args.etalon else None,
            Path(args.ibcmd).resolve() if args.ibcmd else None,
        )
    except (OSError, ValueError) as error:
        print(f"проверки задачи: {error}")
        return 2
    try:
        if output:
            protected = (Path(args.dt), Path(path), task, generation_path)
            if output.resolve() in {p.resolve() for p in protected if p}:
                raise ValueError("файл отчёта совпадает с входным файлом")
        task_hash = rl.file_sha256(task) if task else None
        generation = read_json(generation_path) if generation_path else {}
        if generation_path and (
            generation.get("status") != "ready"
            or generation.get("task_sha256") != task_hash
            or generation.get("candidate_sha256") != rl.tree_sha256(Path(args.candidate))
        ):
            raise ValueError("артефакт генерации не соответствует тексту задачи или кандидату")
    except (OSError, ValueError) as error:
        print(f"данные прогона: {error}", file=sys.stderr)
        return 2

    exe = lr.find_platform()
    template = snapshot = None
    if exe is None:
        if not output:
            print(lr.unavailable_reason())
            return 2
        result = OneCRunResult(status="infra_error")
    else:
        root = PRISM / "work" / "_onec" / "real"
        try:
            template = rl.prepare_template(Path(args.dt), root / "templates", exe)
            result, snapshot = run_check(
                exe,
                template,
                root / "runs" / args.run,
                Path(args.candidate),
                check,
                root / "etalon",
            )
        except (OSError, RuntimeError) as error:
            if not output:
                raise
            print(f"сбой стенда: {error}", file=sys.stderr)
            result = OneCRunResult(status="infra_error")
    if snapshot is not None:
        print(f"снимок эталона: {snapshot}")
    if output:
        outcome = generation.get("outcome") or {}
        try:
            write_json(
                {
                    "schema_version": 1,
                    "artifact": "real_run",
                    "sample": (generation.get("sample") or digest(generation))
                    if generation
                    else uuid4().hex,
                    "task_id": task_id,
                    "provenance": {
                        "stand": stand_info(),
                        "task_sha256": task_hash,
                        "checks_sha256": check.sha256,
                        "dt_sha256": template.dt_sha256 if template else None,
                        "platform": template.platform if template else None,
                        "mode": check.mode,
                        "etalon_sha256": rl.tree_sha256(check.etalon) if check.etalon else None,
                        "ibcmd_sha256": rl.file_sha256(check.ibcmd) if check.ibcmd else None,
                        "subject": digest(
                            [
                                generation["identity"],
                                generation["requested_model"],
                                generation["budget"],
                                generation.get("reasoning_effort"),
                            ]
                        )
                        if generation
                        else None,
                    },
                    "generation": {
                        **{
                            key: generation.get(key)
                            for key in ("budget", "reasoning_effort", "agent", "requested_model")
                        },
                        "outcome": {
                            key: outcome.get(key)
                            for key in (
                                "elapsed",
                                "answered_by",
                                "tokens_input",
                                "tokens_output",
                                "tokens_cached",
                            )
                        },
                    }
                    if generation
                    else None,
                    "result": result.model_dump(
                        include={"status", "passed", "total", "unverified_tests"}
                    ),
                },
                output,
            )
        except (KeyError, OSError, ValueError) as error:
            print(f"запись артефакта: {error}", file=sys.stderr)
            return 2
    else:
        print(result.model_dump_json(indent=1))
    return 2 if exe is None else 0 if result.status == "ok" else 1


def cmd_run_code_gate(args: argparse.Namespace) -> int:
    """НАША команда (этап 6б): шлюз nat → internal к сервису run-code (сервис run-code-gate)."""
    from harness.runcode.relay import serve

    serve(args.to, args.bind, args.port)
    return 0


def cmd_nav_parity(args: argparse.Namespace) -> int:
    """НАША команда: паритет навигатора со спеком задач (критерий этапа 3)."""
    from harness.navigators import parity, registry

    rep = parity.check(registry.load(args.navigator), only=set(args.task) if args.task else None)
    console.print(
        f"  задач {rep.tasks} · объектов {rep.objects} · полей {rep.fields} · "
        f"отсутствий проверено {rep.absent_checked}"
    )
    for s in rep.skipped:
        console.print(f"  [yellow]не проверено:[/yellow] {s}")
    for f in rep.findings:
        console.print(f"  [red]●[/red] {f.task}: {f.problem}")
    console.print(
        "  [green]● паритет[/green]"
        if rep.ok
        else f"  [red]● расхождений: {len(rep.findings)}[/red]"
    )
    return 0 if rep.ok else 1


def cmd_skills(args: argparse.Namespace) -> int:
    """НАША команда (этап 7): разложить скиллы манифеста на коммите и показать их отпечаток."""
    from harness.skills import SkillsError, materialize, safe_repo
    from harness.subject import load_manifest

    m = load_manifest(args.subject)
    if m.skills is None:
        console.print(f"  [yellow]● в манифесте {m.name} слоя скиллов нет (skills: null)[/yellow]")
        return 1
    try:
        mat = materialize(m.skills)
    except SkillsError as e:
        console.print(f"  [red]● скиллы не собраны:[/red] {e}", highlight=False)
        return 1
    console.print(f"  репозиторий {safe_repo(m.skills.repo)}", highlight=False)
    console.print(json.dumps(mat.identity(m.skills), ensure_ascii=False, indent=2), highlight=False)
    console.print(f"  каталог {mat.dir}", highlight=False)
    if args.list:
        console.print("  " + ", ".join(mat.names), highlight=False)
    return 0


def cmd_artifacts(args: argparse.Namespace) -> int:
    """Развернуть запись оценок обратно в сырьё прогона (логи 1С как они были).

    Зачем команда. Раньше в записи лежали только хвосты логов, и любой ручной разбор
    («почему тут ноль?») требовал нового прогона 1С: минуты на запись, часы на выборку.
    Сырьё и так сохраняется хранилищем замеров, не хватало ссылки — теперь она в
    detail.M.run_key, а команда по ней достаёт артефакты.
    """
    import json

    from harness.execute import measure_cache
    from harness.orchestrate import newest_auto

    if getattr(args, "export", False):
        return _export_artifacts()
    if not args.task or not args.model:
        console.print("[red]укажите задачу и модель (или --export для выгрузки всего сырья)[/]")
        return 2

    path = Path(args.auto) if args.auto else newest_auto(args.task[:1].upper())
    if path is None or not Path(path).exists():
        console.print("[red]нет файла оценок[/]")
        return 2
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    found = [
        (g, r)
        for g in data.get("tasks", [])
        if g["task_id"].upper() == args.task.upper()
        for r in g["runs"]
        if args.model.lower() in g["model_name"].lower()
    ]
    if not found:
        console.print(f"[red]запись {args.task} · {args.model} не найдена в {path}[/]")
        return 2
    group, run = found[0]
    key = ((run.get("detail") or {}).get("M") or {}).get("run_key") or ""
    console.print(f"[bold]{group['task_id']} · {group['model_name']}[/]  оси {run.get('scores')}")
    if not key:
        console.print(
            "[yellow]у записи нет ссылки на сырьё (посчитана до того, как её стали "
            "сохранять) — пересчитайте запись, чтобы ссылка появилась[/]"
        )
        return 1
    raw = measure_cache.get(key) or measure_cache.bundle_get(key)
    if raw is None:
        console.print(
            f"[yellow]сырьё по ключу {key[:12]}… не найдено ни в хранилище замеров, "
            f"ни в выгрузке {measure_cache.BUNDLE.name} — пересчитайте запись[/]"
        )
        return 1
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        for name, field in (
            ("check.log", "check"),
            ("result.txt", "result"),
            ("load.log", "load"),
        ):
            (out / name).write_text(raw.get(field) or "", encoding="utf-8")
        console.print(f"→ {out}/ (check.log, result.txt, load.log)")
        return 0
    for title, field in (("компиляция (check.log)", "check"), ("тесты (result.txt)", "result")):
        body = (raw.get(field) or "").strip()
        console.print(f"\n[bold]{title}[/]")
        console.print(body[:4000] or "[dim](пусто)[/]")
    console.print(
        f"\n[dim]обращение к данным: {raw.get('db')}; "
        f"коды завершения: check={raw.get('check_rc', '').strip()} "
        f"enterprise={raw.get('ent_rc', '').strip()}[/]"
    )
    return 0


def _export_artifacts() -> int:
    """Собрать в репозиторий сырьё всех опубликованных оценок.

    Кэш замеров вне git, поэтому клонировавший репозиторий видел балл, но не мог проверить,
    откуда он взялся: логи 1С остались на машине, где шёл прогон. Выгрузка берёт только те
    прогоны, на которые ссылаются сами записи, и это доли процента кэша.
    """
    import json

    from harness.execute import measure_cache
    from harness.loaders import PRISM

    keys: set[str] = set()
    autos = sorted((PRISM / "results" / "auto").glob("experiment_*_auto_l1.json"))
    for path in autos:
        data = json.loads(path.read_text(encoding="utf-8"))
        for group in data.get("tasks", []):
            for run in group.get("runs", []):
                k = ((run.get("detail") or {}).get("M") or {}).get("run_key")
                if k:
                    keys.add(k)

    items: dict[str, dict] = {}
    missing = 0
    for k in sorted(keys):
        raw = measure_cache.get(k) or measure_cache.bundle_get(k)
        if raw is None:
            missing += 1
            continue
        items[k] = raw
    written = measure_cache.bundle_write(items)
    size = measure_cache.BUNDLE.stat().st_size / 1e6
    console.print(f"→ {measure_cache.BUNDLE.relative_to(PRISM)}: {written} прогонов, {size:.1f} МБ")
    if missing:
        console.print(
            f"[yellow]{missing} записей ссылаются на сырьё, которого нет ни в кэше, "
            f"ни в прежней выгрузке — их разбор потребует пересчёта[/]"
        )
    return 1 if missing else 0


def cmd_audit(args: argparse.Namespace) -> int:
    from harness import audit

    sections, ok = audit.run_audit(
        category=args.category,
        experiment=Path(args.experiment) if args.experiment else None,
        auto=Path(args.auto) if args.auto else None,
        baseline=Path(args.baseline) if args.baseline else None,
    )
    brand_title("аудит корпуса результатов")
    print_status_sections(sections)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(audit.to_markdown(sections), encoding="utf-8")
        console.print(f"  подробный отчёт: {out}\n", style="dim", highlight=False)
    fails = sum(st == "fail" for s in sections for st, _ in s["items"])
    warns = sum(st == "warn" for s in sections for st, _ in s["items"])
    warn_tail = f"   [yellow]внимание: {warns}[/yellow]" if warns else ""
    if ok:
        console.print(f"  [dim]итог[/dim]   [green]● корпус без нарушений[/green]{warn_tail}\n")
    else:
        console.print(f"  [dim]итог[/dim]   [red]● нарушений: {fails}[/red]{warn_tail}\n")
    return 0 if ok else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    from harness import preflight

    sections, verdict = preflight.doctor_sections()
    preflight.render_doctor(sections, verdict)
    return 0


def cmd_ping(args: argparse.Namespace) -> int:
    from harness import preflight
    from harness.loaders import load_generation

    catalog = load_generation().models
    unknown = [k for k in (args.models or []) if k not in catalog]
    known = [k for k in (args.models or []) if k in catalog]
    if unknown and not known:  # все запрошенные ключи — мимо каталога: пинговать нечего
        brand_title("связь с моделями")
        console.print(f"  [red]●[/red] нет такой модели: {', '.join(unknown)}", highlight=False)
        console.print("  [dim]список ключей моделей: prism models[/dim]\n", highlight=False)
        return 1
    if unknown:  # часть ключей неизвестна — предупреждаем и пингуем остальные
        console.print(
            f"  [yellow]●[/yellow] пропускаю неизвестные: {', '.join(unknown)} "
            "[dim](prism models)[/dim]",
            highlight=False,
        )
    results = preflight.ping_models(args.models)
    preflight.render_ping(results)
    return 1 if any(r["status"] == "fail" for r in results) else 0


def cmd_models(args: argparse.Namespace) -> int:
    from rich.table import Table

    from harness.generate.adapters.registry import ADAPTER_REQUIRED_KEYS
    from harness.loaders import load_generation
    from harness.settings import credentials_env

    gen = load_generation()
    env = credentials_env()
    brand_title("каталог моделей")
    grid = Table.grid(padding=(0, 2))
    grid.add_column(width=2, justify="center")  # ключ канала есть?
    grid.add_column(style="bold")  # ключ модели (для --models)
    grid.add_column()  # имя
    grid.add_column(style="dim")  # вендор · адаптер
    grid.add_column(style="dim")  # возможности
    has_key = False
    for key, m in gen.models.items():
        caps = m.capabilities or {}
        missing = [k for k in ADAPTER_REQUIRED_KEYS.get(m.access.adapter, []) if k not in env]
        dot = "[green]●[/green]" if not missing else "[dim]○[/dim]"
        has_key = has_key or not missing
        marks = []
        if caps.get("supports_tools"):
            marks.append("tools (кат. B)")
        if caps.get("supports_seed"):
            marks.append("seed")
        grid.add_row(dot, key, m.name, f"{m.vendor} · {m.access.adapter}", " · ".join(marks))
    console.print(grid)
    legend = "  [green]●[/green] ключ канала задан   [dim]○ нет ключа (см. .env.example)[/dim]"
    console.print(f"\n{legend}", highlight=False)
    console.print(
        f"  [dim]всего {len(gen.models)} · пинг: prism ping --models <ключ>[/dim]\n",
        highlight=False,
    )
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    from datetime import datetime

    from harness import submit
    from harness.loaders import PRISM

    if args.verify:  # приём чужого пакета: сверка версии бенчмарка
        brand_title("проверка пакета")
        path = Path(args.verify)
        if not path.exists():  # допускаем короткое имя — ищем в results/submissions/
            alt = PRISM / "results" / "submissions" / path.name
            path = alt if alt.exists() else path
        if not path.exists():
            console.print(f"  [red]●[/red] пакет не найден: {args.verify}", highlight=False)
            subs = sorted((PRISM / "results" / "submissions").glob("*_submission.json"))
            if subs:
                console.print("  [dim]есть в results/submissions/:[/dim]", highlight=False)
                for s in subs:
                    console.print(f"    [dim]{s.name}[/dim]", highlight=False)
            console.print()
            return 1
        info = submit.verify_submission(path)
        sub = info["submission"]
        if not info["compatible"]:
            console.print(
                "  [red]●[/red] несовместимо: прогон на другой версии бенчмарка — цифры несравнимы",
                highlight=False,
            )
            console.print(
                f"  [dim]пакет {str(sub.get('compat_hash', '?'))[:12]} ≠ "
                f"репо {info['current_hash'][:12]}[/dim]\n",
                highlight=False,
            )
            return 1
        console.print(
            "  [green]●[/green] совместимо с текущим репозиторием (compat_hash совпал)",
            highlight=False,
        )
        console.print(f"  [dim]моделей[/dim] {len(sub.get('models', []))}\n", highlight=False)
        if args.apply:
            out = submit.apply_submission(sub)
            console.print(
                f"  [green]→ влито в {out.relative_to(PRISM)}[/green]  "
                f"[dim]пересоберите лидерборд: prism docs[/dim]\n",
                highlight=False,
            )
        else:
            console.print("  [dim]влить в results/auto/: повторите с --apply[/dim]\n")
        return 0

    brand_title("упаковка прогона")
    out, sub = submit.build_submission(args.experiment, created=datetime.now().isoformat())
    console.print(f"  [green]→ {out.relative_to(PRISM)}[/green]", highlight=False)
    console.print(
        f"  [dim]compat_hash[/dim] {sub['compat_hash'][:12]}   "
        f"[dim]моделей[/dim] {len(sub['models'])}",
        highlight=False,
    )
    console.print(
        "  [dim]поделиться: приложите файл к PR или пришлите автору "
        "(он сверит: prism submit --verify)[/dim]\n",
        highlight=False,
    )
    return 0


def print_quickstart() -> None:
    """Шпаргалка-«главная»: что набрать, когда `prism` вызван без команды."""
    print_logo()  # брендовый баннер (тихо ничего на не-tty)
    console.print(
        f"  [dim]GenLab-1C · PRISM[/dim] [bold]v{VERSION}[/bold] [dim]· издание core[/dim]\n",
        highlight=False,
    )
    steps = [
        ("какие задачи в банке", "prism tasks"),
        ("какие модели в каталоге", "prism models"),
        ("всё ли готово к работе", "prism doctor"),
        ("проверить связь с моделями", "prism ping"),
        ("сухой прогон без сети", "prism generate --category A --mock"),
        ("сгенерировать код моделями", "prism generate --category A"),
        ("пересчитать оценку L1", "prism score"),
        ("посмотреть результаты", "prism leaderboard"),
        ("проверить здоровье корпуса", "prism audit"),
        ("поделиться результатом", "prism submit"),
    ]
    for desc, cmd in steps:
        console.print(f"  {desc:<30}[{ACCENT}]{cmd}[/{ACCENT}]", highlight=False)
    console.print(
        f"\n  справка по любой команде     [{ACCENT}]prism <команда> --help[/{ACCENT}]"
        f"\n  установка и тесты            [{ACCENT}]make setup-all[/{ACCENT}] · "
        f"[{ACCENT}]make test[/{ACCENT}]\n",
        highlight=False,
    )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="prism",
        description="PRISM — бенчмарк кодогенерации 1С.",
        formatter_class=argparse.RawDescriptionHelpFormatter,  # epilog с примерами — как есть
        epilog=(
            "Примеры:\n"
            "  prism                       шпаргалка (эта подсказка)\n"
            "  prism leaderboard           кто впереди (мгновенно, без пересчёта)\n"
            "  prism score --full          пересчитать L1 + построчные детали\n"
            "  prism check --task B15       быстро прогнать эталон одной задачи\n\n"
            "Справка по команде:  prism <команда> --help"
        ),
    )
    ap.add_argument(
        "--version", action="version", version=f"prism {VERSION}", help="показать версию и выйти"
    )
    # без подкоманды — не ошибка, а шпаргалка (см. main); поэтому required=False
    sub = ap.add_subparsers(dest="command", required=False, metavar="<команда>")

    ge = sub.add_parser(
        "generate",
        help="генерация кода кандидатов моделями по изданию",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  prism generate --category A --mock           сухой прогон без сети (эталон)\n"
            "  prism generate --category A --dry-run        смета стоимости без сети\n"
            "  prism generate --category A --models deepseek gemini\n"
            "  prism generate --category B --tasks B1 B2 --max-cost 5"
        ),
    )
    ge.add_argument(
        "--category",
        required=True,
        choices=["A", "B", "T"],
        help="категория задач (T — НАША: правдивость)",
    )
    ge.add_argument("--edition", default="core", help="издание из editions/ (по умолчанию core)")
    ge.add_argument(
        "--agent",
        default=None,
        help="агент из agents/ (НАШЕ, этап 6; только с --edition agent, по умолчанию builtin)",
    )
    ge.add_argument(
        "--tools",
        nargs="*",
        default=None,
        help="доп. MCP-сервисы агента из navigators/ (НАШЕ, этап 6б), напр. run-code",
    )
    ge.add_argument("--models", nargs="*", default=None, help="ключи моделей (по умолчанию все)")
    ge.add_argument(
        "--tasks", nargs="*", default=None, help="id задач (по умолчанию все категории)"
    )
    ge.add_argument(
        "--resume",
        default=None,
        metavar="EXP_NAME",
        help="дозапустить эксперимент по имени: пропустить готовые пары",
    )
    ge.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="параллельных пар задача×модель (по умолчанию из params.yaml)",
    )
    ge.add_argument(
        "--max-cost",
        dest="max_cost",
        type=float,
        default=None,
        metavar="USD",
        help="кап стоимости: новые пары не запускать сверх порога",
    )
    ge.add_argument(
        "--retries",
        type=int,
        default=3,
        help="повторов при транзиентном сбое сети (по умолчанию 3)",
    )
    ge.add_argument(  # НАША правка (этап 5)
        "--subject",
        default=None,
        metavar="ФАЙЛ",
        help="манифест испытуемого (subjects/<имя>.yaml): модель, навигатор, издание и прочие слои; "
        "отпечаток испытуемого пишется в результат",
    )
    ge.add_argument(  # НАША правка (этап 3)
        "--navigator",
        default=None,
        help="навигатор метаданных для B/T: имя из navigators/ (по умолчанию spec — как у вендора; "
        "gyrfalcon — MCP-сервис navigator)",
    )
    ge.add_argument(
        "--dry-run",
        action="store_true",
        help="только предполётная оценка стоимости, без вызовов сети",
    )
    ge.add_argument(
        "--mock",
        nargs="?",
        const="canonical",
        default=None,
        choices=["canonical", "stub"],
        help="сухой прогон конвейера без сети: имитация модели mock/echo "
        "(canonical — отдаёт эталон задачи, stub — заглушку; по умолчанию canonical)",
    )
    ge.set_defaults(func=cmd_generate)

    add_report_commands(sub)

    lb = sub.add_parser(
        "leaderboard",
        help="мгновенная сводка лидерборда из готовой оценки L1 (без пересчёта)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  prism leaderboard            свежий лидерборд A и B\n"
            "  prism leaderboard --full     + построчная таблица S·M·O·P·Q и срезы по тегам"
        ),
    )
    lb.add_argument(
        "--experiment",
        type=Path,
        default=None,
        metavar="AUTO_L1",
        help="путь к results/auto/*_auto_l1.json (по умолчанию свежайший каждой категории)",
    )
    lb.add_argument(
        "--full", action="store_true", help="добавить построчную таблицу S·M·O·P·Q и срезы по тегам"
    )
    lb.set_defaults(func=cmd_leaderboard)

    sc = sub.add_parser(
        "score",
        help="авто-оценка L1 готовых генераций по изданию (пересчёт)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  prism score                          свежий прогон A и B → два лидерборда\n"
            "  prism score --full                   + построчные детали S·M·O·P·Q\n"
            "  prism score --models ygpt5_lite ygpt51_pro\n"
            "                                       оценить только эти модели, дозаписать в auto_l1\n"
            "  prism score --task B16 B17 B18 B19 B20\n"
            "                                       оценить только эти задачи на всех моделях\n"
            "  prism score --runner docker          ось M в песочнице Docker"
        ),
    )
    sc.add_argument(
        "--experiment",
        type=Path,
        default=None,
        help="путь к experiment_*.json (по умолчанию свежайший каждой категории — A и B)",
    )
    sc.add_argument(
        "--edition",
        default=None,
        help="издание из editions/ (по умолчанию — издание испытуемых эксперимента, иначе core)",
    )
    sc.add_argument(
        "--models",
        nargs="*",
        default=None,
        metavar="KEY",
        help="оценить только эти модели (ключи каталога) с дозаписью в существующий auto_l1; "
        "прежние модели не пересчитываются",
    )
    sc.add_argument(
        "--task",
        nargs="*",
        default=None,
        metavar="ID",
        help="оценить только эти задачи (напр. --task B16 B17) с дозаписью в auto_l1; "
        "прочие задачи не пересчитываются. Комбинируется с --models",
    )
    sc.add_argument(
        "--out",
        type=Path,
        default=None,
        help="куда писать (по умолчанию results/auto/<exp>_auto_l1.json)",
    )
    sc.add_argument(
        "--full", action="store_true", help="построчная таблица S·M·O·P·Q и срезы вместо лидерборда"
    )
    _add_runtime_flags(sc)
    sc.set_defaults(func=cmd_score)

    rb = sub.add_parser(
        "rebuild",
        help="пересобрать experiment_*.json из всех чекпойнтов .parts (без сети)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Зачем: после дозапуска новых моделей через resume рулон-json содержит только\n"
            "пары последнего --models, а .parts хранят полный набор. Команда приводит json\n"
            "к полному составу с диска (источник правды — .parts).\n\n"
            "Пример:\n"
            "  prism rebuild experiment_A_20260617_031633"
        ),
    )
    rb.add_argument("experiment", help="имя эксперимента или путь к experiment_*.json / *.parts")
    rb.set_defaults(func=cmd_rebuild)

    ch = sub.add_parser(
        "check",
        help="проверка целостности контрактов, заданий, эталонов",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  prism check                  полная проверка (гейт перед коммитом)\n"
            "  prism check --task B15       быстро: эталон только задачи B15\n"
            "  prism check --category A     эталоны только категории A"
        ),
    )
    ch.add_argument(
        "--task",
        nargs="*",
        default=None,
        metavar="ID",
        help="экспресс: прогнать эталоны только этих задач (напр. --task B15)",
    )
    ch.add_argument(
        "--category",
        default=None,
        choices=["A", "B", "T"],
        help="экспресс: прогнать эталоны только этой категории",
    )
    _add_runtime_flags(ch)
    ch.set_defaults(func=cmd_check)

    # НАША команда (этап 3): выгрузки задач для индексатора навигатора
    ns = sub.add_parser(
        "nav-src",
        help="выгрузки конфигураций задач B/T для индексатора навигатора → work/nav/src",
    )
    ns.add_argument("--task", nargs="*", default=None, metavar="ID", help="только эти задачи")
    ns.set_defaults(func=cmd_nav_src)

    np_ = sub.add_parser(
        "nav-parity",
        help="критерий этапа 3: навигатор отдаёт ровно конфигурацию спека задач B/T",
    )
    np_.add_argument("--navigator", default="gyrfalcon", help="имя из navigators/")
    np_.add_argument("--task", nargs="*", default=None, metavar="ID", help="только эти задачи")
    np_.set_defaults(func=cmd_nav_parity)

    sk = sub.add_parser(
        "skills",
        help="этап 7: разложить скиллы манифеста на коммите (work/skills) и показать их отпечаток",
    )
    sk.add_argument("--subject", required=True, help="манифест испытуемого (subjects/<имя>.yaml)")
    sk.add_argument("--list", action="store_true", help="перечислить скиллы")
    sk.set_defaults(func=cmd_skills)

    rc = sub.add_parser(
        "run-code-serve",
        help="MCP-сервер run_code: функция кандидата на пустой базе задачи (сервис run-code)",
    )
    rc.add_argument("--bind", default="0.0.0.0")  # noqa: S104 — сервис живёт в internal-сети compose
    rc.add_argument("--port", type=int, default=8790)
    rc.set_defaults(func=cmd_run_code_serve)

    rg = sub.add_parser(
        "real-generate",
        help="получить ответ реалистичной задачи: голый CLI-агент или испытуемый в полной среде",
    )
    rg.add_argument("--task", type=Path, required=True, help="текст задачи Markdown")
    rg.add_argument("--out", type=Path, required=True, help="новый каталог ответа и расширения")
    rg.add_argument(
        "--subject",
        help="манифест subjects/<имя>.yaml: полная среда (модель, агент, навигатор, скиллы)",
    )
    rg.add_argument(
        "--project", help="с --subject: проект базы задачи в навигаторе (индекс БП, не id задачи)"
    )
    rg.add_argument(
        "--wall-s",
        type=float,
        help="с --subject: предел времени хода, с (по умолчанию — бюджет агента из agents/*.yaml)",
    )
    rg.add_argument(
        "--template", type=Path, help="голый профиль: шаблон расширения с одним модулем"
    )
    rg.add_argument("--agent", choices=["dsh", "zcode"], help="голый профиль: CLI-агент")
    rg.add_argument("--model", help="голый профиль: ключ модели из generation/models.yaml")
    rg.set_defaults(func=cmd_real_generate)

    rr = sub.add_parser(
        "real-run",
        help="этап 9б: ход расширения кандидата на базе из DT (реалистичный трек), тесты в отменяемой транзакции",
    )
    rr.add_argument(
        "--dt",
        default=os.environ.get("PRISM_REAL_DT") or None,
        required=not os.environ.get("PRISM_REAL_DT"),
        help="DT базы (приносит пользователь); по умолчанию — переменная PRISM_REAL_DT",
    )
    rr.add_argument("--candidate", required=True, help="каталог исходников расширения кандидата")
    check_group = rr.add_mutually_exclusive_group(required=True)
    check_group.add_argument("--tests", help="модуль тестов задачи (ПризмаТесты, .bsl)")
    check_group.add_argument("--client-tests", help="модуль клиентских тестов формы (.bsl)")
    check_group.add_argument("--rights", help="критерии объявленных прав ролей (JSON)")
    check_group.add_argument(
        "--effective-rights", help="критерии прав в сеансе пользователя (JSON)"
    )
    rr.add_argument("--ibcmd", help="путь к ibcmd для проверки фактических прав")
    rr.add_argument(
        "--etalon", default=None, help="каталог эталонного расширения — для снимка на той же базе"
    )
    rr.add_argument(
        "--run", default="manual", help="имя прогона: копия базы work/_onec/real/runs/<run>"
    )
    rr.add_argument("--out", type=Path, help="артефакт прогона с данными для prism report")
    rr.add_argument("--task-id", help="идентификатор задачи для --out")
    rr.add_argument("--task", type=Path, help="исходный текст задачи для записи отпечатка")
    rr.add_argument("--generation", type=Path, help="generation.json из prism real-generate")
    rr.set_defaults(func=cmd_real_run)

    rn = sub.add_parser(
        "real-nav-src",
        help="выгрузить конфигурацию базы реалистичного трека для индекса навигатора",
    )
    rn.add_argument(
        "--dt",
        default=os.environ.get("PRISM_REAL_DT") or None,
        help="DT базы; по умолчанию — переменная PRISM_REAL_DT",
    )
    rn.add_argument(
        "--name", required=True, help="имя проекта навигатора (real-generate --project)"
    )
    rn.set_defaults(func=cmd_real_nav_src)

    sp = sub.add_parser(
        "score-spec", help="этап 9б-3: оценить техпостановку и парный результат разработки"
    )
    sp.add_argument("--answer", required=True, help="техпостановка (.md с блоком json)")
    sp.add_argument(
        "--reference", required=True, help="утверждённый список объектов для задачи (JSON)"
    )
    sp.add_argument(
        "--index", required=True, help="доверенный индекс gyrfalcon той же конфигурации (.db)"
    )
    sp.add_argument("--comparison", help="описание пары результатов разработки (JSON)")
    sp.add_argument("--out", help="путь для JSON-отчёта")
    sp.add_argument("--task", type=Path, help="исходный текст задачи для переносимого отчёта")
    sp.add_argument("--task-id", help="идентификатор задачи для переносимого отчёта")
    sp.add_argument(
        "--subject-fingerprint", help="отпечаток испытуемого, подготовившего постановку"
    )
    sp.add_argument("--controls-fingerprint", help="отпечаток условий генерации постановки")
    sp.set_defaults(func=cmd_score_spec)

    rg = sub.add_parser(
        "run-code-gate",
        help="шлюз к run-code: пересылка POST /mcp из сети nat в internal-сеть (сервис run-code-gate)",
    )
    rg.add_argument("--to", default="http://172.30.90.10:8790/mcp")
    rg.add_argument("--bind", default="0.0.0.0")  # noqa: S104
    rg.add_argument("--port", type=int, default=8791)
    rg.set_defaults(func=cmd_run_code_gate)

    ar = sub.add_parser(
        "artifacts",
        help="сырьё прогона по записи оценок: логи 1С как они были",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            '  prism artifacts B12 "Qwen3.8 27b"          вывести логи в терминал\n'
            '  prism artifacts B19 "Claude Opus 5" --out /tmp/raw   сохранить файлами'
        ),
    )
    ar.add_argument("task", nargs="?", help="id задачи, напр. B12")
    ar.add_argument("model", nargs="?", help="имя модели (подстрока, регистр не важен)")
    ar.add_argument(
        "--export",
        action="store_true",
        help="собрать сырьё всех опубликованных оценок в results/artifacts.jsonl.gz (для репозитория)",
    )
    ar.add_argument("--auto", default=None, metavar="PATH", help="файл оценок (по умолч. свежий)")
    ar.add_argument("--out", default=None, metavar="DIR", help="сохранить файлами в каталог")
    ar.set_defaults(func=cmd_artifacts)

    ad = sub.add_parser(
        "audit",
        help="аудит корпуса результатов: инварианты поверх готовых оценок",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Чем отличается от check: check проверяет ОПРЕДЕЛЕНИЕ бенчмарка (задачи, эталоны,\n"
            "контракты), audit — его РЕЗУЛЬТАТЫ (связку рулона с оценками, согласованность осей,\n"
            "условия прогона, дрейф). Аудит ничего не правит.\n\n"
            "Примеры:\n"
            "  prism audit                      оба прогона, сводка в терминал\n"
            "  prism audit --category B         только платформенные задачи\n"
            "  prism audit --out audit.md       плюс подробный отчёт со списками записей\n"
            "  prism audit --baseline results/auto/snapshots/<дата>_before_hygiene\n"
            "                                   сверить с базовой линией (что изменилось и где)"
        ),
    )
    ad.add_argument("--category", default=None, choices=["A", "B"], help="только эта категория")
    ad.add_argument(
        "--experiment", default=None, metavar="PATH", help="рулон генерации (по умолчанию свежий)"
    )
    ad.add_argument(
        "--auto", default=None, metavar="PATH", help="файл оценок (по умолчанию свежий)"
    )
    ad.add_argument(
        "--baseline", default=None, metavar="DIR", help="каталог снимка для сверки дрейфа"
    )
    ad.add_argument(
        "--out", default=None, metavar="PATH", help="записать подробный отчёт (markdown)"
    )
    ad.set_defaults(func=cmd_audit)

    tk = sub.add_parser(
        "tasks", help="показать банк задач (id для --task) и пересобрать tasks/README.md"
    )
    tk.set_defaults(func=cmd_tasks)

    md = sub.add_parser("models", help="показать каталог моделей (ключи для --models, без сети)")
    md.set_defaults(func=cmd_models)

    dc = sub.add_parser(
        "docs",
        help="регенерировать таблицы лидерборда и бейджи в README/leaderboard/status из оценок L1",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Подменяет регионы между <!-- prism:KEY --> в README.md и docs/leaderboard.md\n"
            "данными из results/auto/*_auto_l1.json. Запускать после prism score."
        ),
    )
    dc.set_defaults(func=cmd_docs)

    cg = sub.add_parser(
        "charts",
        help="сгенерировать графики лидерборда (SVG+PNG, matplotlib) из оценок L1",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Рендерит ранжир по Q̄, профиль по осям SMOP и радар для топ-N моделей\n"
            "(по A и B) в results/charts/. Нужен matplotlib: uv sync --group charts.\n"
            "Примеры:\n"
            "  prism charts\n"
            "  prism charts --top 6 --out docs/assets/charts"
        ),
    )
    cg.add_argument("--out", default=None, help="каталог вывода (по умолчанию results/charts/)")
    cg.add_argument(
        "--top", type=int, default=8, help="сколько моделей на радаре/сравнении (по умолчанию 8)"
    )
    cg.set_defaults(func=cmd_charts)

    dr = sub.add_parser(
        "doctor",
        help="быстрый чек готовности: окружение, инструменты осей, ключи моделей (без сети)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Не делает прогонов в 1С и сетевых вызовов — только смотрит, что установлено.",
    )
    dr.set_defaults(func=cmd_doctor)

    pg = sub.add_parser(
        "ping",
        help="живой минимальный запрос к моделям — проверить ключ и связь (тратит немного токенов)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Шлёт по одному короткому запросу на модель → расходует немного токенов.\n"
            "Примеры:\n"
            "  prism ping                   все модели каталога с заданными ключами\n"
            "  prism ping --models deepseek gemini"
        ),
    )
    pg.add_argument(
        "--models", nargs="*", default=None, metavar="KEY", help="ключи моделей (по умолчанию все)"
    )
    pg.set_defaults(func=cmd_ping)

    sb = sub.add_parser(
        "submit",
        help="упаковать свой прогон для шеринга (с хеш-суммой совместимости) или принять чужой",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  prism submit                         собрать пакет из свежей оценки L1\n"
            "  prism submit --verify file.json      сверить чужой пакет с этим репо\n"
            "  prism submit --verify file.json --apply   + влить в results/auto/"
        ),
    )
    sb.add_argument(
        "--experiment",
        type=Path,
        default=None,
        metavar="AUTO_L1",
        help="путь к results/auto/*_auto_l1.json для упаковки (по умолчанию свежайший)",
    )
    sb.add_argument(
        "--verify",
        type=Path,
        default=None,
        metavar="FILE",
        help="режим автора: сверить отпечаток пакета с текущим репозиторием",
    )
    sb.add_argument(
        "--apply",
        action="store_true",
        help="с --verify: при совместимости влить оценку в results/auto/",
    )
    sb.set_defaults(func=cmd_submit)

    return ap


def main(argv: list[str] | None = None) -> int:
    from harness.settings import load_runtime_env

    load_runtime_env()  # .env → os.environ (рантайм-переменные PRISM_* работают из .env)
    args = build_parser().parse_args(argv)
    if not getattr(args, "command", None):  # `prism` без команды → шпаргалка, не ошибка
        print_quickstart()
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
