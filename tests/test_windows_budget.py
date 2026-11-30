"""НАША правка: бюджет процессорного времени под Windows (Job Object) — harness/execute/runner.py.

Семантика та же, что у вендора на POSIX: исчерпан бюджет CPU — вина кода (`cpu_exhausted`),
сработал сторож по часам — окружение, «не измерено» (`timed_out`). Отличается механизм: лимит
ставит Job Object, вердикт — по учёту времени задания (`cpu_s`), а не по факту снятия
(Windows снимает с запаздыванием в секунды).
"""

from __future__ import annotations

import os
import subprocess

import pytest

from harness.execute import runner
from harness.execute.runner import OSCRIPT, WALL_FACTOR, LocalRunner, _with_cpu_flag

windows_only = pytest.mark.skipif(os.name == "posix", reason="ветка Windows")
requires_local_oscript = pytest.mark.skipif(not OSCRIPT.exists(), reason="нет локального oscript")


def _done(rc: int = 0, cpu_s: float | None = None) -> subprocess.CompletedProcess:
    p = subprocess.CompletedProcess(["oscript"], rc, stdout=b"", stderr=b"")
    if cpu_s is not None:
        p.cpu_s = cpu_s
    return p


def test_job_accounting_decides_exhaustion_strictly():
    """«Исчерпал» = учтённое CPU ≥ бюджета; уложившийся в бюджет не помечается (без допуска)."""
    assert _with_cpu_flag(_done(cpu_s=15.0), cpu_limit=15).cpu_exhausted is True
    assert _with_cpu_flag(_done(cpu_s=19.3), cpu_limit=15).cpu_exhausted is True
    assert _with_cpu_flag(_done(cpu_s=14.3), cpu_limit=15).cpu_exhausted is False
    # без учёта (POSIX, docker) — решает код возврата, как у вендора
    assert _with_cpu_flag(_done(rc=0), cpu_limit=15).cpu_exhausted is False
    assert _with_cpu_flag(_done(rc=152), cpu_limit=15).cpu_exhausted is True


@pytest.mark.parametrize(
    "encoding",
    [
        "utf-8",
        # эвристика OEM — только Windows; на POSIX вывод строго UTF-8, как text=True у вендора
        pytest.param("cp866", marks=windows_only),
    ],
)
def test_output_bytes_are_decoded_not_mojibaked(encoding):
    """Вывод приходит байтами: OneScript в консоли Windows пишет в OEM-кодировке (cp866)."""
    raw = "Привет".encode(encoding)
    p = subprocess.CompletedProcess(["oscript"], 0, stdout=raw, stderr=b"")
    assert _with_cpu_flag(p).stdout == "Привет"


@windows_only
def test_windows_spawn_gets_cpu_budget_not_wall_time(monkeypatch, tmp_path):
    """LocalRunner на Windows передаёт в Job Object бюджет CPU, сторож по часам — ×WALL_FACTOR."""
    seen: dict = {}

    def fake(cmd, cpu_seconds):
        seen["cpu"] = cpu_seconds
        return _done()

    monkeypatch.setattr(runner, "_spawn_windows", fake)
    script = tmp_path / "c.os"
    script.write_text("Функция Ф() КонецФункции", encoding="utf-8")
    LocalRunner().run_os(script, timeout=11)
    assert seen["cpu"] == 11 and WALL_FACTOR >= 3


@windows_only
@requires_local_oscript
@pytest.mark.slow
def test_windows_real_idle_wait_is_a_stall_not_exhaustion(tmp_path):
    """Живой OneScript: ожидание без счёта упирается в сторож по часам → «не измерено»."""
    script = tmp_path / "sleep.os"
    script.write_text("Приостановить(20000);", encoding="utf-8")
    res = LocalRunner().run_os(script, timeout=1)  # сторож = 1 × WALL_FACTOR с
    assert res.timed_out and not res.cpu_exhausted


@windows_only
@requires_local_oscript
@pytest.mark.slow
def test_windows_real_normal_script_is_untouched(tmp_path):
    """Живой OneScript: обычный скрипт отрабатывает под заданием без помех и с выводом."""
    script = tmp_path / "ok.os"
    script.write_text('Сообщить("PRISM_OK");', encoding="utf-8")
    res = LocalRunner().run_os(script, timeout=5)
    assert res.rc == 0 and "PRISM_OK" in res.stdout and not res.cpu_exhausted


def test_docker_user_args_only_where_getuid_exists(monkeypatch):
    """docker run --user uid:gid — только на хосте с getuid; на Windows-хосте флага нет, а не падение."""
    from harness.execute.runner import docker_user_args

    monkeypatch.delattr(os, "getuid", raising=False)
    assert docker_user_args() == []
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 1000, raising=False)
    assert docker_user_args() == ["--user", "1000:1000"]


def test_docker_runner_decodes_container_output_as_utf8(monkeypatch, tmp_path):
    """Вывод Linux-контейнера — UTF-8: text=True без кодировки сломал бы кириллицу на Windows-хосте."""
    seen: dict = {}

    def fake(cmd, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 0, stdout="PRISM_OK", stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    script = tmp_path / "c.os"
    script.write_text("Функция Ф() КонецФункции", encoding="utf-8")
    runner.DockerRunner().run_os(script)
    assert seen.get("encoding") == "utf-8" and seen.get("errors") == "replace"
