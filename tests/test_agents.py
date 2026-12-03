"""Издание agent (НАШЕ, этап 6): контракт адаптера агента и встроенный цикл — офлайн, без сети.

Проверяется: порядок шагов и teardown при сбое (run_agent), ход встроенного цикла (журнал, итог,
токены), бюджет (последнее обращение без инструментов, ответ на каждый вызов), invalid при сбое
провайдера и навигатора, и путь через GenerationRunner с отпечатком испытуемого.
"""

from __future__ import annotations

import json

import pytest

from harness.agents import AgentAdapter, AgentBudget, AgentOutcome, AgentSetup, AgentTask, run_agent
from harness.agents import registry as agent_registry
from harness.agents.builtin import FINAL_NUDGE, TOOL_BUDGET_OUT, BuiltinLoopAgent
from harness.generate.run import GenerationRunner
from harness.generate.types import LLMResult, ToolCall
from harness.loaders import ModelAccess, ModelEntry

CODE = "```bsl\nФункция ПолучитьОстатки() Экспорт\nКонецФункции\n```"


def _tc(call_id: str, tool: str, **args) -> ToolCall:
    return ToolCall(id=call_id, function={"name": tool, "arguments": json.dumps(args)})


def _res(content="", tool_calls=None, tin=10, tout=5):
    return LLMResult(
        success=True,
        content=content,
        tool_calls=tool_calls,
        tokens_input=tin,
        tokens_output=tout,
        tokens_total=tin + tout,
        model_used="m",
    )


class Script:
    """Сценарий модели + запись того, с чем её звали."""

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[dict] = []

    def __call__(self, messages, **kw):
        self.calls.append({"messages": list(messages), **kw})
        return self.script.pop(0)


class FakeProvider:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.failures = 0
        self.calls: list[tuple[str, dict]] = []

    def tools(self):
        return [{"type": "function", "function": {"name": "object", "parameters": {}}}]

    def call(self, name, args):
        self.calls.append((name, args))
        if self.fail:
            self.failures += 1
            return "ошибка навигатора: обрыв"
        return f'{{"object":"{args.get("name", "")}","found":true}}'


def _setup(chat, provider=None, **cfg) -> AgentSetup:
    return AgentSetup(
        config={"name": "builtin", "kind": "builtin", **cfg}, chat=chat, tools=provider
    )


TASK = AgentTask(id="B1", category="B", prompt="Задача", system="Система")


# ── контракт ────────────────────────────────────────────────────────────────


class Recorder(AgentAdapter):
    name = "rec"

    def __init__(self, fail_on: str = ""):
        super().__init__()
        self.steps: list[str] = []
        self.fail_on = fail_on

    def _step(self, s):
        self.steps.append(s)
        if s == self.fail_on:
            raise RuntimeError(f"сбой на {s}")

    def prepare(self, setup):
        super().prepare(setup)
        self._step("prepare")

    def start(self):
        self._step("start")

    def submit(self, task):
        self._step("submit")

    def wait(self, budget):
        self._step("wait")

    def collect(self):
        self._step("collect")
        return AgentOutcome(answer="ok")

    def teardown(self):
        self.steps.append("teardown")


def test_run_agent_order():
    a = Recorder()
    out = run_agent(a, _setup(None), TASK, AgentBudget())
    assert a.steps == ["prepare", "start", "submit", "wait", "collect", "teardown"]
    assert out.answer == "ok" and not out.invalid


def test_run_agent_failure_is_invalid_and_tears_down():
    a = Recorder(fail_on="wait")
    out = run_agent(a, _setup(None), TASK, AgentBudget())
    assert a.steps[-1] == "teardown" and "collect" not in a.steps
    assert out.invalid and out.stopped_by == "error" and "сбой на wait" in out.error


def test_interact_policy_from_registry():
    a = Recorder()
    a.prepare(_setup(None, interact={"answer": "решай сам"}))
    assert a.interact("какой регистр?") == "решай сам"


# ── встроенный цикл ─────────────────────────────────────────────────────────


