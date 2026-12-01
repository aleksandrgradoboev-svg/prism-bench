"""Тесты локального раннера категории B (наша правка, PRISM_ONEC_RUNNER=local) — без 1С.

Закрепляют три вещи, найденные живьём 01.12.2026 на учебной платформе в Windows-контейнере:
  * учебная платформа лежит в 1cv8t\\<версия>\\bin\\1cv8t.exe — раннер обязан её видеть;
  * лог без кириллицы = платформа без русских ресурсов: разбор осей S/P по нему
    молча слепнет, поэтому шаг считается проваленным с внятной причиной;
  * таймаут шага отдаёт в диагностику тексты окон процесса (там модальная ошибка).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.execute.onec import local_runner as lr


def _install(root: Path, version: str, exe_name: str) -> Path:
    exe = root / version / "bin" / exe_name
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    return exe


@pytest.fixture
def roots(tmp_path, monkeypatch):
    full, training = tmp_path / "1cv8", tmp_path / "1cv8t"
    monkeypatch.setattr(lr, "PLATFORM_ROOTS", ((full, "1cv8.exe"), (training, "1cv8t.exe")))
    monkeypatch.delenv("PRISM_ONEC_VERSION", raising=False)
    return full, training


# ── поиск платформы ───────────────────────────────────────────────────────────


def test_training_platform_found(roots):
    _, training = roots
    exe = _install(training, "8.5.4.2072", "1cv8t.exe")
    assert lr.find_platform() == exe
    assert lr.list_platforms() == [exe.parent.parent]


def test_newest_version_wins_across_full_and_training(roots):
    full, training = roots
    _install(full, "8.3.27.1508", "1cv8.exe")
    newest = _install(training, "8.5.4.2072", "1cv8t.exe")
    assert lr.find_platform() == newest


def test_version_dir_without_exe_ignored(roots):
    """Грабля 19.08.2026: каталог версии с одним techsys внутри — не платформа."""
    full, training = roots
    (training / "9.9.9.9" / "bin").mkdir(parents=True)
    real = _install(full, "8.3.27.1508", "1cv8.exe")
    assert lr.find_platform() == real


def test_pinned_version(roots, monkeypatch):
    full, training = roots
    pinned = _install(full, "8.3.27.1508", "1cv8.exe")
    _install(training, "8.5.4.2072", "1cv8t.exe")
    monkeypatch.setenv("PRISM_ONEC_VERSION", "8.3.27.1508")
    assert lr.find_platform() == pinned
    monkeypatch.setenv("PRISM_ONEC_VERSION", "1.0.0.0")
    assert lr.find_platform() is None


# ── вердикт шага ──────────────────────────────────────────────────────────────


def _fake_run(monkeypatch, log_text: str | None, code: int | None = 0, windows: str = ""):
    def run(cmd, timeout):
        log = Path(cmd[cmd.index("/Out") + 1])
        if log_text is not None:
            log.write_text(log_text, encoding="utf-8-sig")
        return code, windows

    monkeypatch.setattr(lr, "_run", run)


def test_russian_success(tmp_path, monkeypatch):
    _fake_run(monkeypatch, "Синтаксических ошибок не обнаружено!")
    ok, detail = lr._step(Path("1cv8t.exe"), ["DESIGNER"], tmp_path / "l.log")
    assert ok and "Синтаксических" in detail


def test_russian_error_in_log_fails_despite_code_zero(tmp_path, monkeypatch):
    _fake_run(monkeypatch, "Ошибка загрузки конфигурации")
    ok, _ = lr._step(Path("1cv8t.exe"), ["DESIGNER"], tmp_path / "l.log")
    assert not ok


def test_english_log_is_infra_failure(tmp_path, monkeypatch):
    """Реальный лог учебной платформы без *_ru.res (01.12.2026) — не «ошибок нет»."""
    _fake_run(monkeypatch, "No syntax errors found!")
    ok, detail = lr._step(Path("1cv8t.exe"), ["DESIGNER"], tmp_path / "l.log")
    assert not ok and detail.startswith(lr.NOT_RUSSIAN)


def test_timeout_reports_window_texts(tmp_path, monkeypatch):
    msg = "Ошибка загрузки компоненты frame: 126(0x0000007E)"
    _fake_run(monkeypatch, None, code=None, windows=f"1С:Предприятие | {msg}")
    ok, detail = lr._step(Path("1cv8t.exe"), ["CREATEINFOBASE"], tmp_path / "l.log", timeout=5)
    assert not ok and "таймаут 5 с" in detail and msg in detail


def test_run_timeout_kills_process():
    """Настоящий процесс: потолок времени срабатывает, процесс не остаётся висеть."""
    import sys

    code, _ = lr._run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1)
    assert code is None


# ── ось O техжурналом (local_perf) — только в контейнере ─────────────────────

from harness.execute.onec import local_perf as lp  # noqa: E402


def test_techlog_only_with_explicit_flag(monkeypatch):
    monkeypatch.delenv("PRISM_ONEC_TECHLOG", raising=False)
    assert not lp.techlog_allowed()
    monkeypatch.setenv("PRISM_ONEC_TECHLOG", "1")
    assert lp.techlog_allowed()


def test_host_measure_refuses_without_flag(tmp_path, monkeypatch):
    """На хосте logcfg задел бы все процессы 1С машины — замер не начинается вовсе."""
    monkeypatch.delenv("PRISM_ONEC_TECHLOG", raising=False)
    r = lp.measure_db_ops_local("Функция Ф() КонецФункции", tmp_path, {}, 10, tmp_path, ["Ф"])
    assert not r.ok and "PRISM_ONEC_TECHLOG" in r.note
    assert not any(tmp_path.iterdir())  # ничего не собрано и не запущено


def test_logcfg_points_to_windows_techlog(tmp_path):
    cfg = lp._logcfg_for(tmp_path / "techlog")
    assert f'location="{tmp_path / "techlog"}"' in cfg
    assert "/work/techlog" not in cfg


def test_foreign_process_logs_removed(tmp_path):
    """Пока logcfg лежит, журналят все процессы контейнера — счёт только у сеанса замера."""
    for name in ("1cv8t_100", "1cv8t_200", "1cv8t_1000"):
        (tmp_path / name).mkdir()
    lp._keep_only_process(tmp_path, 100)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["1cv8t_100"]


def test_o_axis_on_host_is_not_measured(monkeypatch):
    from harness.score.optimization_b_exec import score_o_b_exec

    monkeypatch.setenv("PRISM_ONEC_RUNNER", "local")
    monkeypatch.delenv("PRISM_ONEC_TECHLOG", raising=False)
    r = score_o_b_exec("", Path("."), {"sizes": [1, 2]}, None, Path("."), [])
    assert r.score is None and "PRISM_ONEC_TECHLOG" in r.note
