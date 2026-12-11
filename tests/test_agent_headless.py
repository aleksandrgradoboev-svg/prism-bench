from __future__ import annotations

import json
from pathlib import Path

from harness.agents import real_task
from harness.agents.base import AgentOutcome
from harness.agents.headless import DeepSeekHarnessAgent, ZCodeAgent, _env


def test_dsh_collects_structured_reason_and_usage():
    output = "\n".join(
        map(
            json.dumps,
            [
                {"type": "tool_call", "tool": "example", "input": {"value": 1}},
                {
                    "type": "status",
                    "phase": "step_end",
                    "usage": {"inputTokens": 10, "outputTokens": 5},
                },
                {"type": "final", "reason": {"kind": "completed"}, "text": "answer"},
            ],
        )
    )
    result = DeepSeekHarnessAgent()._result(output)
    assert (result.answer, result.finish_reason, result.turns, result.tool_calls) == (
        "answer",
        "completed",
        1,
        1,
    )
    assert (result.tokens_input, result.tokens_output) == (10, 5)


def test_zcode_collects_usage_without_discarding_reasoning_and_cache():
    result = ZCodeAgent()._result(
        json.dumps(
            {
                "response": "answer",
                "usage": {
                    "modelRequestCount": 1,
                    "inputTokens": 10,
                    "outputTokens": 5,
                    "reasoningTokens": 3,
                    "cacheReadTokens": 2,
                    "cacheWriteTokens": 1,
                },
            }
        )
    )
    assert (result.answer, result.turns, result.tokens_input, result.tokens_output) == (
        "answer",
        1,
        10,
        5,
    )
    assert (result.tokens_cached, result.tokens_reasoning) == (2, 3)


