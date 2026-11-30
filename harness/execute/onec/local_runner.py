"""Прогон кандидата категории B на ЛОКАЛЬНОЙ платформе 1С (Windows, без Docker).

НАША правка (не вендорская): включается PRISM_ONEC_RUNNER=local, вендорское
поведение по умолчанию (docker) не затронуто. Петля та же, что в runner.py:
  detect_entry_point → предфильтр безопасности → assemble_run_config →
  CREATEINFOBASE → /LoadConfigFromFiles → /UpdateDBCfg → /CheckModules →
  ENTERPRISE /C ПрогонТеста → parse_result.
Разборы логов и модель результата реиспользуются из runner.py — второй
интерпретации формата result.txt быть не должно.

Отличия от контейнера, и почему они безопасны:
  * Xvfb не нужен — Windows-клиент рисует в обычную сессию, /DisableStartupDialogs
    гасит диалоги; chmod не нужен — файлы пишутся от нашего же пользователя.
  * Изоляции контейнера нет → кандидатский код исполняется на нашей машине.
    Закрыто предфильтром (решение владельца контура 14.08.2026 — ограничиться рабочим
    каталогом): кандидат со ЗапуститьПриложение / КомандаСистемы / COM /
    HTTP(FTP)-соединениями / файловыми операциями НЕ ЗАПУСКАЕТСЯ и получает
    status=no_result («не измерено»), а не ноль баллов — мы отказались мерить,
    а не кандидат провалился.

Поиск платформы — перенос из нашей прежней надстройки tbench (build_local.py,
проверен живьём 19.08.2026): оба корня Program Files, версия годна только если
в ней реально лежит bin/1cv8.exe. Версия НЕ зашита: PRISM_ONEC_VERSION либо
самая свежая из установленных.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

from .runner import (
    STEP_TIMEOUT_S,
    OneCRunResult,
    _parse_compile_log,
    _read,
    detect_entry_point,
    parse_result,
)

PLATFORM_ROOTS = (Path(r"C:\Program Files\1cv8"), Path(r"C:\Program Files (x86)\1cv8"))
ENTERPRISE_TIMEOUT_S = 90  # как у вендора: чужой дефект не должен висеть

# Предфильтр безопасности: у B-задач предметная область — данные внутри базы;
# кандидату НЕЗАЧЕМ трогать процессы, COM, сеть и файлы. Нашёл маркер — не
# запускаем. Ложное срабатывание (маркер в комментарии/строке) даёт «не
# измерено», не искажая балл, — осознанно меняем полноту на безопасность.
_DANGEROUS_RE = re.compile(
    r"ЗапуститьПриложение|КомандаСистемы|НачатьЗапускПриложения"
    r"|Новый\s+COMОбъект|New\s+COMObject|ПодключитьВнешнююКомпоненту"
    r"|HTTPСоединение|FTPСоединение|HTTPСервисОтвет|WSПрокси|ИнтернетПочта"
    r"|УдалитьФайлы|КопироватьФайл|ПереместитьФайл|СоздатьКаталог"
    r"|Новый\s+ЗаписьТекста|Новый\s+ЗаписьXML|ЗаписатьДвоичныеДанные"
    r"|КаталогВременныхФайлов|ПолучитьИмяВременногоФайла",
    re.IGNORECASE,
)


def enabled() -> bool:
    """Локальный раннер включается ТОЛЬКО явно — вендорское умолчание не трогаем.

    Переменная своя (PRISM_ONEC_RUNNER), НЕ вендорская PRISM_RUNNER: ту занимает
    OneScript-раннер категории A, и флаг --runner ПЕРЕЗАПИСЫВАЕТ её (cli.py:109) —
    на этом 19.08.2026 скоринг молча ушёл в docker-ветку.
    """
    return os.environ.get("PRISM_ONEC_RUNNER", "").strip().lower() == "local"


def list_platforms() -> list[Path]:
    """Установленные версии — те, где реально есть bin/1cv8.exe.

    В Program Files\\1cv8 бывают каталоги версий с одним techsys_5.dll внутри —
    выбор «по самой свежей папке» находит несуществующую платформу (грабля 19.08.2026).
    """
    found: list[Path] = []
    for root in PLATFORM_ROOTS:
        if not root.is_dir():
            continue
        for d in root.iterdir():
            if d.is_dir() and d.name[:1].isdigit() and (d / "bin" / "1cv8.exe").exists():
                found.append(d)
    return sorted(found, key=lambda d: [int(x) for x in d.name.split(".") if x.isdigit()])


def find_platform() -> Path | None:
    """Путь к 1cv8.exe: PRISM_ONEC_VERSION либо самая свежая установленная."""
    versions = list_platforms()
    if not versions:
        return None
    want = os.environ.get("PRISM_ONEC_VERSION", "").strip()
    if want:
        picked = [d for d in versions if d.name == want]
        if not picked:
            return None
        return picked[0] / "bin" / "1cv8.exe"
    return versions[-1] / "bin" / "1cv8.exe"


def available() -> bool:
    return enabled() and find_platform() is not None


def unavailable_reason() -> str:
    want = os.environ.get("PRISM_ONEC_VERSION", "").strip()
    if want:
        have = [d.name for d in list_platforms()]
        return f"PRISM_ONEC_VERSION={want} не установлена; есть: {have} — категория B пропущена"
    return f"платформа 1С не найдена в {[str(r) for r in PLATFORM_ROOTS]} — категория B пропущена"


def _decode(raw: bytes) -> str:
    """/Out-лог платформы приезжает в utf-8-sig, utf-16 или cp1251 — пробуем по очереди."""
    for enc in ("utf-8-sig", "utf-16", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _step(exe: Path, args: list[str], log: Path, timeout: int = STEP_TIMEOUT_S) -> tuple[bool, str]:
    """Один вызов платформы. Вердикт — по коду возврата И по /Out-логу:
    конфигуратор умеет вернуть 0 и написать ошибку в лог. (ok, текст лога)."""
    log.unlink(missing_ok=True)
    try:
        proc = subprocess.run(  # noqa: S603 — исполняем найденный 1cv8.exe, не ввод модели
            [
                str(exe),
                *args,
                "/Out",
                str(log),
                "/DisableStartupDialogs",
                "/DisableStartupMessages",
            ],
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"таймаут {timeout} с"
    text = _decode(log.read_bytes()) if log.exists() else ""
    ok = proc.returncode == 0 and "шибка" not in text  # Ошибка/ошибка одним поиском
    return ok, text.strip()[:600] or f"код возврата {proc.returncode}"


_empty_cfg_lock = threading.Lock()


def _empty_cfg_cache(exe: Path) -> Path | None:
    """Выгрузка пустой конфигурации — общий кэш на машину, отдельный на версию
    платформы (work/_onec/empty-cfg-host-<версия>): дампы разных версий не смешиваем."""
    from harness.loaders import PRISM

    ver = exe.parent.parent.name
    cache_root = PRISM / "work" / "_onec"
    cache = cache_root / f"empty-cfg-host-{ver}"
    if (cache / "Configuration.xml").exists():
        return cache
    with _empty_cfg_lock:
        if (cache / "Configuration.xml").exists():
            return cache
        cache_root.mkdir(parents=True, exist_ok=True)
        ib = cache_root / f"ib0-host-{ver}"
        if ib.exists():
            shutil.rmtree(ib)
        ib.mkdir(parents=True)
        ok, detail = _step(
            exe, ["CREATEINFOBASE", f"File={ib};Locale=ru_RU;"], cache_root / "create0.log"
        )
        if not ok:
            return None
        cache.mkdir(parents=True, exist_ok=True)
        ok, detail = _step(
            exe,
            ["DESIGNER", "/IBConnectionString", f"File={ib};", "/DumpConfigToFiles", str(cache)],
            cache_root / "dump0.log",
        )
        if not ok or not (cache / "Configuration.xml").exists():
            return None
        return cache


def run_candidate(
    candidate_code: str, task_dir: Path, work_dir: Path, entry_patterns: list[str]
) -> OneCRunResult:
    """Полный прогон одного кандидата B на локальной платформе."""
    from .assemble import assemble_run_config

    entry = detect_entry_point(candidate_code, entry_patterns)
    if entry is None:
        return OneCRunResult(
            status="no_entry", infra_detail="в коде кандидата не найдено ни одной функции"
        )

    # предфильтр безопасности — ДО любой сборки и исполнения
    hits = sorted({m.group(0) for m in _DANGEROUS_RE.finditer(candidate_code)})
    if hits:
        return OneCRunResult(
            status="no_result",
            entry_point=entry,
            infra_detail=f"предфильтр безопасности: {', '.join(hits)[:200]} — не запускаем, не измерено",
        )

    exe = find_platform()
    if exe is None:
        return OneCRunResult(status="infra_error", infra_detail=unavailable_reason())

    work_dir.mkdir(parents=True, exist_ok=True)

    # 1) пустая конфа-базис из общего кэша (выгружается платформой один раз на версию)
    empty_cfg = work_dir / "empty-cfg"
    if not (empty_cfg / "Configuration.xml").exists():
        cache = _empty_cfg_cache(exe)
        if cache is None:
            return OneCRunResult(
                status="infra_error",
                entry_point=entry,
                infra_detail="не удалось выгрузить пустую конфигурацию (кэш)",
            )
        shutil.copytree(cache, empty_cfg, dirs_exist_ok=True)

    # 2) сборка прогонной конфы (чистый Python, тот же код, что у docker-ветки);
    #    result.txt пишет обработчик триггера — путь хостовый, внутри work_dir
    result_file = work_dir / "result.txt"
    result_file.unlink(missing_ok=True)
    assemble_run_config(
        task_dir,
        candidate_code,
        entry,
        empty_cfg,
        work_dir / "run-cfg",
        result_path=str(result_file),
    )

    # 3) база + компиляция (S) + исполнение (M/P) — последовательные шаги на хосте.
    #    Как у вендора: UpdateDBCfg и CheckModules идут после успешного load
    #    БЕЗУСЛОВНО (ошибки кандидата должны всплыть, даже если UpdateDBCfg
    #    споткнулся), ENTERPRISE — только при чистой компиляции кандидата.
    ib = work_dir / "ib"
    if ib.exists():
        shutil.rmtree(ib)
    ib.mkdir(parents=True)
    conn = f"File={ib};"

    ok, detail = _step(exe, ["CREATEINFOBASE", f"{conn}Locale=ru_RU;"], work_dir / "create.log")
    if not ok:
        return OneCRunResult(
            status="infra_error", entry_point=entry, infra_detail=f"CREATEINFOBASE: {detail[:200]}"
        )

    load_ok, load_detail = _step(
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
    timed_out = False
    if load_ok:
        _step(exe, ["DESIGNER", "/IBConnectionString", conn, "/UpdateDBCfg"], work_dir / "upd.log")
        _step(
            exe,
            ["DESIGNER", "/IBConnectionString", conn, "/CheckModules", "-Server"],
            work_dir / "check.log",
        )
        # ось S — ошибки компиляции модуля кандидата (компилятор 1С, не статика)
        lines, errors = _parse_compile_log(_read(work_dir / "check.log"))
        if lines:  # не компилируется → вина кандидата, ENTERPRISE не запускаем
            return OneCRunResult(
                status="candidate_error",
                entry_point=entry,
                compile_error_lines=lines,
                compile_errors=errors[:5],
                log="; ".join(errors[:3])[:500],
                infra_detail="модуль кандидата не компилируется",
            )
        try:
            subprocess.run(  # noqa: S603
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
                capture_output=True,
                timeout=ENTERPRISE_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            timed_out = True

    # компилируется → M/P из result.txt (формат и разбор — вендорские)
    if result_file.exists():
        return parse_result(result_file.read_text(encoding="utf-8-sig", errors="replace"), entry)

    if timed_out:
        detail = "таймаут прогона ENTERPRISE"
    elif not load_ok:
        detail = f"LoadConfigFromFiles: {load_detail[:200]}"
    else:
        detail = "result.txt не создан"
    return OneCRunResult(status="no_result", entry_point=entry, infra_detail=detail)