def test_builtin_tool_then_answer():
    chat = Script([_res(tool_calls=[_tc("1", "object", name="Товары")]), _res(content=CODE)])
    prov = FakeProvider()
    out = run_agent(BuiltinLoopAgent(), _setup(chat, prov), TASK, AgentBudget())
    assert out.answer == CODE and out.stopped_by == "answer" and not out.invalid
    assert out.turns == 2 and out.tool_calls == 1
    assert out.journal == [["object", {"name": "Товары"}]]
    assert out.tokens_input == 20 and out.tokens_output == 10
    # второй запрос модели видит результат инструмента с тем же id вызова
    tool_msg = chat.calls[1]["messages"][-1]
    assert (
        tool_msg.role == "tool"
        and tool_msg.tool_call_id == "1"
        and '"found":true' in tool_msg.content
    )
    assert chat.calls[0]["tool_choice"] == "auto" and chat.calls[0]["tools"]


def test_builtin_tool_budget_forces_final_answer():
    # модель хочет два вызова сразу при пределе 1: второй получает отказ, следующее обращение — финальное
    chat = Script(
        [
            _res(tool_calls=[_tc("1", "object", name="А"), _tc("2", "object", name="Б")]),
            _res(content=CODE),
        ]
    )
    prov = FakeProvider()
    out = run_agent(BuiltinLoopAgent(), _setup(chat, prov), TASK, AgentBudget(max_tool_calls=1))
    assert out.stopped_by == "budget:tool_calls" and out.answer == CODE
    assert len(prov.calls) == 1 and out.tool_calls == 1
    msgs = chat.calls[1]["messages"]
    tool_msgs = [m for m in msgs if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["1", "2"]  # ответ на КАЖДЫЙ вызов
    assert tool_msgs[1].content == TOOL_BUDGET_OUT
    assert msgs[-1].content == FINAL_NUDGE and chat.calls[1]["tool_choice"] == "none"


def test_builtin_turn_budget():
    chat = Script(
        [
            _res(tool_calls=[_tc("1", "object", name="А")]),
            _res(content="", tool_calls=[_tc("2", "object")]),
        ]
    )
    out = run_agent(
        BuiltinLoopAgent(), _setup(chat, FakeProvider()), TASK, AgentBudget(max_turns=2)
    )
    # на последнем обращении инструменты запрещены — даже если модель их зовёт, ход окончен
    assert out.stopped_by == "budget:turns" and out.turns == 2 and out.tool_calls == 1


def test_builtin_truncates_long_tool_result():
    class Long(FakeProvider):
        def call(self, name, args):
            return "x" * 100

    chat = Script([_res(tool_calls=[_tc("1", "object")]), _res(content=CODE)])
    run_agent(
        BuiltinLoopAgent(), _setup(chat, Long(), max_tool_result_chars=10), TASK, AgentBudget()
    )
    text = chat.calls[1]["messages"][-1].content
    assert text.startswith("x" * 10) and "обрезано: 100" in text


def test_builtin_provider_failure_is_invalid():
    chat = Script([LLMResult.failure("HTTP 429: limit")])
    out = run_agent(BuiltinLoopAgent(), _setup(chat, FakeProvider()), TASK, AgentBudget())
    assert out.invalid and "429" in out.error and out.answer == ""


def test_builtin_navigator_failure_is_invalid():
    chat = Script([_res(tool_calls=[_tc("1", "object")]), _res(content=CODE)])
    out = run_agent(BuiltinLoopAgent(), _setup(chat, FakeProvider(fail=True)), TASK, AgentBudget())
    assert out.invalid and "навигатор" in out.error and out.answer == CODE


def test_builtin_without_tools_single_call():
    chat = Script([_res(content=CODE)])
    out = run_agent(BuiltinLoopAgent(), _setup(chat, None), TASK, AgentBudget())
    assert out.answer == CODE and out.turns == 1 and chat.calls[0]["tools"] is None


# ── реестр и GenerationRunner ───────────────────────────────────────────────


def test_registry_builtin():
    cfg = agent_registry.load("builtin")
    assert cfg["kind"] == "builtin" and cfg["system_suffix"]
    assert isinstance(agent_registry.make_agent(cfg), BuiltinLoopAgent)
    b = agent_registry.budget(cfg, 2000)
    assert b.max_tokens == 2000 and b.max_turns == cfg["budget"]["max_turns"]
    with pytest.raises(ValueError, match="нет файла"):
        agent_registry.load("нет-такого")


_MODELS = {
    "m": ModelEntry(
        id="test/m",
        name="M",
        vendor="v",
        access=ModelAccess(adapter="openrouter"),
        capabilities={"supports_seed": False, "supports_tools": True},
    ),
    "plain": ModelEntry(
        id="test/plain",
        name="Plain",
        vendor="v",
        access=ModelAccess(adapter="openrouter"),
        capabilities={"supports_seed": False, "supports_tools": False},
    ),
}
_PARAMS = {
    "max_tokens": 4096,
    "concurrency": 1,
    "model_params": {"m": {"runs": 2}, "plain": {"runs": 1}},
}


class Adapter:
    name = "scripted"

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[dict] = []

    def chat(self, model_id, messages, **kw):
        self.calls.append({"messages": list(messages), **kw})
        return self.script.pop(0)


def test_runner_agent_edition_b():
    adapter = Adapter(
        [
            _res(
                tool_calls=[
                    _tc("1", "get_object_structure", name="РегистрНакопления.ТоварыНаСкладах")
                ]
            ),
            _res(content=CODE),
            _res(content=CODE),  # второй ход: сразу ответ
        ]
    )
    runner = GenerationRunner(models=_MODELS, params=_PARAMS, adapter_factory=lambda k, e: adapter)
    exp = runner.run_experiment(
        "B", model_keys=["m"], task_ids=["B1"], edition_name="agent", write=False
    )
    tr = exp.task_results[0]
    assert [r.response for r in tr.runs] == [CODE, CODE]
    assert all(r.success and r.agent == "builtin" for r in tr.runs)
    assert [r.agent_tool_calls for r in tr.runs] == [1, 0] and tr.context_tool_calls == 1
    assert tr.tool_journal == [
        ["get_object_structure", {"name": "РегистрНакопления.ТоварыНаСкладах"}]
    ]
    assert tr.navigator == "spec" and tr.determinism.match_rate == 1.0
    # рамка: системный промпт категории + надстройка агента; инструменты — навигатора
    system = adapter.calls[0]["messages"][0].content
    assert agent_registry.load("builtin")["system_suffix"] in system
    assert {t["function"]["name"] for t in adapter.calls[0]["tools"]} >= {"get_object_structure"}
    # отпечаток знает агента: имя и хэш реестра
    ident = exp.subjects["m"]["identity"]
    assert ident["agent"]["name"] == "builtin" and ident["agent"]["registry"]
    assert ident["edition"]["name"] == "agent"


def test_runner_agent_cfg_not_inherited_by_core():
    runner = GenerationRunner(
        models=_MODELS,
        params=_PARAMS,
        adapter_factory=lambda k, e: Adapter([_res(content=CODE)] * 4),
    )
    runner.run_experiment("A", model_keys=["m"], task_ids=["A1"], edition_name="agent", write=False)
    exp = runner.run_experiment("A", model_keys=["m"], task_ids=["A1"], write=False)
    assert exp.subjects["m"]["identity"]["agent"] is None


def test_runner_agent_invalid_pair_not_kept():
    adapter = Adapter(
        [LLMResult.failure("HTTP 401: unauthorized"), LLMResult.failure("HTTP 401: unauthorized")]
    )
    runner = GenerationRunner(models=_MODELS, params=_PARAMS, adapter_factory=lambda k, e: adapter)
    exp = runner.run_experiment(
        "B", model_keys=["m"], task_ids=["B1"], edition_name="agent", write=False
    )
    assert exp.task_results == []  # ни одного валидного хода — пара не пишется, resume повторит
    # …но след в эксперименте остаётся: какая пара и почему
    assert [(f["task_id"], f["model"]) for f in exp.stand_failures] == [("B1", "m")]
    assert "401" in exp.stand_failures[0]["error"]


def test_runner_agent_rejects_model_without_tools():
    runner = GenerationRunner(models=_MODELS, params=_PARAMS, adapter_factory=lambda k, e: None)
    with pytest.raises(ValueError, match="supports_tools"):
        runner.run_experiment(
            "B", model_keys=["plain"], task_ids=["B1"], edition_name="agent", write=False
        )


def test_runner_agent_needs_agent_edition():
    runner = GenerationRunner(
        models=_MODELS, params=_PARAMS, agent="builtin", adapter_factory=lambda k, e: None
    )
    with pytest.raises(ValueError, match="mode: agent"):
        runner.run_experiment("B", model_keys=["m"], task_ids=["B1"], write=False)


def test_core_fingerprint_unchanged_without_agent():
    from harness import subject as subj

    m = subj.Manifest(model="m")
    ident = subj.subject_identity(m, _MODELS["m"], _PARAMS, {"name": "spec"}, {})
    assert ident["agent"] is None  # у прежних испытуемых отпечаток не сдвинулся


# ── скиллы во встроенном цикле (этап 7б, «без оболочки») ────────────────────


def _layer(tmp_path):
    from harness.skills import Materialized

    for name, head in (
        ("epf-build", "description: Собрать обработку\n  из исходников"),
        ("db-load-dt", "description: Загрузить DT\ndisable-model-invocation: true"),
    ):
        d = tmp_path / name
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\n{head}\n---\nТело {name}", encoding="utf-8"
        )
        (d / "scripts" / "run.ps1").write_text("Write-Host 1", encoding="utf-8")
    (tmp_path / "секрет.txt").write_text("вне скилла", encoding="utf-8")
    return Materialized(tmp_path, "a" * 40, ["db-load-dt", "epf-build"], "t" * 16)


