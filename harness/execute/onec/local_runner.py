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
в ней реально лежит исполняемый файл. Версия НЕ зашита: PRISM_ONEC_VERSION либо
самая свежая из установленных. С 01.12.2026 видит и УЧЕБНУЮ платформу: она ставится
в 1cv8t\\<версия>\\bin\\1cv8t.exe (32-битная, обычно Program Files (x86)) — на ней
работает образ docker/onec-training.windows.Dockerfile.

Две ловушки Windows-клиента в пакетном режиме, обе проверены живьём 01.12.2026:
  * ошибка платформы показывается MODAL-окном; в контейнере (и в службе) оно
    невидимо, нажать некому — процесс висит до таймаута без строчки в /Out-логе.
    Поэтому при таймауте снимаем тексты окон процесса в диагностику: там причина.
  * без русских ресурсов интерфейса (*_ru.res) платформа пишет по-английски, и
    разбор осей S/P (шаблон «{ОбщийМодуль.КодКандидата.Модуль(…)}», маркеры
    metrics/error_taxonomy.yaml) молча перестаёт срабатывать. Лог без единой
    кириллической буквы — инфраструктурная ошибка, а не «ошибок нет».
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from harness.execute.sandbox import candidate_env

from .runner import (
    STEP_TIMEOUT_S,
    OneCRunResult,
    _parse_compile_log,
    _read,
    detect_entry_point,
    parse_result,
)

# (корень установки, имя исполняемого файла): обычная платформа и учебная
PLATFORM_ROOTS = (
    (Path(r"C:\Program Files\1cv8"), "1cv8.exe"),
    (Path(r"C:\Program Files (x86)\1cv8"), "1cv8.exe"),
    (Path(r"C:\Program Files\1cv8t"), "1cv8t.exe"),
    (Path(r"C:\Program Files (x86)\1cv8t"), "1cv8t.exe"),
)
ENTERPRISE_TIMEOUT_S = 90  # как у вендора: чужой дефект не должен висеть
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
NOT_RUSSIAN = (
    "интерфейс платформы не русский (нет ресурсов *_ru.res) — разбор осей S/P "
    "по такому логу невозможен; поставь платформу с русским языком интерфейса"
)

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


def _platform_exes() -> list[Path]:
    """Исполняемые файлы установленных версий, по возрастанию версии.

    Версия годна, только если в её bin реально лежит exe: в Program Files\\1cv8 бывают
    каталоги версий с одним techsys_5.dll внутри — выбор «по самой свежей папке» находит
    несуществующую платформу (грабля 19.08.2026). Сортировка устойчивая: при равных
    номерах версий учебная (её корни в PLATFORM_ROOTS позже) окажется последней.
    """
    found: list[Path] = []
    for root, exe_name in PLATFORM_ROOTS:
        if not root.is_dir():
            continue
        for d in root.iterdir():
            exe = d / "bin" / exe_name
            if d.is_dir() and d.name[:1].isdigit() and exe.exists():
                found.append(exe)
    return sorted(
        found, key=lambda e: [int(x) for x in e.parent.parent.name.split(".") if x.isdigit()]
    )


def list_platforms() -> list[Path]:
    """Каталоги установленных версий (…\\<версия>) — для сообщений и выбора по имени."""
    return [e.parent.parent for e in _platform_exes()]


def find_platform() -> Path | None:
    """Путь к 1cv8.exe / 1cv8t.exe: PRISM_ONEC_VERSION либо самая свежая установленная."""
    exes = _platform_exes()
    if not exes:
        return None
    want = os.environ.get("PRISM_ONEC_VERSION", "").strip()
    if want:
        picked = [e for e in exes if e.parent.parent.name == want]
        return picked[0] if picked else None
    return exes[-1]


def available() -> bool:
    return enabled() and find_platform() is not None


def unavailable_reason() -> str:
    want = os.environ.get("PRISM_ONEC_VERSION", "").strip()
    if want:
        have = [d.name for d in list_platforms()]
        return f"PRISM_ONEC_VERSION={want} не установлена; есть: {have} — категория B пропущена"
    return (
        f"платформа 1С не найдена в {[str(r) for r, _ in PLATFORM_ROOTS]} — категория B пропущена"
    )


