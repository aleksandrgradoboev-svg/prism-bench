"""Общие предпосылки для всех тестов.

Главная — изоляция кэша замеров. Кэш хранит сырьё прогонов песочницы, и тест с подменённым
`subprocess` записал бы туда выдуманный ответ, который потом подставился бы в НАСТОЯЩИЙ
пересчёт. Поймано на живом примере: тест сохранил «код 152» и следующий тест получил его
вместо своего замера. Поэтому каждый тест работает со своим пустым кэшем.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from harness.execute import measure_cache


@pytest.fixture(autouse=True)
def isolated_measure_cache(tmp_path_factory, monkeypatch):
    monkeypatch.setattr(measure_cache, "CACHE_DIR", tmp_path_factory.mktemp("measure_cache"))


_REAL_RUN = subprocess.run


@pytest.fixture(autouse=True)
def windows_spawn_honours_patched_run(monkeypatch):
    """НАША правка: на Windows кандидат запускается через Job Object (runner._spawn_windows), а не
    через subprocess.run. Тесты вендора подменяют subprocess.run — чтобы они проверяли ту же
    логику и на Windows, при ПОДМЕНЁННОМ run Windows-ветка идёт через него (с тем же сторожем по
    часам). Неподменённый run — настоящий Job Object: живые тесты меряют настоящий бюджет CPU.
    """
    if os.name == "posix":
        return
    from harness.execute import runner

    real = runner._spawn_windows

    def route(cmd, cpu_seconds):
        if subprocess.run is not _REAL_RUN:
            return subprocess.run(  # noqa: S603 — это подменённый тестом run, cmd из самого теста
                cmd, capture_output=True, timeout=cpu_seconds * runner.WALL_FACTOR
            )
        return real(cmd, cpu_seconds)

    monkeypatch.setattr(runner, "_spawn_windows", route)
