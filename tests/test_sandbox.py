"""Защита локального исполнения кода кандидата (harness/execute/sandbox.py) — без oscript и 1С.

Вендорская песочница (одноразовый контейнер без сети) у локальных раннеров отсутствует, а в
контейнере харнесса рядом ключ шлюза и сеть. Тесты держат три обещания: секрет не наследуется,
опасный код не исполняется, отказ — «не измерено», а не ноль.
"""

from __future__ import annotations

import pytest

from harness.execute import runner as rn
from harness.execute.sandbox import candidate_env, refuse_onescript


def test_secrets_not_inherited(monkeypatch):
    monkeypatch.setenv("LITELLM_API_KEY", "sk-секрет")
    monkeypatch.setenv("PRISM_LITELLM_KEY", "sk-секрет")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-секрет")
    monkeypatch.setenv("SOME_NEW_SECRET_NOBODY_LISTED", "x")
    env = candidate_env()
    assert "sk-секрет" not in env.values() and "ghp-секрет" not in env.values()
    assert "SOME_NEW_SECRET_NOBODY_LISTED" not in env  # белый список: новое не протекает само


def test_runtime_variables_kept(monkeypatch):
    monkeypatch.setenv("PATH", "C:\bin")
    monkeypatch.setenv("TEMP", "C:\tmp")
    env = {k.upper(): v for k, v in candidate_env().items()}
    assert env["PATH"] == "C:\bin" and env["TEMP"] == "C:\tmp"


@pytest.mark.parametrize(
    "code",
    [
        'КомандаСистемы("whoami")',
        'Т = Новый ЧтениеТекста("C:/prism/.env");',
        'Ключ = ПолучитьПеременнуюСреды("PRISM_LITELLM_KEY");',
        'С = Новый HTTPСоединение("evil.example");',
        'f = New File("x");',
        'RunApp("cmd")',
    ],
)
def test_dangerous_onescript_refused(code):
    assert refuse_onescript(code).startswith("предфильтр безопасности")


def test_plain_algorithm_allowed():
    code = """Функция Сумма(Массив) Экспорт
    Итог = 0;
    Для Каждого Э Из Массив Цикл Итог = Итог + Э; КонецЦикла;
    Возврат Итог;
КонецФункции"""
    assert refuse_onescript(code) == ""


def test_local_runner_refuses_before_spawn(tmp_path, monkeypatch):
    """Отказ — до запуска процесса и как «не измерено» (timed_out), с причиной."""
    called = []
    monkeypatch.setattr(rn, "_spawn", lambda *a, **k: called.append(a))
    script = tmp_path / "c.os"
    script.write_text('КомандаСистемы("whoami")', encoding="utf-8")
    res = rn.LocalRunner().run_os(script)
    assert res.timed_out and res.refused and not called
    res = rn.LocalRunner().run_os_codestat(script, tmp_path / "s.json")
    assert res.timed_out and res.refused and not called