def _decode(raw: bytes) -> str:
    """/Out-лог платформы приезжает в utf-8-sig, utf-16 или cp1251 — пробуем по очереди."""
    for enc in ("utf-8-sig", "utf-16", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _window_texts(pid: int) -> list[str]:
    """Тексты окон процесса (заголовки и надписи диалогов) — причина зависания.

    Только Windows и только диагностика: любой сбой даёт пустой список, прогон
    от этого не падает. Невидимые окна тоже берём — в контейнере видимых нет.
    """
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        texts: list[str] = []

        def text_of(h: int) -> None:
            buf = ctypes.create_unicode_buffer(1024)
            if user32.GetWindowTextW(h, buf, 1024) and buf.value.strip():
                texts.append(buf.value.strip())

        @proc_t
        def on_child(h, _l):
            text_of(h)
            return True

        @proc_t
        def on_top(h, _l):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(h, ctypes.byref(owner))
            if owner.value == pid:
                text_of(h)
                user32.EnumChildWindows(h, on_child, 0)
            return True

        user32.EnumWindows(on_top, 0)
        return texts
    except Exception:  # noqa: BLE001 — диагностика не роняет прогон
        return []


def _run(
    cmd: list[str], timeout: int, *, stop_when: Callable[[], bool] | None = None
) -> tuple[int | None, str]:
    """Запуск платформы с потолком времени. (код возврата | None при таймауте, окна).

    При таймауте ДО убийства процесса снимаем тексты его окон: модальная ошибка
    платформы в неинтерактивной сессии — единственное место, где написана причина.
    """
    proc = subprocess.Popen(  # noqa: S603
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=candidate_env(),  # ENTERPRISE исполняет код кандидата — секреты харнесса ему не видны
    )
    try:
        if stop_when is None:
            return proc.wait(timeout=timeout), ""
        deadline = time.monotonic() + timeout
        while True:
            if stop_when():
                return 0, ""
            code = proc.poll()
            if code is not None:
                return code, ""
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                proc.wait(timeout=min(0.2, remaining))
            except subprocess.TimeoutExpired:
                pass
    except subprocess.TimeoutExpired:
        windows = " | ".join(_window_texts(proc.pid))
        return None, windows
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def _step(exe: Path, args: list[str], log: Path, timeout: int = STEP_TIMEOUT_S) -> tuple[bool, str]:
    """Один вызов платформы. Вердикт — по коду возврата И по /Out-логу:
    конфигуратор умеет вернуть 0 и написать ошибку в лог. (ok, текст лога)."""
    log.unlink(missing_ok=True)
    code, windows = _run(
        [
            str(exe),  # исполняем найденный 1cv8(t).exe, не ввод модели
            *args,
            "/Out",
            str(log),
            "/DisableStartupDialogs",
            "/DisableStartupMessages",
        ],
        timeout,
    )
    if code is None:
        return False, f"таймаут {timeout} с" + (
            f"; окна процесса: {windows[:400]}" if windows else ""
        )
    text = _decode(log.read_bytes()) if log.exists() else ""
    if text.strip() and not _CYRILLIC_RE.search(text):
        return False, f"{NOT_RUSSIAN}; лог: {text.strip()[:200]}"
    ok = code == 0 and "шибка" not in text  # Ошибка/ошибка одним поиском
    return ok, text.strip()[:600] or f"код возврата {code}"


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
    windows = ""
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
        code, windows = _run(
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
            ENTERPRISE_TIMEOUT_S,
        )
        timed_out = code is None

    # компилируется → M/P из result.txt (формат и разбор — вендорские)
    if result_file.exists():
        return parse_result(result_file.read_text(encoding="utf-8-sig", errors="replace"), entry)

    if timed_out:
        detail = "таймаут прогона ENTERPRISE" + (
            f"; окна процесса: {windows[:300]}" if windows else ""
        )
    elif not load_ok:
        detail = f"LoadConfigFromFiles: {load_detail[:200]}"
    else:
        detail = "result.txt не создан"
    return OneCRunResult(status="no_result", entry_point=entry, infra_detail=detail)
