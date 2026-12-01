"""Режимы исполнения кода кандидатов: local | docker.

Режим — ИНФРАСТРУКТУРА, не идентичность результата: баллы не зависят от способа
запуска (тот же OneScript), поэтому режим не входит в «версия × издание × конфиг»
и не живёт в editions/. Выбор — env PRISM_RUNNER (docker по умолчанию) или явно.

  docker — образ prism-onescript (docker/onescript.Dockerfile): без сети,
           лимиты CPU/память, код смонтирован read-only. ДЕФОЛТ: код LLM
           недоверенный, у OneScript есть доступ к ФС/сети — гоняем в песочнице.
  local  — oscript из tools/ прямо на хосте. Быстро; для своей разработки
           (явно: --runner local или PRISM_RUNNER=local).

Скореры не знают о режимах — зовут runner.run_os(file) и получают результат.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

from pydantic import BaseModel

from harness.execute import measure_cache
from harness.execute.sandbox import candidate_env, refuse_onescript
from harness.loaders import PRISM

# НАША ПРАВКА (13.08.2026): на Windows исполняемый файл называется oscript.exe.
# В upstream путь зашит по-линуксовому и local-раннер на Windows не находит движок.
OSCRIPT = PRISM / "tools" / "onescript" / "bin" / ("oscript.exe" if os.name == "nt" else "oscript")
DOCKER_IMAGE = "prism-onescript:2.0.1"
TIMEOUT_S = 15  # бюджет ПРОЦЕССОРНОГО времени (см. cpu_limit_s протокола)
# Сторож по настенным часам: во столько раз больше процессорного бюджета. Нужен только против
# зависаний (процесс, который ничего не считает, процессорное время не тратит). Его срабатывание
# означает «не измерено», а не «медленно»: под нагрузкой настенное время растягивается, и делать из
# него вердикт значит ставить балл в зависимость от того, чем ещё занята машина.
WALL_FACTOR = 5
# Среда .NET игнорирует мягкий сигнал об исчерпании процессорного времени и умирает лишь на
# жёстком лимите. Поэтому оболочку в контейнере НЕ заменяем через exec: она переживает дочерний
# процесс и сообщает отличимый код 152 вместо общего «убит» (137), который не отличить от
# нехватки памяти. Проверено: три прогона подряд дают 152, обычный скрипт по-прежнему даёт 0.
SIGXCPU_RC = 152  # 128 + 24: дочерний процесс исчерпал процессорный бюджет

# Лимиты docker-песочницы
SANDBOX_OPTS = ["--network=none", "--memory=256m", "--cpus=1", "--pids-limit=128"]


# НАША ПРАВКА (14.08.2026): oscript на Windows пишет вывод СМЕШАННО — обычный вывод
# (Сообщить) в UTF-8, а сообщения компилятора и рантайма в OEM-кодировке консоли (cp866).
# С text=True subprocess декодирует всё одной кодировкой и на сообщении об ошибке падает
# UnicodeDecodeError внутри потока-читателя: процесс завершается с rc=0/1, а stdout
# приходит None. Симптом — ValidationError pydantic «stdout: Input should be a valid
# string», и только на тех кандидатах, чей код не скомпилировался.
# Поэтому читаем БАЙТЫ и декодируем сами, с откатом. Маркеры PRISM_PASS/FAIL/ERR —
# латиница, они переживают любой откат, так что на баллы правка не влияет.
# Кандидат в upstream. ЗАТРЁТСЯ ПРИ git pull — восстановить.
def _decode(raw: bytes | None) -> str:
    if not raw:
        return ""
    if os.name == "posix":  # НАША правка: на POSIX вывод — UTF-8, как text=True у вендора
        return raw.decode("utf-8", errors="replace")
    for enc in ("utf-8", "cp866", "cp1251"):  # Windows: OneScript в консоли пишет в OEM (cp866)
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


class ExecResult(BaseModel):
    """Итог запуска .os-файла."""

    stdout: str = ""
    stderr: str = ""
    rc: int | None = None  # None = таймаут
    timed_out: bool = False  # сторож по НАСТЕННЫМ часам: сбой окружения, «не измерено»
    cpu_exhausted: bool = False  # исчерпан бюджет ПРОЦЕССОРНОГО времени: свойство кода, не машины
    # НАША правка: предфильтр безопасности локального раннера отказался исполнять (harness/execute/
    # sandbox.py). Идёт вместе с timed_out=True — для осей это «не измерено», не ноль.
    refused: str = ""


def _cpu_limiter(cpu_seconds: int):
    """Ограничить ПРОЦЕССОРНОЕ время дочернего процесса.

    Мягкий лимит ниже жёсткого даёт отличимый код возврата 152 вместо общего «убит»: так
    «кандидат исчерпал бюджет» не путается с нехваткой памяти или падением окружения.
    """

    def apply() -> None:  # pragma: no cover — исполняется в дочернем процессе
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 10))

    return apply


def _spawn(cmd: list[str], timeout: int):
    """Запустить кандидата под бюджетом: ПРОЦЕССОРНОЕ время `timeout` + сторож по часам ×WALL_FACTOR.

    НАША правка — единая точка запуска на обеих платформах (семантика вендора одна):
    - POSIX — как у вендора: `subprocess.run` + `_cpu_limiter` в дочернем процессе;
    - Windows — `preexec_fn` и `resource` там нет, лимит CPU ставит Job Object (`_spawn_windows`).
    Возвращает CompletedProcess (вывод байтами); сторож по часам — `subprocess.TimeoutExpired`.
    """
    if os.name == "posix":
        return subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout * WALL_FACTOR,
            preexec_fn=_cpu_limiter(timeout),
            env=candidate_env(),  # НАША правка: секреты харнесса кандидату не наследуются
        )
    return _spawn_windows(cmd, timeout)


def _spawn_windows(cmd: list[str], cpu_seconds: int):  # pragma: no cover — только Windows
    """Windows: процесс в Job Object с лимитом пользовательского CPU-времени (НАША правка).

    `JOB_OBJECT_LIMIT_PROCESS_TIME` — система сама завершает процесс, исчерпавший лимит
    (замер 30.11.2026: код 0xC0000044, STATUS_QUOTA_EXCEEDED; снимает с запаздыванием в секунды).
    Вердикт «исчерпан» выносится не по коду возврата и не по факту снятия, а по учёту времени
    задания (`QueryInformationJobObject`, user + kernel) — атрибут `cpu_s` результата.
    Допущение: процесс попадает в задание сразу после старта, а не приостановленным (это
    потребовало бы недокументированного NtResumeProcess). Доли секунды до привязки в учёт не
    входят, а дочерний процесс, порождённый в эти доли, ушёл бы из-под задания — OneScript
    дочерних процессов при старте не порождает. `KILL_ON_JOB_CLOSE` — не переживёт харнесс.
    """
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    k32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    k32.QueryInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
    )
    k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)

    class _Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class _Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _Basic),
            ("IoInfo", _Io),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _Accounting(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64),
            ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64),
            ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)

    # Задание недоступно (харнесс сам в задании без права вложения — контейнер, CI) — прогон
    # НЕ падает: остаётся сторож по часам, а результат помечен cpu_budget_enforced=False.
    job = k32.CreateJobObjectW(None, None)
    enforced, why = bool(job), "CreateJobObjectW"
    try:
        if enforced:
            info = _Extended()
            info.BasicLimitInformation.PerProcessUserTimeLimit = int(cpu_seconds * 10_000_000)
            info.BasicLimitInformation.LimitFlags = 0x2 | 0x2000  # PROCESS_TIME | KILL_ON_JOB_CLOSE
            enforced = bool(
                k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            )
            why = "SetInformationJobObject"
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=candidate_env()
        )
        if enforced:
            # дескриптор по pid, а не приватный Popen._handle: SET_QUOTA | TERMINATE | QUERY_LIMITED
            handle = k32.OpenProcess(0x0100 | 0x0001 | 0x1000, False, proc.pid)
            enforced = bool(handle) and bool(k32.AssignProcessToJobObject(job, handle))
            why = "AssignProcessToJobObject"
            if handle:
                k32.CloseHandle(handle)
        if not enforced:
            _warn_no_cpu_budget(why, ctypes.get_last_error())
        try:
            out, err = proc.communicate(timeout=cpu_seconds * WALL_FACTOR)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        res = subprocess.CompletedProcess(cmd, proc.returncode, stdout=out, stderr=err)
        res.cpu_s = None
        if enforced:
            acc = _Accounting()
            if k32.QueryInformationJobObject(job, 1, ctypes.byref(acc), ctypes.sizeof(acc), None):
                # user + kernel — как RLIMIT_CPU вендора на POSIX (лимит задания — только user,
                # он лишь страховка снятия; вердикт выносит учёт)
                res.cpu_s = (acc.TotalUserTime + acc.TotalKernelTime) / 10_000_000
        res.cpu_budget_enforced = enforced
        return res
    finally:
        if job:
            k32.CloseHandle(job)


_NO_BUDGET_WARNED = False


def _warn_no_cpu_budget(step: str, code: int) -> None:  # pragma: no cover — среда без заданий
    """Один раз за процесс: бюджет CPU не обеспечен, работает только сторож по часам."""
    global _NO_BUDGET_WARNED
    if not _NO_BUDGET_WARNED:
        import warnings

        warnings.warn(
            f"Job Object недоступен ({step}, код {code}): бюджет CPU кандидатов НЕ обеспечен, "
            f"работает только сторож по часам ×{WALL_FACTOR}",
            RuntimeWarning,
            stacklevel=3,
        )
        _NO_BUDGET_WARNED = True


def docker_user_args() -> list[str]:
    """`--user uid:gid` хоста для docker run — только там, где он есть (НАША правка).

    На Windows-хосте `os.getuid` нет (AttributeError до запуска контейнера); там Docker Desktop
    сам отображает права томов, и флаг не нужен.
    """
    if hasattr(os, "getuid") and hasattr(os, "getgid"):
        return ["--user", f"{os.getuid()}:{os.getgid()}"]
    return []


# Вывод Linux-контейнера — UTF-8. text=True без кодировки на Windows-хосте декодировал бы его
# кодовой страницей локали (cp1251) и ломал кириллицу (НАША правка).
_DOCKER_IO = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace"}


def _with_cpu_flag(proc, cpu_limit: int | None = None) -> ExecResult:
    """Результат процесса с признаком «исчерпан процессорный бюджет».

    Вывод приходит байтами (`text=True` снят намеренно — OneScript под Windows пишет не в
    UTF-8), поэтому раскодируется `_decode`; строки пропускаются как есть. На Windows признак
    берётся из учёта Job Object (`cpu_s`, см. `_spawn_windows`).
    """
    # Сравнение СТРОГОЕ, без допуска: Windows снимает процесс по лимиту с запаздыванием
    # (замер 30.11.2026: бюджет 1/2/4 с → снят на 2,7/6,5/6,8 с CPU), учёт же к концу процесса
    # точен. Поэтому «исчерпал» = учтённое время ≥ бюджета; лишние секунды до снятия не в зачёт,
    # а уложившийся в бюджет не может быть помечен.
    used = getattr(proc, "cpu_s", None)
    by_job = cpu_limit is not None and used is not None and used >= cpu_limit
    return ExecResult(
        stdout=_decode(proc.stdout) if isinstance(proc.stdout, bytes) else proc.stdout,
        stderr=_decode(proc.stderr) if isinstance(proc.stderr, bytes) else proc.stderr,
        rc=proc.returncode,
        # docker отдаёт 152 (оболочка сообщила о сигнале), локальный запуск — отрицательный
        # код сигнала: -24 если сигнал дошёл, -9 если среда его пережила до жёсткого лимита
        cpu_exhausted=proc.returncode in (SIGXCPU_RC, -24, -9) or by_job,
    )


def _cache_key(kind: str, script: Path, tag: str, limit: int) -> str | None:
    """Ключ замера: ТЕКСТ скрипта, метка инструмента и БЮДЖЕТ процессорного времени.

    Скрипт собран харнессом из кода кандидата, скрытых тестов и логики сборки, поэтому
    изменение любой из частей меняет текст, а с ним и ключ — кэш инвалидируется сам.
    Бюджет в ключе обязателен: при другом лимите тот же скрипт даёт другой исход
    (уложился или исчерпал), и без него кэш вернул бы ответ от прежнего лимита.
    Не смогли прочитать файл — считаем без кэша (None).
    """
    try:
        text = script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return measure_cache.key(kind, text, tag, str(limit))


def _refused(script: Path) -> str:
    """Предфильтр локального исполнения (sandbox.refuse_onescript) по тексту сценария.

    `-check` (ось S) им не закрыт: разбор и компиляция код не исполняют. Нечитаемый сценарий —
    не отказ: oscript его тоже не исполнит, а вердикт об этом даст сам прогон.
    """
    try:
        return refuse_onescript(script.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return ""


class LocalRunner(BaseModel):
    """oscript на хосте (tools/get-onescript.sh)."""

    name: str = "local"

    @property
    def tag(self) -> str:
        """Метка версии инструмента для ключа кэша: путь и размер бинаря oscript.

        НАША правка: + платформа — бюджет на POSIX (CPU) и Windows (часы) разный по природе
        (`_budget`), и вердикт одной не должен подаваться за вердикт другой при экспорте кэша.
        """
        try:
            return f"local:{os.name}:{OSCRIPT}:{OSCRIPT.stat().st_size}"
        except OSError:
            return f"local:{os.name}:?"

    def available(self) -> bool:
        return OSCRIPT.exists()

    def unavailable_reason(self) -> str:
        return "oscript не установлен — ./tools/get-onescript.sh"

    def run_os(self, script: Path, timeout: int = TIMEOUT_S) -> ExecResult:
        if why := _refused(script):
            return ExecResult(timed_out=True, refused=why)
        k = _cache_key("run_os", script, self.tag, timeout)
        hit = measure_cache.get(k) if k else None
        if hit is not None:
            return ExecResult(**hit)
        try:  # вывод байтами — см. _with_cpu_flag / _decode
            proc = _spawn([str(OSCRIPT), str(script)], timeout)
        except subprocess.TimeoutExpired:
            return ExecResult(timed_out=True)  # сторож по часам: свойство машины, не кэшируем
        res = _with_cpu_flag(proc, timeout)
        if k:
            measure_cache.put(k, res.model_dump())
        return res

    def check_os(self, script: Path, timeout: int = TIMEOUT_S) -> ExecResult:
        """Только разбор и компиляция, без исполнения (`oscript -check`) — вердикт оси S."""
        k = _cache_key("check_os", script, self.tag, timeout)
        hit = measure_cache.get(k) if k else None
        if hit is not None:
            return ExecResult(**hit)
        try:
            proc = _spawn([str(OSCRIPT), "-check", str(script)], timeout)
        except subprocess.TimeoutExpired:
            return ExecResult(timed_out=True)
        res = _with_cpu_flag(proc, timeout)
        if k:
            measure_cache.put(k, res.model_dump())
        return res

    def run_os_codestat(
        self, script: Path, stat_path: Path, timeout: int = TIMEOUT_S
    ) -> ExecResult:
        """Как run_os, но с -codestat: oscript пишет в stat_path счётчик строк (ось O-исп.)."""
        if why := _refused(script):
            return ExecResult(timed_out=True, refused=why)
        k = _cache_key("codestat", script, self.tag, timeout)
        hit = measure_cache.get(k) if k else None
        if hit is not None:  # вместе с выводом восстанавливаем и файл счётчиков
            stat_path.parent.mkdir(parents=True, exist_ok=True)
            stat_path.write_text(hit.pop("_stat", ""), encoding="utf-8")
            return ExecResult(**hit)
        try:
            proc = _spawn([str(OSCRIPT), f"-codestat={stat_path}", str(script)], timeout)
        except subprocess.TimeoutExpired:
            return ExecResult(timed_out=True)
        res = _with_cpu_flag(proc, timeout)
        if k:
            measure_cache.put(k, {**res.model_dump(), "_stat": _read_text(stat_path)})
        return res


class DockerRunner(BaseModel):
    """oscript в песочнице: без сети, лимиты, read-only монтирование кода."""

    name: str = "docker"
    image: str = DOCKER_IMAGE

    @property
    def tag(self) -> str:
        """Метка версии инструмента для ключа кэша: тег образа."""
        return self.image

    def available(self) -> bool:
        try:
            return (
                subprocess.run(
                    ["docker", "image", "inspect", self.image], capture_output=True, timeout=10
                ).returncode
                == 0
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return False

    def unavailable_reason(self) -> str:
        return (
            f"нет docker-образа {self.image} — "
            f"docker build -t {self.image} -f docker/onescript.Dockerfile ."
        )

    def run_os(self, script: Path, timeout: int = TIMEOUT_S) -> ExecResult:
        script = script.resolve()
        k = _cache_key("run_os", script, self.tag, timeout)
        hit = measure_cache.get(k) if k else None
        if hit is not None:
            return ExecResult(**hit)
        container = f"prism-os-{uuid.uuid4().hex[:12]}"
        # --user uid хоста: иначе контейнерный пользователь не прочитает каталоги 0700
        # (например, pytest tmp_path); непривилегированность сохраняется
        cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            container,
            *SANDBOX_OPTS,
            *docker_user_args(),
            "-v",
            f"{script.parent}:/sandbox:ro",
            self.image,
            "sh",
            "-c",
            f"ulimit -S -t {timeout}; ulimit -H -t {timeout + 10}; oscript /sandbox/{script.name}",
        ]
        try:
            proc = subprocess.run(
                cmd, **_DOCKER_IO, timeout=timeout * WALL_FACTOR + 10
            )  # сторож по часам с запасом на старт контейнера
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)
            return ExecResult(timed_out=True)  # сторож по часам — свойство машины, не входа
        res = _with_cpu_flag(proc)
        if k:
            measure_cache.put(k, res.model_dump())
        return res

    def check_os(self, script: Path, timeout: int = TIMEOUT_S) -> ExecResult:
        """Только разбор и компиляция, без исполнения (`oscript -check`) — вердикт оси S."""
        script = script.resolve()
        k = _cache_key("check_os", script, self.tag, timeout)
        hit = measure_cache.get(k) if k else None
        if hit is not None:
            return ExecResult(**hit)
        container = f"prism-os-{uuid.uuid4().hex[:12]}"
        cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            container,
            *SANDBOX_OPTS,
            *docker_user_args(),
            "-v",
            f"{script.parent}:/sandbox:ro",
            self.image,
            "sh",
            "-c",
            f"ulimit -S -t {timeout}; ulimit -H -t {timeout + 10}; "
            f"oscript -check /sandbox/{script.name}",
        ]
        try:
            proc = subprocess.run(cmd, **_DOCKER_IO, timeout=timeout * WALL_FACTOR + 10)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)
            return ExecResult(timed_out=True)
        res = _with_cpu_flag(proc)
        if k:
            measure_cache.put(k, res.model_dump())
        return res

    def run_os_codestat(
        self, script: Path, stat_path: Path, timeout: int = TIMEOUT_S
    ) -> ExecResult:
        """Как run_os, но с -codestat. Код смонтирован ro (/sandbox), отчёт пишется в
        rw-каталог /out — чтобы недоверенный кандидат не писал в каталог с кодом."""
        k = _cache_key("codestat", script, self.tag, timeout)
        hit = measure_cache.get(k) if k else None
        if hit is not None:  # вместе с выводом восстанавливаем и файл счётчиков
            stat_path.parent.mkdir(parents=True, exist_ok=True)
            stat_path.write_text(hit.pop("_stat", ""), encoding="utf-8")
            return ExecResult(**hit)
        script, stat_path = script.resolve(), stat_path.resolve()
        stat_path.parent.mkdir(parents=True, exist_ok=True)
        container = f"prism-os-{uuid.uuid4().hex[:12]}"
        cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            container,
            *SANDBOX_OPTS,
            *docker_user_args(),
            "-v",
            f"{script.parent}:/sandbox:ro",
            "-v",
            f"{stat_path.parent}:/out",
            self.image,
            "sh",
            "-c",
            f"ulimit -S -t {timeout}; ulimit -H -t {timeout + 10}; "
            f"oscript -codestat=/out/{stat_path.name} /sandbox/{script.name}",
        ]
        try:
            proc = subprocess.run(cmd, **_DOCKER_IO, timeout=timeout * WALL_FACTOR + 10)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)
            return ExecResult(timed_out=True)
        res = _with_cpu_flag(proc)
        if k:
            measure_cache.put(k, {**res.model_dump(), "_stat": _read_text(stat_path)})
        return res


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


Runner = LocalRunner | DockerRunner


def get_runner(mode: str | None = None) -> Runner:
    """Фабрика по режиму: аргумент → env PRISM_RUNNER → docker (песочница по умолчанию)."""
    mode = (mode or os.environ.get("PRISM_RUNNER") or "docker").lower()
    if mode == "local":
        return LocalRunner()
    if mode == "docker":
        return DockerRunner()
    raise ValueError(f"неизвестный режим исполнения: {mode!r} (local | docker)")