def test_builtin_skills_in_prompt_and_tool(tmp_path):
    calls = [
        _tc("1", "skill", name="epf-build"),
        _tc("2", "skill", name="epf-build", file="scripts/run.ps1"),
        _tc("3", "skill", name="epf-build", file="../секрет.txt"),
        _tc("4", "skill", name="db-load-dt"),
    ]
    chat = Script([_res(tool_calls=calls), _res(content=CODE)])
    setup = _setup(chat, FakeProvider())
    setup.skills = _layer(tmp_path)
    out = run_agent(BuiltinLoopAgent(), setup, TASK, AgentBudget())
    assert out.answer == CODE and not out.invalid
    system = chat.calls[0]["messages"][0].content
    assert system.startswith("Система") and "- epf-build: Собрать обработку из исходников" in system
    assert "db-load-dt" not in system  # disable-model-invocation — модель его не видит
    names = [t["function"]["name"] for t in chat.calls[0]["tools"]]
    assert names == ["object", "skill"]
    replies = [m.content for m in chat.calls[1]["messages"] if m.role == "tool"]
    assert "Тело epf-build" in replies[0]
    assert replies[1] == "Write-Host 1"  # текст файла — да, исполнения — нет
    assert replies[2].startswith("ошибка") and "вне каталога" in replies[2]
    assert replies[3].startswith("ошибка") and "нет в списке" in replies[3]
    # вызовы skill — в журнале и в бюджете, как любые
    assert out.tool_calls == 4 and out.journal[0] == ["skill", {"name": "epf-build"}]


def test_builtin_skills_without_navigator(tmp_path):
    chat = Script([_res(tool_calls=[_tc("1", "skill", name="epf-build")]), _res(content=CODE)])
    setup = _setup(chat)
    setup.skills = _layer(tmp_path)
    out = run_agent(BuiltinLoopAgent(), setup, TASK, AgentBudget())
    assert not out.invalid and [t["function"]["name"] for t in chat.calls[0]["tools"]] == ["skill"]


def test_builtin_without_skills_has_no_skill_tool():
    chat = Script([_res(content=CODE)])
    run_agent(BuiltinLoopAgent(), _setup(chat, FakeProvider()), TASK, AgentBudget())
    assert [t["function"]["name"] for t in chat.calls[0]["tools"]] == ["object"]
    assert chat.calls[0]["messages"][0].content == "Система"


def test_builtin_skill_tool_name_clash_is_invalid(tmp_path):
    class Clash(FakeProvider):
        def tools(self):
            return [{"type": "function", "function": {"name": "skill", "parameters": {}}}]

    setup = _setup(Script([]), Clash())
    setup.skills = _layer(tmp_path)
    out = run_agent(BuiltinLoopAgent(), setup, TASK, AgentBudget())
    assert out.invalid and "skill" in out.error
