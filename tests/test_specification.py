import json
import sqlite3
from pathlib import Path

import pytest

from harness.cli import main
from harness.execute.onec.real_case import load_check
from harness.execute.onec.realistic import BaseTemplate
from harness.execute.onec.runner import OneCRunResult, parse_result
from harness.score import spec_development as development
from harness.score.spec_development import _utility, compare_development
from harness.score.spec_inventory import load_index
from harness.score.specification import SpecObjects, parse_answer, score_spec


@pytest.fixture
def index(tmp_path):
    path = tmp_path / "bp.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE object_synonyms (category, object_name);
        INSERT INTO object_synonyms VALUES ('Catalogs', 'Валюты'), ('Reports', 'ОтчетПоПроводкам'),
          ('CommonCommands', 'Валюты'), ('Documents', 'ПоступлениеНаРасчетныйСчет'), ('Enums', 'ВидыВалют');
        CREATE TABLE object_attributes (category, object_name, attr_name, attr_kind, ts_name);
        INSERT INTO object_attributes VALUES ('Documents', 'ПоступлениеНаРасчетныйСчет', 'Сумма', 'ts_attribute', 'Строки');
        CREATE TABLE form_elements (category, object_name, form_name);
        INSERT INTO form_elements VALUES ('Catalogs', 'Валюты', 'Валюты');
        CREATE TABLE modules (category, object_name, form_name, is_form);
        CREATE TABLE enum_values (name, values_json);
        INSERT INTO enum_values VALUES ('ВидыВалют', '["Условная"]');
        CREATE TABLE dcs_schemas (owner_category, owner_name, template);
        INSERT INTO dcs_schemas VALUES ('Reports', 'ОтчетПоПроводкам', 'ОсновнаяСхемаКомпоновкиДанных');
    """)
    conn.close()
    return path


def spec(*claims):
    return SpecObjects.model_validate(
        {"objects": [{"name": name, "action": action} for name, action in claims]}
    )


def answer_text(content: SpecObjects) -> str:
    return "Доработать справочник.\n\n```json\n" + content.model_dump_json() + "\n```\n"


def test_scores_names_and_changes_independently(index):
    inventory = load_index(index)
    answer = spec(
        ("Справочник.Валюты", "изменить"),
        ("catalog.валюты", "читать"),  # тот же объект, доля не раздувается
        ("Catalog.ОтчетПоПроводкам", "изменить"),
        ("Report.ОтчетПоПроводкам", "создать"),  # коллизия с реальным именем
        ("ОбщаяКоманда.Валюты", "читать"),
        ("Document.ПоступлениеНаРасчетныйСчет.Template.Печать", "читать"),
    )
    expected = spec(("Catalog.Валюты", "изменить"), ("Catalog.НоваяВалюта", "создать"))
    report = score_spec(
        answer, "Проверить также Document.ПоступлениеНаРасчетныйСчет.", expected, inventory
    )
    accuracy = report["name_accuracy"]
    assert accuracy["claimed_existing"] == 4
    assert accuracy["accuracy"] == pytest.approx(2 / 3)
    assert accuracy["missing"] == ["Catalog.ОтчетПоПроводкам"]
    assert accuracy["new_name_collisions"] == ["Report.ОтчетПоПроводкам"]
    assert accuracy["qualified_mentions_outside_list"] == ["Document.ПоступлениеНаРасчетныйСчет"]
    assert accuracy["unverified"] == ["Document.ПоступлениеНаРасчетныйСчет.Template.Печать"]
    coverage = report["coverage"]
    assert coverage["precision"] == pytest.approx(1 / 3) and coverage["recall"] == 0.5
    assert coverage["omitted"] == [{"name": "Catalog.НоваяВалюта", "action": "создать"}]


def test_resolves_nested_objects_from_index(index):
    inventory = load_index(index)
    for ref in (
        "catalog.валюты.form.валюты",
        "document.поступлениенарасчетныйсчет.tabularsection.строки.attribute.сумма",
        "enum.видывалют.enumvalue.условная",
        "report.отчетпопроводкам.template.основнаясхемакомпоновкиданных",
    ):
        assert inventory.status(ref) == "found"


def test_empty_prediction_and_wrong_reference(index):
    inventory = load_index(index)
    report = score_spec(spec(), "Текст", spec(("Catalog.Валюты", "изменить")), inventory)
    assert report["name_accuracy"]["accuracy"] is None
    assert report["coverage"]["recall"] == 0.0 and report["coverage"]["precision"] is None
    with pytest.raises(ValueError, match="эталон расходится"):
        score_spec(spec(), "Текст", spec(("Catalog.Валюты", "создать")), inventory)


def test_markdown_requires_prose_and_one_json_block():
    good = answer_text(spec(("Catalog.Валюты", "читать")))
    assert parse_answer(good)[0].objects[0].name == "Catalog.Валюты"
    with pytest.raises(ValueError, match="ровно один"):
        parse_answer(good + good)
    with pytest.raises(ValueError, match="отсутствует текст"):
        parse_answer(good[good.index("```") :])
    with pytest.raises(ValueError, match="не закрыт"):
        parse_answer(good.rsplit("```", 1)[0])


def test_cli_scores_markdown_against_sqlite(index, tmp_path):
    answer = tmp_path / "answer.md"
    answer.write_text(answer_text(spec(("Catalog.Валюты", "изменить"))), encoding="utf-8")
    reference = tmp_path / "reference.json"
    reference.write_text(spec(("Catalog.Валюты", "изменить")).model_dump_json(), encoding="utf-8")
    out = tmp_path / "result.json"
    args = [
        "score-spec",
        "--answer",
        str(answer),
        "--reference",
        str(reference),
        "--index",
        str(index),
        "--out",
        str(out),
    ]
    assert main(args) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["coverage"]["precision"] == 1.0 and report["utility"]["status"] == "not_run"
    reference.write_text(
        json.dumps({**spec(("Catalog.Валюты", "изменить")).model_dump(), "index_sha256": "0" * 64}),
        encoding="utf-8",
    )
    assert main(args) == 2
    assert "другому набору" in json.loads(out.read_text(encoding="utf-8"))["reason"]
    answer.write_text("Ответ без итогового списка", encoding="utf-8")
    assert main(args) == 1
    assert json.loads(out.read_text(encoding="utf-8"))["status"] == "format_error"


def test_usefulness_treats_candidate_errors_and_infrastructure_differently():
    good = OneCRunResult(status="ok", passed=1, total=2)
    assert _utility(OneCRunResult(status="candidate_error"), good)["delta_points"] == 50
    assert _utility(OneCRunResult(status="no_result"), good)["status"] == "no_result"
    assert _utility(OneCRunResult(status="ok", passed=1, total=3), good)["status"] == "no_result"


def test_usefulness_accepts_zero_passes_from_legacy_platform_result():
    baseline = parse_result("PASSED=;TOTAL=1;тест1 FAIL")
    with_spec = parse_result("PASSED=1;TOTAL=1;тест1 OK")
    assert (baseline.passed, baseline.total) == (0, 1)
    assert _utility(baseline, with_spec)["delta_points"] == 100


def test_comparison_refuses_other_specification_or_developer(tmp_path):
    manifest = {
        "task": "task.md",
        "spec_sha256": "a" * 64,
        "baseline": {"candidate": "baseline", "developer_fingerprint": "1" * 16},
        "with_spec": {"candidate": "with-spec", "developer_fingerprint": "2" * 16},
        "dt": "bp.dt",
        "mode": "server",
        "checks": "tests.bsl",
    }
    path = tmp_path / "comparison.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="другой версии постановки"):
        compare_development(path, "b" * 64, tmp_path)
    with pytest.raises(ValueError, match="разные отпечатки"):
        compare_development(path, "a" * 64, tmp_path)


def test_comparison_uses_same_checks_and_separate_copies(tmp_path, monkeypatch):
    for name in ("baseline", "with-spec"):
        (tmp_path / name).mkdir()
    (tmp_path / "task.md").write_text("Задача", encoding="utf-8")
    (tmp_path / "tests.bsl").touch()
    manifest = {
        "task": "task.md",
        "spec_sha256": "a" * 64,
        "baseline": {"candidate": "baseline", "developer_fingerprint": "1" * 16},
        "with_spec": {"candidate": "with-spec", "developer_fingerprint": "1" * 16},
        "dt": "bp.dt",
        "mode": "server",
        "checks": "tests.bsl",
    }
    path = tmp_path / "comparison.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    calls = []

    def run(exe, template, root, candidate, check, cache):
        calls.append((root, candidate, check, cache))
        return OneCRunResult(status="ok", passed=int(root.name == "with-spec"), total=1), None

    monkeypatch.setattr(development.lr, "find_platform", lambda: Path("1cv8t.exe"))
    monkeypatch.setattr(
        development.rl,
        "prepare_template",
        lambda *args: BaseTemplate(tmp_path, "test-dt", "version"),
    )
    monkeypatch.setattr(development, "run_check", run)
    result = compare_development(path, "a" * 64, tmp_path)
    first, second = calls
    assert first[0] != second[0] and first[0].parent == second[0].parent
    assert first[1].name == "baseline" and second[1].name == "with-spec"
    assert first[2] is second[2] and first[3] == second[3]
    assert result["delta_points"] == 100 and result["provenance"]["dt_sha256"] == "test-dt"


def test_real_check_preserves_universal_newline_behavior(tmp_path):
    path = tmp_path / "tests.bsl"
    path.write_bytes(b"line 1\r\nline 2\r\n")
    assert load_check("server", path).tests_bsl == "line 1\nline 2\n"
