"""Этап 8а: новый агент подключается без правки кода харнесса — yaml и файл адаптера в каталоге агентов.

Проверяется: адаптер из файла рядом с yaml и из модуля; полный путь через GenerationRunner (ход, запись
пары, отпечаток — ссылка и хэш файла адаптера, правка файла меняет отпечаток); что харнесс спрашивает у
адаптера (accepts_manifest_tools, identity) вместо проверки вида по имени; отказы на кривом реестре;
и что у трёх поставляемых агентов отпечаток не сдвинулся (kind — псевдоним, а не перевод на adapter).
"""

from __future__ import annotations

import textwrap

import pytest

from harness.agents import AgentAdapter, AgentBudget, AgentSetup, AgentTask, run_agent
from harness.agents import registry as agent_registry
from harness.agents.bismarck import BismarckAgent
from harness.agents.builtin import BuiltinLoopAgent
from harness.agents.opencode import OpencodeAgent
from harness.generate.run import GenerationRunner
from harness.generate.types import LLMResult
from harness.loaders import ModelAccess, ModelEntry

CODE = "```bsl\nФункция ПолучитьОстатки() Экспорт\nКонецФункции\n```"

# Агент «эхо»: один вызов модели через канал призмы, ответ модели — итог хода. Ни строки харнесса о нём.
ECHO_PY = textwrap.dedent(
    """
    from harness.agents import AgentAdapter, AgentOutcome


    class EchoAgent(AgentAdapter):
        name = "echo"

        @classmethod
        def identity(cls, cfg):
            return {"server": "echo@" + str(cfg.get("version", "0"))}

        def submit(self, task):
            self.task = task

        def wait(self, budget):
            r = self.setup.chat(
                [{"role": "system", "content": self.task.system},
                 {"role": "user", "content": self.task.prompt}],
                max_tokens=budget.max_tokens,
            )
            self.result = r

        def collect(self):
            r = self.result
            return AgentOutcome(
                answer=r.content or "",
                turns=1,
                tokens_input=r.tokens_input,
                tokens_output=r.tokens_output,
                answered_by=r.model_used or "",
                stopped_by="answer",
            )
    """
)

ECHO_YAML = textwrap.dedent(
    """
    name: echo
    adapter: echo_agent.py:EchoAgent
    version: 7
    budget:
      wall_s: 30
    """
)


@pytest.fixture
def agents_dir(tmp_path, monkeypatch):
    d = tmp_path / "agents"
    d.mkdir()
    (d / "echo_agent.py").write_text(ECHO_PY, encoding="utf-8")
    (d / "echo.yaml").write_text(ECHO_YAML, encoding="utf-8")
    monkeypatch.setattr(agent_registry, "AGENTS_DIR", d)
    return d


def _res(content):
    return LLMResult(
        success=True,
        content=content,
        tokens_input=11,
        tokens_output=7,
        tokens_total=18,
        model_used="m",
    )


# ── реестр ──────────────────────────────────────────────────────────────────


def test_adapter_from_file_next_to_yaml(agents_dir):
    cfg = agent_registry.load("echo")
    agent = agent_registry.make_agent(cfg)
    assert isinstance(agent, AgentAdapter) and type(agent).__name__ == "EchoAgent"
    assert agent_registry.adapter_class(cfg).accepts_manifest_tools is False  # умолчание контракта

    out = run_agent(
        agent,
        AgentSetup(config=cfg, chat=lambda messages, **kw: _res(CODE)),
        AgentTask(id="B1", category="B", prompt="Задача"),
        agent_registry.budget(cfg, 100),
    )
    assert out.answer == CODE and not out.invalid and out.tokens_input == 11


def test_adapter_from_module(tmp_path):
    (tmp_path / "x.yaml").write_text(
        "adapter: harness.agents.builtin:BuiltinLoopAgent\n", encoding="utf-8"
    )
    cfg = agent_registry.load("x", agents_dir=tmp_path)
    assert isinstance(agent_registry.make_agent(cfg), BuiltinLoopAgent)
    # ссылка — в отпечаток; файла у модульного адаптера нет, хэша тоже
    assert agent_registry.identity(cfg) == {"adapter": "harness.agents.builtin:BuiltinLoopAgent"}


