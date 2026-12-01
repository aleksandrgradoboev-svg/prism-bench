"""Замер оси O категории B ТЕХЖУРНАЛОМ на локальной платформе — только внутри контейнера.

НАША правка (не вендорская). Близнец perf_run._run_container: та же синтетическая растущая
база, тот же замерочный харнесс, тот же разбор техжурнала (perf_run._parse_db_ops) — второй
интерпретации событий быть не должно. Отличие одно: платформа не в отдельном Linux-контейнере
на замер, а та, на которой работает local_runner, то есть харнесс и 1cv8t.exe в одном
Windows-контейнере (сервис harness-onec в compose.yaml).

Почему только в контейнере. logcfg.xml платформа читает из каталога conf — он ОБЩИЙ для всех
процессов этой установки. На хосте его подхватили бы все процессы 1С машины, включая живые
базы. Поэтому включается переменной PRISM_ONEC_TECHLOG=1, которую задаёт только compose-сервис;
без неё ось O честно «не измерена», как раньше.

Три свойства Windows-платформы, проверенные 01.12.2026 на учебной 8.5.4.2072 в контейнере:
  * logcfg.xml берётся из <версия>\\bin\\conf (рядом с conf.cfg);
  * журнал пишется в <location>\\1cv8t_<pid>\\*.log — каталог на процесс. Пока logcfg лежит,
    журналят ВСЕ стартующие процессы 1С контейнера (параллельные прогоны M/P других
    кандидатов тоже). Поэтому замеры сериализованы замком, а перед разбором из журнала
    удаляются каталоги чужих процессов — счёт принадлежит только сеансу замера;
  * компоненты dmf и cfgtest в учебной поставке отсутствуют — их EXCP-предупреждения в
    журнале штатные и на счёт не влияют (считаются только SDBL/DBV8DBEng кандидата).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from pathlib import Path

from harness.execute import measure_cache
from harness.execute.onec import local_runner
from harness.execute.onec.assemble import assemble_run_config
from harness.execute.onec.perf_run import (
    LOGCFG,
    TECHLOG_EMPTY,
    DbOpsResult,
    _parse_db_ops,
    _perf_key,
    _synth_perf_task,
)
from harness.execute.onec.runner import detect_entry_point
from harness.execute.sandbox import candidate_env

PERF_ENTERPRISE_TIMEOUT_S = 120  # как `timeout 120` в контейнерной ветке вендора
_techlog_lock = threading.Lock()


def techlog_allowed() -> bool:
    """Техжурнал разрешён только там, где conf платформы ничей, кроме нашего (контейнер)."""
    return os.environ.get("PRISM_ONEC_TECHLOG", "").strip() == "1"


def logcfg_path(exe: Path) -> Path:
    return exe.parent / "conf" / "logcfg.xml"


def _logcfg_for(location: Path) -> str:
    """Тот же logcfg, что у вендора, но с Windows-путём журнала этого замера."""
    return LOGCFG.replace('location="/work/techlog"', f'location="{location}"')


def _keep_only_process(techlog: Path, pid: int) -> None:
    """Оставить в журнале только каталог процесса замера (1cv8t_<pid>), чужие удалить."""
    if not techlog.is_dir():
        return
    for d in techlog.iterdir():
        if d.is_dir() and not d.name.endswith(f"_{pid}"):
            shutil.rmtree(d, ignore_errors=True)


def _run_session(exe: Path, work_dir: Path) -> None:
    """База + загрузка конфы БЕЗ журнала, затем один сеанс ENTERPRISE с журналом."""
    ib = work_dir / "ib"
    techlog = work_dir / "techlog"
    for p in (ib, techlog):
        if p.exists():
            shutil.rmtree(p)
    (work_dir / "result.txt").unlink(missing_ok=True)
    ib.mkdir(parents=True)
    techlog.mkdir(parents=True)
    conn = f"File={ib};"
    local_runner._step(exe, ["CREATEINFOBASE", f"{conn}Locale=ru_RU;"], work_dir / "create.log")
    local_runner._step(
        exe,
        [
            "DESIGNER",
            "/IBConnectionString",
            conn,
            "/LoadConfigFromFiles",
            str(work_dir / "run-cfg"),
        ],
        work_dir / "load.log",
    )
    local_runner._step(
        exe, ["DESIGNER", "/IBConnectionString", conn, "/UpdateDBCfg"], work_dir / "upd.log"
    )

    cfg = logcfg_path(exe)
    with _techlog_lock:
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(_logcfg_for(techlog), encoding="utf-8")
        try:
            proc = subprocess.Popen(  # noqa: S603 — найденный 1cv8t.exe, не ввод модели
                [
                    str(exe),
                    "ENTERPRISE",
                    "/IBConnectionString",
                    conn,
                    "/C",
                    "ПрогонТеста",
                    "/DisableStartupDialogs",
                    "/DisableStartupMessages",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=candidate_env(),  # исполняется код кандидата — без секретов харнесса
            )
            try:
                proc.wait(timeout=PERF_ENTERPRISE_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        finally:
            cfg.unlink(missing_ok=True)
    _keep_only_process(techlog, proc.pid)


def measure_db_ops_local(
    candidate_code: str,
    task_dir: Path,
    perf: dict,
    n: int,
    work_dir: Path,
    entry_patterns: list[str],
) -> DbOpsResult:
    """Локальный близнец perf_run.measure_db_ops (кэш, сборка, разбор — те же)."""
    if not techlog_allowed():
        return DbOpsResult(size=n, note="техжурнал на хосте запрещён (PRISM_ONEC_TECHLOG≠1)")
    entry = detect_entry_point(candidate_code, entry_patterns)
    if entry is None:
        return DbOpsResult(size=n, note="в коде кандидата нет функции")
    exe = local_runner.find_platform()
    if exe is None:
        return DbOpsResult(size=n, note=local_runner.unavailable_reason())

    # Метка инструмента в ключе — платформа (путь + версия): число обращений к СУБД зависит
    # от неё, и замеры docker-образа вендора с нашими смешиваться не должны.
    ckey = (
        _perf_key(candidate_code, task_dir, perf, n, entry, tool=f"local:{exe}")
        if measure_cache.enabled()
        else None
    )
    cached = measure_cache.get(ckey) if ckey else None
    if cached is not None:
        return DbOpsResult(**cached)

    work_dir.mkdir(parents=True, exist_ok=True)
    cache = local_runner._empty_cfg_cache(exe)
    if cache is None:
        return DbOpsResult(size=n, note="нет пустой конфы")
    empty = work_dir / "empty-cfg"
    shutil.copytree(cache, empty, dirs_exist_ok=True)
    synth = _synth_perf_task(task_dir, perf, n, work_dir / "perf-task")
    assemble_run_config(
        synth,
        candidate_code,
        entry,
        empty,
        work_dir / "run-cfg",
        result_path=str(work_dir / "result.txt"),
    )
    _run_session(exe, work_dir)
    res = _parse_db_ops(work_dir, n)
    if ckey and res.note != TECHLOG_EMPTY:  # то же правило кэша, что у вендора
        measure_cache.put(ckey, res.model_dump())
    return res
