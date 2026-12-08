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
