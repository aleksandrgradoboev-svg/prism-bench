"""Этап 8б: второй MCP-навигатор подключается без правки кода харнесса.

Сервер-заглушка docker/navigator-spec/server.py поднимается в процессе на свободном порту; харнесс видит его
только через реестр navigators/spec-mcp.yaml. Проверяется: полный паритет со спеком на всех задачах B/T
(prism nav-parity — критерий этапа 3, теперь на чужой форме инструментов); привязка проекта скрыта от модели;
«объекта нет» — ответ, неизвестный проект — сбой стенда; ход встроенного цикла через GenerationRunner с
отпечатком сервера; и сторож — в коде харнесса нет ни имени навигатора, ни имён его инструментов.
"""

from __future__ import annotations

import importlib.util
import json
import threading

import pytest

from harness.generate.run import GenerationRunner
from harness.generate.types import LLMResult, ToolCall
from harness.loaders import PRISM, ModelAccess, ModelEntry, load_tasks
from harness.navigators import parity, registry

SERVER = PRISM / "docker" / "navigator-spec" / "server.py"
CODE = "```bsl\nФункция ПолучитьОстатки() Экспорт\nКонецФункции\n```"


def _server_module():
    spec = importlib.util.spec_from_file_location("prism_navigator_spec", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def nav_url():
    mod = _server_module()
    srv = mod.make_server("127.0.0.1", 0, mod.Specs(mod.task_dirs()))
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/mcp"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def nav(nav_url, monkeypatch):
    monkeypatch.setenv("PRISM_NAVIGATOR_SPEC_URL", nav_url)
    return registry.load("spec-mcp")


def test_full_parity_with_spec(nav):
    rep = parity.check(nav)
    expected = sum(1 for t in load_tasks() if t.category in ("B", "T"))
    assert rep.tasks == expected and rep.objects and rep.fields
    assert rep.absent_checked > 0  # минусы T: отсутствующее навигатор не показывает
    assert rep.ok, [f"{f.task}: {f.problem}" for f in rep.findings[:10]]


def test_provider_hides_project_and_answers(nav):
    prov = registry.make_provider(nav, "B12", {})
    try:
        names = {t["function"]["name"] for t in prov.tools()}
        assert names == {"metadata_objects", "metadata_object"}
        for t in prov.tools():  # привязку подставляет провайдер — модели её не видно
            assert "project" not in t["function"]["parameters"].get("properties", {})
        listed = json.loads(prov.call("metadata_objects", {}))
        assert listed["count"] == len(listed["objects"]) > 0
        assert json.loads(prov.call("metadata_object", {"object": "НетТакого"}))["found"] is False
        assert prov.failures == 0
    finally:
        prov.close()


def test_unknown_project_is_stand_failure(nav):
    prov = registry.make_provider({**nav, "bind": {"project": "нет-такой-задачи"}}, "x", {})
    try:
        text = prov.call("metadata_objects", {})
        assert text.startswith("ошибка навигатора:") and prov.failures == 1
    finally:
        prov.close()


def _tc(call_id, tool, **args):
    return ToolCall(id=call_id, function={"name": tool, "arguments": json.dumps(args)})


def _res(content="", tool_calls=None):
    return LLMResult(
        success=True,
        content=content,
        tool_calls=tool_calls,
        tokens_input=10,
        tokens_output=5,
        tokens_total=15,
        model_used="m",
    )


class Channel:
    name = "scripted"

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[dict] = []

    def chat(self, model_id, messages, **kw):
        self.calls.append({"messages": list(messages), **kw})
        return self.script.pop(0)


def test_runner_agent_with_second_navigator(nav):
    ch = Channel([_res(tool_calls=[_tc("1", "metadata_objects")]), _res(content=CODE)])
    models = {
        "m": ModelEntry(
            id="test/m",
            name="M",
            vendor="v",
            access=ModelAccess(adapter="openrouter"),
            capabilities={"supports_seed": False, "supports_tools": True},
        )
    }
    params = {"max_tokens": 4096, "concurrency": 1, "model_params": {"m": {"runs": 1}}}
    runner = GenerationRunner(
        models=models, params=params, navigator="spec-mcp", adapter_factory=lambda k, e: ch
    )
    exp = runner.run_experiment(
        "B", model_keys=["m"], task_ids=["B1"], edition_name="agent", write=False
    )
    tr = exp.task_results[0]
    assert tr.runs[0].success and tr.runs[0].response == CODE
    assert tr.navigator == "spec-mcp@0.1.0"  # «имя@версия» сервера (запись пары, этап 6в)
    assert tr.tool_journal[0][0] == "metadata_objects"
    # инструменты модели — навигатора, как он их отдал; результат вызова дошёл до модели
    assert {t["function"]["name"] for t in ch.calls[0]["tools"]} == {
        "metadata_objects",
        "metadata_object",
    }
    assert '"objects"' in ch.calls[1]["messages"][-1].content
    # отпечаток знает сервер навигатора
    assert "prism-spec-navigator" in json.dumps(exp.subjects["m"]["identity"], ensure_ascii=False)


def test_harness_code_does_not_know_this_navigator():
    """Критерий этапа 8: навигатор подключён реестром и сервисом — в коде харнесса его следа нет."""
    needles = ("spec-mcp", "navigator-spec", "metadata_object", "prism-spec-navigator")
    hits = [
        f"{p.relative_to(PRISM)}: {n}"
        for p in (PRISM / "harness").rglob("*.py")
        for n in needles
        if n in p.read_text(encoding="utf-8")
    ]
    assert hits == []
