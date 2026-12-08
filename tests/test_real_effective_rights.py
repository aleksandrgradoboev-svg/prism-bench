from pathlib import Path
from unittest.mock import Mock

import pytest

from harness.execute.onec import local_runner as lr
from harness.execute.onec import real_effective_rights as er
from harness.execute.onec.real_rights import RoleRight
from harness.execute.onec.realistic import BaseTemplate, RealRunner
from harness.execute.onec.runner import OneCRunResult


def test_process_stops_as_soon_as_result_is_available(monkeypatch):
    process = Mock()
    process.poll.return_value = None
    monkeypatch.setattr(lr.subprocess, "Popen", lambda *args, **kwargs: process)

    assert lr._run(["1cv8t.exe"], 60, stop_when=lambda: True) == (0, "")
    process.kill.assert_called_once_with()
    process.wait.assert_called_once_with()


def test_session_only_accepts_complete_event_with_its_own_marker(tmp_path, monkeypatch):
    runner = RealRunner(
        Path("1cv8t.exe"), BaseTemplate(tmp_path / "ib", "hash", "version"), tmp_path / "work"
    )
    log = runner.base.ib / "1Cv8Log" / "20261208000000.lgp"
    log.parent.mkdir(parents=True)

    def process(command, timeout, *, stop_when):
        assert command[command.index("/N") + 1] == "PrismRole_probe"
        marker = command[command.index("/C") + 1].split(";")[2]
        log.write_text(
            f'"PRISM_EFFECTIVE stale N END"\n"PRISM_EFFECTIVE {marker} YN EN', encoding="utf-8"
        )
        assert not stop_when()
        with log.open("a", encoding="utf-8") as stream:
            stream.write('D"')
        assert stop_when()
        return 0, ""

    monkeypatch.setattr(lr, "_run", process)
    assert er._session(runner, "проверка", "PrismRole_probe", "Роль", 1) == "YN"
    assert "\tРоль\tYN" in (runner.work / "effective-rights.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("fail", [False, True])
def test_effective_run_discards_base_and_temporary_users_even_on_error(tmp_path, monkeypatch, fail):
    template = tmp_path / "template"
    template.mkdir()
    (template / "1Cv8.1CD").write_bytes(b"template")
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "Configuration.xml").touch()
    work = tmp_path / "run" / "work"
    mounted = []

    def designer(runner, args, log):
        (runner.work / log).touch()
        return True, ""

    def checks(runner, root, *args):
        (runner.base.ib / "1Cv8.1CD").write_bytes(b"copy with temporary users")
        mounted.append(root)
        if fail:
            raise RuntimeError("пробный сбой")
        return OneCRunResult(status="ok", passed=1, total=1)

    monkeypatch.setattr(RealRunner, "_designer", designer)
    monkeypatch.setattr(er, "_run_checks", checks)
    check = RoleRight(role="Роль", object="Catalog.Валюты", right="Read", granted=True)
    result = er.run_effective_rights(
        Path("1cv8t.exe"),
        BaseTemplate(template, "hash", "version"),
        work,
        candidate,
        [check],
        Path("ibcmd.exe"),
    )
    assert result.status == ("no_result" if fail else "ok")
    assert mounted and not mounted[0].exists()
    assert (template / "1Cv8.1CD").read_bytes() == b"template"


def test_role_extension_allows_empty_modules_and_rejects_executable_modules(tmp_path):
    module = tmp_path / "Module.bsl"
    module.write_text("// Пустой модуль\n", encoding="utf-8-sig")
    er._validate_role_extension(tmp_path)
    module.write_text("Функция Действие() Экспорт\nКонецФункции\n", encoding="utf-8-sig")
    with pytest.raises(ValueError, match="Module.bsl"):
        er._validate_role_extension(tmp_path)


def test_service_name_does_not_change_role_or_prefix(tmp_path):
    config = tmp_path / "Configuration.xml"
    config.write_text(
        "<Configuration><Properties><Name>Проба</Name><NamePrefix>Проба_</NamePrefix></Properties>"
        "<ChildObjects><Role>Проба_Чтение</Role></ChildObjects></Configuration>",
        encoding="utf-8",
    )
    assert er._rename_extension(tmp_path, "PrismRightsCandidate")
    text = config.read_text(encoding="utf-8-sig")
    assert "<Name>PrismRightsCandidate</Name>" in text
    assert "<NamePrefix>Проба_</NamePrefix>" in text and "<Role>Проба_Чтение</Role>" in text