def test_kind_aliases_keep_their_adapters_and_identity():
    assert isinstance(agent_registry.make_agent(agent_registry.load("builtin")), BuiltinLoopAgent)
    assert isinstance(agent_registry.make_agent(agent_registry.load("bismarck")), BismarckAgent)
    assert isinstance(agent_registry.make_agent(agent_registry.load("docicod")), OpencodeAgent)
    # встроенному циклу сообщать нечего — как до этапа 8а; ключа adapter у псевдонимов нет
    assert agent_registry.identity(agent_registry.load("builtin")) == {}
    # сервисы манифеста — только встроенному циклу (прежняя проверка run.py, теперь атрибутом)
    assert BuiltinLoopAgent.accepts_manifest_tools
    assert not BismarckAgent.accepts_manifest_tools and not OpencodeAgent.accepts_manifest_tools


@pytest.mark.parametrize(
    ("yaml_text", "files", "match"),
    [
        ("kind: робот\n", {}, "неизвестен"),
        ("adapter: a.py:A\nkind: builtin\n", {}, "одно из двух"),
        ("adapter: нет.py:A\n", {}, "файла адаптера нет"),
        ("adapter: a.py\n", {}, "файл.py:Класс"),
        ("adapter: a.py:A\n", {"a.py": "class A:\n    pass\n"}, "не подкласс AgentAdapter"),
        ("adapter: a.py:Нет\n", {"a.py": "x = 1\n"}, "не подкласс AgentAdapter"),
        ("adapter: a.py:A\n", {"a.py": "raise RuntimeError('сломан')\n"}, "сломан"),
        ("adapter: нет_такого_модуля:A\n", {}, "не загружается"),
    ],
)
def test_bad_registry_refused_at_load(tmp_path, yaml_text, files, match):
    (tmp_path / "bad.yaml").write_text(yaml_text, encoding="utf-8")
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        agent_registry.load("bad", agents_dir=tmp_path)


# ── полный путь через GenerationRunner ──────────────────────────────────────

_MODELS = {
    "m": ModelEntry(
        id="test/m",
        name="M",
        vendor="v",
        access=ModelAccess(adapter="openrouter"),
        capabilities={"supports_seed": False, "supports_tools": True},
    ),
}
_PARAMS = {"max_tokens": 4096, "concurrency": 1, "model_params": {"m": {"runs": 1}}}


class Channel:
    name = "scripted"

    def __init__(self):
        self.calls = 0

    def chat(self, model_id, messages, **kw):
        self.calls += 1
        return _res(CODE)


def _run(agents_dir):
    ch = Channel()
    runner = GenerationRunner(
        models=_MODELS, params=_PARAMS, agent="echo", adapter_factory=lambda k, e: ch
    )
    exp = runner.run_experiment(
        "B", model_keys=["m"], task_ids=["B1"], edition_name="agent", write=False
    )
    return exp, ch


def test_runner_runs_plugged_agent(agents_dir):
    exp, ch = _run(agents_dir)
    tr = exp.task_results[0]
    assert ch.calls == 1
    assert [r.response for r in tr.runs] == [CODE]
    assert all(r.success and r.agent == "echo" for r in tr.runs)
    ident = exp.subjects["m"]["identity"]["agent"]
    assert (
        ident["name"] == "echo" and ident["registry"]
    )  # хэш yaml — из того же каталога, что реестр
    assert ident["server"] == "echo@7"  # identity адаптера
    assert ident["adapter"] == "echo_agent.py:EchoAgent" and len(ident["adapter_sha256"]) == 64


def test_adapter_code_is_part_of_subject(agents_dir):
    fp1 = _run(agents_dir)[0].subjects["m"]["fingerprint"]
    assert (
        _run(agents_dir)[0].subjects["m"]["fingerprint"] == fp1
    )  # тот же испытуемый — тот же отпечаток
    py = agents_dir / "echo_agent.py"
    py.write_text(py.read_text(encoding="utf-8") + "\n# правка адаптера\n", encoding="utf-8")
    assert _run(agents_dir)[0].subjects["m"]["fingerprint"] != fp1  # yaml тот же, код другой


def test_manifest_tools_refused_for_agent_with_own_mcp(agents_dir):
    runner = GenerationRunner(
        models=_MODELS,
        params=_PARAMS,
        agent="echo",
        tools=["run-code"],
        adapter_factory=lambda k, e: Channel(),
    )
    with pytest.raises(ValueError, match="только встроенному циклу"):
        runner.run_experiment(
            "B", model_keys=["m"], task_ids=["B1"], edition_name="agent", write=False
        )


def test_budget_from_plugged_yaml(agents_dir):
    b = agent_registry.budget(agent_registry.load("echo"), 123)
    assert b == AgentBudget(wall_s=30, max_tokens=123)
