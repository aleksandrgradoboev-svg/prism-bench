"""Сменный навигатор (этап 3) — без сети и без gyrfalcon: подставной MCP-клиент.

Держат обещания этапа: инструменты навигатора идут модели как есть, кроме привязанных аргументов;
привязка сильнее модели (чужой индекс не открыть); вендорский спек-провайдер и загрузчик ведут себя
как раньше; паритет ловит и пропавшее поле, и «отсутствующее», которое навигатор вдруг показал.
"""

from __future__ import annotations

import pytest

from harness.generate.context import SpecMetadataProvider
from harness.generate.context.loader import _collects
from harness.navigators import parity, registry
from harness.navigators.provider import McpMetadataProvider
from harness.truth.false_refs import RecordingProvider, ToolJournal

TOOLS = [
    {
        "name": "object",
        "description": "структура объекта",
        "inputSchema": {
            "type": "object",
            "properties": {"project": {"type": "string"}, "name": {"type": "string"}},
            "required": ["project", "name"],
        },
    },
    {
        "name": "find",
        "description": "поиск",
        "inputSchema": {"type": "object", "properties": {"project": {}, "query": {}}},
    },
]


class FakeClient:
    def __init__(self):
        self.calls = []
        self.server_info = {"name": "gyrfalcon", "version": "0.1.26"}

    def list_tools(self):
        return TOOLS

    def call_tool(self, name, args):
        self.calls.append((name, args))
        return f'{{"found":true,"object":"{args.get("name", "")}"}}', False

    def close(self):
        pass


@pytest.fixture
def prov():
    p = McpMetadataProvider("http://x/mcp", bind={"project": "B12"})
    p.client = FakeClient()
    return p


def test_tools_pass_through_without_bound_arg(prov):
    funcs = {f["function"]["name"]: f["function"] for f in prov.tools()}
    assert set(funcs) == {"object", "find"}  # имена — как у навигатора, ничего не добавлено
    assert "project" not in funcs["object"]["parameters"]["properties"]
    assert funcs["object"]["parameters"]["required"] == ["name"]
    assert funcs["object"]["description"] == "структура объекта"


def test_binding_overrides_model(prov):
    """Модель не может подсунуть чужой проект: привязка сильнее аргументов модели."""
    prov.call("object", {"name": "Контрагенты", "project": "B13"})
    assert prov.client.calls[-1] == ("object", {"name": "Контрагенты", "project": "B12"})


def test_mcp_collects_every_successful_result(prov):
    assert prov.collects("find", "{...}") and prov.collects("object", "{...}")
    assert not prov.collects("object", "ошибка инструмента: нет индекса")
    assert prov.caps_objects is False and prov.system_prompt


def test_spec_provider_keeps_vendor_rule():
    spec = SpecMetadataProvider({})
    assert _collects(spec, "get_object_structure", "Справочник.X ...")
    assert not _collects(spec, "get_object_structure", "Объект не найден")
    assert not _collects(spec, "list_objects", "Справочник.X")
    assert spec.caps_objects is True and spec.system_prompt is None


def test_recording_wrapper_is_transparent(prov):
    j = ToolJournal()
    w = RecordingProvider(prov, j)
    assert w.caps_objects is False and w.system_prompt == prov.system_prompt
    assert w.collects("find", "{...}")
    w.call("find", {"query": "ИНН"})
    assert j.calls == [("find", {"query": "ИНН"})]  # журнал — аргументы модели, без привязки


def test_registry_files_and_url(monkeypatch):
    assert {"spec", "gyrfalcon"} <= set(registry.describe())
    nav = registry.load("gyrfalcon")
    assert nav["kind"] == "mcp" and nav["bind"] == {"project": "{task}"}
    monkeypatch.delenv("PRISM_NAVIGATOR_URL", raising=False)
    assert registry.resolve_url(nav["url"]) == "http://navigator:8788/mcp"
    monkeypatch.setenv("PRISM_NAVIGATOR_URL", "http://other:1/mcp")
    assert registry.resolve_url(nav["url"]) == "http://other:1/mcp"
    with pytest.raises(ValueError):
        registry.load("нет-такого")


def test_make_provider_binds_task_id():
    p = registry.make_provider(registry.load("gyrfalcon"), "T02.minus", {})
    assert p.bind == {"project": "T02.minus"}
    assert isinstance(
        registry.make_provider(registry.load("spec"), "B12", {}), SpecMetadataProvider
    )


def test_expected_fields_cover_spec_shapes():
    obj = {
        "attributes": {"ИНН": {}},
        "tabular_sections": {"Товары": {"attributes": {"Количество": {}}}},
    }
    assert parity.expected_fields(obj) == ["ИНН", "Товары", "Количество"]
    assert parity.expected_fields({"dimensions": {"Склад": {}}, "resources": {"Остаток": {}}}) == [
        "Склад",
        "Остаток",
    ]
    assert parity.expected_fields(["Новый", "Закрыт"]) == ["Новый", "Закрыт"]


def test_quoted_match_is_exact_and_handles_nested_json():
    text = '{"rows":[["КоличествоУпаковок"]],"values_json":"[\\"Новый\\"]"}'
    assert not parity._quoted("Количество", text)  # не подстрока чужого имени
    assert parity._quoted("Новый", text)  # экранированное внутри вложенного JSON


def test_turnover_register_without_type_is_a_finding():
    rep = parity.ParityReport()
    parity._check_register_type(
        "T05.minus", "Движения", {"register_type": "Turnovers"}, "{}", {}, rep
    )
    parity._check_register_type(
        "B1", "Остатки", {}, "{}", {}, rep
    )  # остатков — умолчание платформы
    assert [f.task for f in rep.findings] == ["T05.minus"]
