"""Реалистичный трек (этап 9б-1): прогонщик расширений без платформы — шаги подменены."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.execute.onec import local_runner as lr
from harness.execute.onec import realistic as rl
from harness.execute.onec.real_rights import RoleRight

CAND_CFG = """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses" version="2.20">
\t<Configuration uuid="00000000-0000-0000-0000-000000000001">
\t\t<Properties><Name>{name}</Name></Properties>
\t</Configuration>
</MetaDataObject>
"""
TESTS = "Функция СписокТестов() Экспорт\n\tВозврат Новый Массив;\nКонецФункции\n"


def make_ext(root: Path, name: str = "Кандидат", code: str = "") -> Path:
    d = root / name
    (d / "CommonModules" / "М" / "Ext").mkdir(parents=True)
    (d / "Configuration.xml").write_text(CAND_CFG.format(name=name), encoding="utf-8")
    (d / "CommonModules" / "М" / "Ext" / "Module.bsl").write_text(code, encoding="utf-8")
    return d


def _op(args):
    """Операция конфигуратора идёт после параметров базы и пользователя."""
    if "ENTERPRISE" in args:
        return "ENTERPRISE"
    return args[args.index("/N") + 2]


class FakePlatform:
    """Подмена _step/_run: пишет журнал вызовов, отвечает по сценарию."""

    def __init__(
        self, result_text: str | None = "PASSED=1;TOTAL=2;тест1 А OK; тест2 Б FAIL (не то)"
    ):
        self.calls: list[list[str]] = []
        self.loaded: list[str] = []
        self.fail_on: set[str] = set()
        self.leave_dirty = False
        self.make_rights_dump = False
        self.result_text = result_text

    def step(self, exe, args, log: Path, timeout=0):
        self.calls.append(list(args))
        log.parent.mkdir(parents=True, exist_ok=True)
        op = _op(args)
        name = args[args.index("-Extension") + 1] if "-Extension" in args else ""
        if f"{op}:{name}" in self.fail_on:
            log.write_text("Ошибка загрузки", encoding="utf-8")
            return False, "Ошибка загрузки"
        if op == "/LoadConfigFromFiles":
            self.loaded.append(name)
        elif op == "/DeleteCfg" and not self.leave_dirty:
            self.loaded = [x for x in self.loaded if x != name]
        elif op == "/DumpDBCfgList":
            log.write_text("\n".join(self.loaded), encoding="utf-8")
            return True, "\n".join(self.loaded)
        elif op == "/DumpConfigToFiles" and self.make_rights_dump:
            dump = Path(args[args.index(op) + 1])
            (dump / "Configuration.xml").touch()
            role = dump / "Roles" / "ТестоваяРоль" / "Ext"
            role.mkdir(parents=True)
            (role.parent.parent / "ТестоваяРоль.xml").touch()
            (role / "Rights.xml").write_text(
                '<Rights xmlns="http://v8.1c.ru/8.2/roles"><object><name>Catalog.Валюты</name>'
                "<right><name>Read</name><value>true</value></right></object></Rights>",
                encoding="utf-8",
            )
        log.write_text("", encoding="utf-8")
        return True, ""

    def run(self, cmd, timeout):
        self.calls.append(list(cmd))
        param = cmd[cmd.index("/C") + 1]
        result = Path(param.split(";")[2])
        if self.result_text is not None:
            result.write_text(self.result_text, encoding="utf-8")
        return 0, ""


@pytest.fixture
def fake(monkeypatch):
    f = FakePlatform()
    monkeypatch.setattr(lr, "_step", f.step)
    monkeypatch.setattr(lr, "_run", f.run)
    return f


def runner(tmp_path: Path) -> rl.RealRunner:
    base = rl.BaseTemplate(ib=tmp_path / "ib", dt_sha256="d" * 64, platform="8.5.4.2072")
    return rl.RealRunner(Path("1cv8t.exe"), base, tmp_path / "work")


def ops(calls):
    return [_op(c) for c in calls]


def test_runner_template_is_an_extension_named_prism_run():
    assert rl.extension_name(rl.RUNNER_TEMPLATE) == rl.RUNNER_EXT_NAME
    assert (rl.RUNNER_TEMPLATE / rl.TESTS_MODULE).is_file()


def test_build_runner_extension_puts_task_tests_with_bom(tmp_path):
    d = rl.build_runner_extension(TESTS, tmp_path / "r")
    text = (d / rl.TESTS_MODULE).read_text(encoding="utf-8")
    assert text.startswith("﻿") and "СписокТестов" in text
    assert (d / "Ext" / "ManagedApplicationModule.bsl").is_file()


def test_client_checks_use_application_module_and_client_mode(tmp_path, fake):
    bsl = "Функция ПризмаКлиентскиеТесты()\n\tВозврат ПроверкиФормы();\nКонецФункции\n"
    real_runner = runner(tmp_path)
    result = real_runner.run_candidate(make_ext(tmp_path), bsl, client=True)
    assert result.status == "ok"
    module = real_runner.work / "runner-ext" / rl.CLIENT_MODULE
    text = module.read_text(encoding="utf-8-sig")
    assert text.endswith(bsl) and text.count("Функция ПризмаКлиентскиеТесты()") == 1
    param = next(command for command in fake.calls if "ENTERPRISE" in command)
    assert ";клиент;" in param[param.index("/C") + 1]


def test_candidate_pass_fail_parsed_and_extensions_removed(tmp_path, fake):
    res = runner(tmp_path).run_candidate(make_ext(tmp_path), TESTS)
    assert res.status == "ok" and (res.passed, res.total) == (1, 2)
    o = ops(fake.calls)
    assert o.index("/CheckModules") < o.index("ENTERPRISE")
    deletes = [c[c.index("-Extension") + 1] for c in fake.calls if "/DeleteCfg" in c]
    assert deletes == [rl.RUNNER_EXT_NAME, "Кандидат"]  # обратный порядок загрузки
    assert fake.loaded == []
    param = next(c for c in fake.calls if c[0] == "1cv8t.exe")[-3]
    assert param.startswith("ПризмаПрогон;проверка;") and param.endswith(
        ";ОтключитьЛогикуНачалаРаботыСистемы"
    )


def test_candidate_load_failure_is_candidates_fault_and_still_cleans(tmp_path, fake):
    fake.fail_on.add("/UpdateDBCfg:Кандидат")
    res = runner(tmp_path).run_candidate(make_ext(tmp_path), TESTS)
    assert res.status == "candidate_error" and "применение" in res.infra_detail
    assert "ENTERPRISE" not in ops(fake.calls)
    assert fake.loaded == []


def test_declared_rights_checked_after_apply_without_enterprise(tmp_path, fake):
    fake.make_rights_dump = True
    checks = [
        RoleRight(role=role, object="Catalog.Валюты", right=right, granted=granted)
        for role, right, granted in [
            ("ТестоваяРоль", "Read", True),
            ("ТестоваяРоль", "Edit", False),
            ("ТестоваяРоль", "Edit", True),
            ("НетРоли", "Read", False),
        ]
    ]
    res = runner(tmp_path).run_candidate(make_ext(tmp_path), "", rights=checks)
    assert (res.status, res.passed, res.total) == ("ok", 2, 4)
    assert "роль отсутствует" in res.log
    operations = ops(fake.calls)
    assert operations.index("/UpdateDBCfg") < operations.index("/DumpConfigToFiles")
    assert "ENTERPRISE" not in operations
    assert fake.loaded == []


def test_missing_rights_dump_is_stand_failure(tmp_path, fake):
    check = RoleRight(role="Роль", object="Catalog.Валюты", right="Read", granted=True)
    res = runner(tmp_path).run_candidate(make_ext(tmp_path), "", rights=[check])
    assert res.status == "no_result" and "Configuration.xml" in res.infra_detail
    assert fake.loaded == []


def test_compile_failure_is_candidates_fault(tmp_path, fake):
    fake.fail_on.add("/CheckModules:Кандидат")
    res = runner(tmp_path).run_candidate(make_ext(tmp_path), TESTS)
    assert res.status == "candidate_error" and "не компилируются" in res.infra_detail


@pytest.mark.parametrize(
    ("operation", "detail"),
    [
        ("/LoadConfigFromFiles", "прогонное расширение"),
        ("/CheckModules", "модули прогонного расширения не компилируются"),
    ],
)
def test_runner_failure_is_not_candidates_fault(tmp_path, fake, operation, detail):
    fake.fail_on.add(f"{operation}:{rl.RUNNER_EXT_NAME}")
    res = runner(tmp_path).run_candidate(make_ext(tmp_path), TESTS)
    assert res.status == "no_result" and detail in res.infra_detail
    assert "ENTERPRISE" not in ops(fake.calls)
    assert fake.loaded == []


def test_missing_result_is_not_measured(tmp_path, fake):
    fake.result_text = None
    res = runner(tmp_path).run_candidate(make_ext(tmp_path), TESTS)
    assert res.status == "no_result" and "result" in res.infra_detail


def test_dirty_base_raises(tmp_path, fake):
    fake.leave_dirty = True
    with pytest.raises(rl.DirtyBaseError):
        runner(tmp_path).run_candidate(make_ext(tmp_path), TESTS)


def test_reserved_name_and_dangerous_code_never_reach_platform(tmp_path, fake):
    r = runner(tmp_path)
    assert (
        r.run_candidate(make_ext(tmp_path / "a", rl.RUNNER_EXT_NAME), TESTS).status
        == "candidate_error"
    )
    bad = make_ext(tmp_path / "b", code='КомандаСистемы("del");')
    res = r.run_candidate(bad, TESTS)
    assert res.status == "no_result" and "КомандаСистемы" in res.infra_detail
    assert not any("/LoadConfigFromFiles" in c for c in fake.calls)


def test_snapshot_cached_by_etalon_key(tmp_path, fake):
    fake.result_text = 'SNAPSHOT={"#",значение}\n'
    r = runner(tmp_path)
    et = make_ext(tmp_path, "Эталон")
    snap = r.capture_snapshot(et, TESTS, tmp_path / "cache")
    assert snap.read_text(encoding="utf-8") == '{"#",значение}'
    n = len(fake.calls)
    assert r.capture_snapshot(et, TESTS, tmp_path / "cache") == snap
    assert len(fake.calls) == n  # второй раз — из кэша, без платформы
    param = next(c for c in fake.calls if c[0] == "1cv8t.exe")[-3]
    assert ";снимок;" in param


def test_etalon_key_moves_with_every_input(tmp_path):
    base = rl.BaseTemplate(ib=tmp_path, dt_sha256="a" * 64, platform="8.5.4.2072")
    et = make_ext(tmp_path, "Эталон")
    k = rl.etalon_key(base, et, TESTS)
    assert rl.etalon_key(base, et, TESTS + " ") != k
    assert rl.etalon_key(rl.BaseTemplate(tmp_path, "b" * 64, base.platform), et, TESTS) != k
    (et / "CommonModules" / "М" / "Ext" / "Module.bsl").write_text("// правка", encoding="utf-8")
    assert rl.etalon_key(base, et, TESTS) != k


# ── выгрузка базы реалистичного трека для навигатора (11.12.2026) ─────────────
def test_dump_config_sources_marks_complete_dump(tmp_path, monkeypatch):
    def step(exe, args, log, timeout=0):
        assert args[:5] == ["DESIGNER", "/F", str(tmp_path / "ib"), "/N", rl.USER]
        dump = Path(args[args.index("/DumpConfigToFiles") + 1])
        (dump / "Configuration.xml").write_text("<cfg/>", encoding="utf-8")
        (dump / "CommonModules" / "А" / "Ext").mkdir(parents=True)
        (dump / "CommonModules" / "А" / "Ext" / "Module.bsl").write_text("", encoding="utf-8")
        return True, ""

    monkeypatch.setattr(lr, "_step", step)
    base = rl.BaseTemplate(ib=tmp_path / "ib", dt_sha256="d" * 64, platform="8.5.4.2072")
    dest = tmp_path / "nav" / "real" / "bp-index"
    dest.mkdir(parents=True)
    (dest / "stale.xml").write_text("старое", encoding="utf-8")
    mark = rl.dump_config_sources(base, dest, Path("1cv8t.exe"))
    assert mark == {"dt_sha256": "d" * 64, "platform": "8.5.4.2072", "modules": 1}
    assert json.loads((dest / "source.json").read_text(encoding="utf-8")) == mark
    assert not (dest / "stale.xml").exists()


@pytest.mark.parametrize("ok", [False, True])
def test_failed_or_empty_dump_leaves_no_mark(tmp_path, monkeypatch, ok):
    monkeypatch.setattr(lr, "_step", lambda exe, args, log, timeout=0: (ok, "Ошибка"))
    base = rl.BaseTemplate(ib=tmp_path / "ib", dt_sha256="d" * 64, platform="8.5.4.2072")
    dest = tmp_path / "real" / "bp-index"
    with pytest.raises(RuntimeError):
        rl.dump_config_sources(base, dest, Path("1cv8t.exe"))
    assert not (dest / "source.json").exists()


def test_real_nav_src_refuses_bad_name_and_missing_dt(monkeypatch):
    import argparse

    from harness.cli import cmd_real_nav_src

    assert cmd_real_nav_src(argparse.Namespace(dt="x.dt", name="../bp")) == 2
    assert cmd_real_nav_src(argparse.Namespace(dt=None, name="bp-index")) == 2