def test_dsh_full_env_gets_navigator_skills_and_hint(tmp_path, monkeypatch):
    import yaml

    from harness.agents import registry
    from harness.agents.base import AgentBudget, AgentSetup, AgentTask
    from harness.loaders import load_generation
    from harness.skills import Materialized

    entry_js = tmp_path / "bin.js"
    entry_js.write_text("", encoding="utf-8")
    monkeypatch.setenv("PRISM_DSH_ENTRY", str(entry_js))
    monkeypatch.setenv("PRISM_AGENT_NODE", str(entry_js))
    monkeypatch.setenv("LITELLM_API_KEY", "k")
    monkeypatch.setenv("LITELLM_BASE_URL", "https://gw.example/v1")
    monkeypatch.setenv("PRISM_NAVIGATOR_URL", "http://navigator:8788/mcp")
    layer_dir = tmp_path / "layer"
    for name in ("db-create", "gyrfalcon"):
        (layer_dir / name).mkdir(parents=True)
        (layer_dir / name / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")
    (layer_dir / ".prism-skills.json").write_text("{}", encoding="utf-8")
    v8 = tmp_path / "v8.json"
    v8.write_text('{"v8path": "C:/1cv8t.exe"}', encoding="utf-8")
    cfg = registry.load("dsh-full")
    cfg["skills"] = {**cfg["skills"], "v8_project": str(v8)}
    entry = load_generation().models["glm53_flash_litellm"]
    agent = registry.make_agent(cfg)
    agent.prepare(
        AgentSetup(
            config=cfg,
            model_key="glm53_flash_litellm",
            model_api_id=entry.api_id,
            model_entry=entry,
            tools=object(),  # B/T: навигатор у харнесса есть — подсказка проекта нужна
            skills=Materialized(
                dir=layer_dir, commit="c" * 40, names=["db-create", "gyrfalcon"], tree="t"
            ),
        )
    )
    try:
        agent.start()
        agent.submit(AgentTask(id="B12", category="B", prompt="Задача"))
        args, stdin = agent._launch(AgentBudget(wall_s=600, max_tokens=1000))
        skills = agent.workspace / ".dsh" / "skills"
        assert sorted(p.name for p in skills.iterdir()) == ["db-create", "gyrfalcon"]
        assert (agent.workspace / ".v8-project.json").is_file()
        assert "проект «B12»" in stdin
        patch = yaml.safe_load((agent.root / "prism.patch.yml").read_text(encoding="utf-8"))
        mcp = patch[0]["insert"][0]
        assert mcp["name"] == "@deepseek-ai/dsh-mcp-client"
        assert mcp["config"]["url"] == "http://navigator:8788/mcp"
        assert mcp["config"]["failOnStartupError"] is True
        disabled = {p["id"] for p in patch if p.get("disabled")}
        assert {"tool-pwsh", "tool-fs", "tool-skill"}.isdisjoint(disabled)
        assert {"tool-web", "session-telemetry-otel"} <= disabled
        assert args[args.index("--permission-mode") + 1] == "workspace-write"
    finally:
        agent.teardown()


def test_dsh_bare_profile_still_refuses_navigator(tmp_path, monkeypatch):
    import pytest

    from harness.agents import registry
    from harness.agents.base import AgentSetup
    from harness.loaders import load_generation

    entry_js = tmp_path / "bin.js"
    entry_js.write_text("", encoding="utf-8")
    monkeypatch.setenv("PRISM_DSH_ENTRY", str(entry_js))
    monkeypatch.setenv("PRISM_AGENT_NODE", str(entry_js))
    monkeypatch.setenv("LITELLM_API_KEY", "k")
    cfg = registry.load("dsh")
    entry = load_generation().models["glm53_flash_litellm"]
    with pytest.raises(ValueError, match="не поддерживает навигатор"):
        registry.make_agent(cfg).prepare(
            AgentSetup(
                config=cfg, model_key="x", model_api_id="x", model_entry=entry, tools=object()
            )
        )


def test_cli_env_uses_independent_home_without_model_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_API_KEY", "outside")
    environment = _env(tmp_path)
    assert environment["HOME"] == environment["USERPROFILE"] == str(tmp_path / "home")
    assert environment["TEMP"] == str(tmp_path / "temp")
    assert "LITELLM_API_KEY" not in environment


def test_real_generation_copies_xml_and_uses_only_model_module(tmp_path, monkeypatch):
    case = tmp_path / "task.md"
    case.write_text("Заявка", encoding="utf-8")
    template = tmp_path / "template"
    module = Path("CommonModules/Test/Ext/Module.bsl")
    (template / module).parent.mkdir(parents=True)
    (template / "Configuration.xml").write_text("<config/>", encoding="utf-8")
    (template / "CommonModules/Test.xml").write_text("<module/>", encoding="utf-8")
    (template / module).write_text("эталон", encoding="utf-8")

    started = []

    def fake_run(agent, setup, task, budget):
        started.append(task)
        return AgentOutcome(answer="```bsl\nФункция Test() Экспорт\nКонецФункции\n```")

    monkeypatch.setattr(real_task, "run_agent", fake_run)
    monkeypatch.setattr(real_task.registry, "identity", lambda _: {"version": "test"})
    target = tmp_path / "output"
    assert real_task.generate_module(
        case, template, target, agent_name="dsh", model_key="glm53_flash_litellm"
    )
    assert len(started) == 1 and started[0].prompt == "Заявка"
    candidate = target / "candidate"
    assert (candidate / module).read_text(
        encoding="utf-8-sig"
    ) == "Функция Test() Экспорт\nКонецФункции\n"
    assert (candidate / "Configuration.xml").read_text(encoding="utf-8") == "<config/>"
    assert (template / module).read_text(encoding="utf-8") == "эталон"


def test_zcode_full_stream_journal_and_denials():
    agent = ZCodeAgent()
    agent.full = True
    agent.workspace = Path("x/workspace")
    lines = [
        {
            "type": "tool.updated",
            "payload": {
                "kind": "scheduled",
                "toolCallId": "1",
                "toolName": "mcp__gyrfalcon__find",
                "input": {"project": "B12"},
            },
        },
        {
            "type": "tool.updated",
            "payload": {"kind": "started", "toolCallId": "1", "toolName": "mcp__gyrfalcon__find"},
        },
        {"type": "permission.resolved", "payload": {"decision": "deny", "reason": "no client"}},
        {"type": "permission.resolved", "payload": {"decision": "allow"}},
        {
            "type": "result",
            "response": "модуль",
            "usage": {"inputTokens": 10, "outputTokens": 2, "modelRequestCount": 3},
        },
    ]
    out = agent._result("\n".join(json.dumps(x) for x in lines) + "\nне json\n")
    assert out.answer == "модуль"
    assert out.journal == [
        ["mcp__gyrfalcon__find", {"project": "B12"}],
        ["permission.denied", "no client"],
    ]
    assert out.tool_calls == 2 and out.turns == 3
