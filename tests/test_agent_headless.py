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


def test_dsh_partial_stream_keeps_journal_and_skips_torn_line():
    output = "\n".join(
        [
            json.dumps({"type": "tool_call", "tool": "gyrfalcon_find", "input": {"q": 1}}),
            json.dumps({"type": "status", "phase": "step_end", "usage": {"inputTokens": 7}}),
            '{"type": "tool_call", "tool": "bash", "inp',  # оборвано на kill
        ]
    )
    result = DeepSeekHarnessAgent()._partial(output)
    assert result.journal == [["gyrfalcon_find", {"q": 1}]] and result.turns == 1
    assert result.tokens_input == 7 and result.answer == "" and result.stopped_by == ""


def test_timeout_keeps_what_agent_printed(tmp_path):
    """Обрыв по времени не стирает журнал: адаптер дочитывает вывод убитого процесса."""
    import os
    import sys

    from harness.agents.base import AgentBudget

    script = tmp_path / "slow_agent.py"
    script.write_text(
        "import json, sys, time\n"
        "print(json.dumps({'type': 'tool_call', 'tool': 'gyrfalcon_find', 'input': {}}), flush=True)\n"
        "print(json.dumps({'type': 'status', 'phase': 'step_end', 'usage': {'outputTokens': 3}}),"
        " flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    agent = DeepSeekHarnessAgent()
    agent.command = [sys.executable, str(script)]
    agent.workspace = tmp_path
    agent.env = dict(os.environ)
    agent.secret = None
    agent._launch = lambda budget: ([], None)
    agent.wait(AgentBudget(wall_s=3))
    out = agent.outcome
    assert out.stopped_by == "budget:wall" and not out.invalid
    assert out.journal == [["gyrfalcon_find", {}]] and out.turns == 1 and out.tokens_output == 3
    assert out.elapsed < 50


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


# ── реалистичный трек в полной среде (11.12.2026) ────────────────────────────
def test_full_headless_collects_candidate_tree_and_names_base_project(tmp_path):
    from harness.agents.base import AgentTask

    agent = ZCodeAgent()
    agent.full, agent.hint, agent.workspace = True, "проект «{project}»", tmp_path
    agent.setup = type("S", (), {"tools": object()})()
    task = AgentTask(id="4.1", category="real", prompt="Форма", project="bp30", collect="candidate")
    agent.submit(task)
    assert agent.prompt.endswith("проект «bp30»")
    cand = tmp_path / "candidate"
    (cand / "Catalogs").mkdir(parents=True)
    (cand / "Configuration.xml").write_text("<cfg/>", encoding="utf-8")
    (cand / "Catalogs" / "Склады.xml").write_text("<cat/>", encoding="utf-8")
    (cand / "pic.png").write_bytes(b"\x89PNG\xff\xfe")
    (tmp_path / "notes.md").write_text("вне сдачи", encoding="utf-8")
    agent.outcome = AgentOutcome(answer="готово")
    out = agent.collect()
    assert out.files == {"Configuration.xml": "<cfg/>", "Catalogs/Склады.xml": "<cat/>"}
    assert out.files_skipped == ["pic.png (не текст UTF-8)"]


def test_bare_headless_refuses_file_delivery():
    import pytest

    from harness.agents.base import AgentTask

    agent = DeepSeekHarnessAgent()
    agent.full = False
    with pytest.raises(ValueError, match="полной среды"):
        agent.submit(AgentTask(id="2.1", category="real", prompt="x", collect="candidate"))


def test_safe_relpath_keeps_inside():
    from harness.agents.base import safe_relpath

    assert safe_relpath("candidate") == "candidate"
    assert safe_relpath("a\\b/./c") == "a/b/c"
    assert safe_relpath("../x") is None
    assert safe_relpath("C:/x") is None
    assert safe_relpath("") is None


def _fake_subject(monkeypatch, files, *, invalid=False):
    from harness import subject as subj
    from harness.navigators import registry as nav_registry

    started = []

    def fake_run(agent, setup, task, budget):
        started.append((setup, task))
        return AgentOutcome(answer="сделано", files=files, invalid=invalid)

    closed = []

    class Prov:
        def close(self):
            closed.append(True)

    monkeypatch.setattr(real_task, "run_agent", fake_run)
    monkeypatch.setattr(real_task.registry, "identity", lambda _: {"version": "test"})
    monkeypatch.setattr(real_task.registry, "make_agent", lambda cfg: object())
    monkeypatch.setattr(subj, "navigator_identity", lambda nav: {"name": nav["name"]})
    monkeypatch.setattr(nav_registry, "make_provider", lambda nav, proj, spec: Prov())
    monkeypatch.setattr(real_task, "_check_project", lambda nav, proj: None)
    return started, closed


SUBJECT = "subjects/glm53flash-gyrfalcon-ours-zcode.yaml"


def test_full_generation_writes_extension_tree_and_fingerprint(tmp_path, monkeypatch):
    from harness.execute.onec.realistic import tree_sha256

    case = tmp_path / "task.md"
    case.write_text("Заявка 2.1", encoding="utf-8")
    files = {
        "Configuration.xml": "<Configuration><Properties><Name>ПризмаМета</Name></Properties>"
        "</Configuration>",
        "Catalogs/Валюты.xml": "<cat/>",
        "../escape.xml": "<x/>",
        "catalogs/валюты.xml": "<дубль/>",
    }
    started, closed = _fake_subject(monkeypatch, files)
    monkeypatch.setattr(real_task, "_materialize_skills", lambda m, cfg, ident: (None, None))
    out = tmp_path / "out"
    assert real_task.generate_candidate(case, out, subject=SUBJECT, project="bp30")
    setup, task = started[0]
    assert task.project == "bp30" and task.collect == "candidate" and task.prompt == "Заявка 2.1"
    assert setup.tools is not None and setup.navigator["name"] == "gyrfalcon"
    assert closed == [True]
    report = json.loads((out / "generation.json").read_text(encoding="utf-8"))
    assert report["status"] == "ready" and report["extension"] == "ПризмаМета"
    assert report["navigator_project"] == "bp30" and len(report["subject_fingerprint"]) > 0
    assert report["candidate_skipped"] == [
        "../escape.xml (путь вне каталога)",
        "catalogs/валюты.xml (совпадает с другим файлом без учёта регистра)",
    ]
    assert (out / "candidate/Catalogs/Валюты.xml").read_text(encoding="utf-8") == "<cat/>"
    assert report["candidate_sha256"] == tree_sha256(out / "candidate")
    assert not (tmp_path / "escape.xml").exists()
    # поля, которые читает real-run --generation
    assert {"identity", "requested_model", "budget", "task_sha256"} <= set(report)


def test_full_generation_wall_budget_overrides_agent_and_is_recorded(tmp_path, monkeypatch):
    case = tmp_path / "task.md"
    case.write_text("Заявка", encoding="utf-8")
    budgets = []
    _fake_subject(monkeypatch, {})
    inner = real_task.run_agent
    monkeypatch.setattr(
        real_task, "run_agent", lambda a, s, t, b: (budgets.append(b), inner(a, s, t, b))[1]
    )
    monkeypatch.setattr(real_task, "_materialize_skills", lambda m, cfg, ident: (None, None))
    out = tmp_path / "out"
    real_task.generate_candidate(case, out, subject=SUBJECT, project="bp30", wall_s=1200)
    assert budgets[0].wall_s == 1200
    report = json.loads((out / "generation.json").read_text(encoding="utf-8"))
    assert report["budget"]["wall_s"] == 1200  # идёт в отпечаток real-run


def test_full_generation_without_configuration_is_no_candidate(tmp_path, monkeypatch):
    case = tmp_path / "task.md"
    case.write_text("Заявка", encoding="utf-8")
    _fake_subject(monkeypatch, {"Catalogs/Валюты.xml": "<cat/>"})
    monkeypatch.setattr(real_task, "_materialize_skills", lambda m, cfg, ident: (None, None))
    out = tmp_path / "out"
    assert not real_task.generate_candidate(case, out, subject=SUBJECT, project="bp30")
    report = json.loads((out / "generation.json").read_text(encoding="utf-8"))
    assert report["status"] == "no_candidate" and report["candidate_sha256"] is None


def test_full_generation_stand_failure_is_stand_error(tmp_path, monkeypatch):
    case = tmp_path / "task.md"
    case.write_text("Заявка", encoding="utf-8")
    _fake_subject(monkeypatch, {}, invalid=True)
    monkeypatch.setattr(real_task, "_materialize_skills", lambda m, cfg, ident: (None, None))
    out = tmp_path / "out"
    assert not real_task.generate_candidate(case, out, subject=SUBJECT, project="bp30")
    report = json.loads((out / "generation.json").read_text(encoding="utf-8"))
    assert report["status"] == "stand_error"


def test_full_generation_refuses_spec_navigator(tmp_path):
    import pytest

    case = tmp_path / "task.md"
    case.write_text("Заявка", encoding="utf-8")
    manifest = tmp_path / "spec-agent.yaml"
    manifest.write_text(
        "model: glm53_flash_litellm\nnavigator: spec\nedition: agent\nagent: zcode-full\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="MCP-навигатор"):
        real_task.generate_candidate(case, tmp_path / "out", subject=manifest, project="bp30")
    assert not (tmp_path / "out").exists()


def test_cli_real_generate_profiles_do_not_mix(tmp_path):
    import argparse

    from harness.cli import cmd_real_generate

    def ns(**kw):
        base = dict(task=tmp_path / "t.md", out=tmp_path / "o", subject=None, project=None)
        base.update(template=None, agent=None, model=None, wall_s=None)
        base.update(kw)
        return argparse.Namespace(**base)

    assert cmd_real_generate(ns(subject=SUBJECT, agent="dsh", project="bp30")) == 2
    assert cmd_real_generate(ns(subject=SUBJECT)) == 2  # без --project
    assert cmd_real_generate(ns(agent="dsh", model="glm53_flash_litellm")) == 2  # без шаблона
    # предел времени — только полной среде и только положительный
    assert cmd_real_generate(ns(agent="dsh", model="m", template=tmp_path, wall_s=1200)) == 2
    assert cmd_real_generate(ns(subject=SUBJECT, project="bp30", wall_s=0)) == 2
    assert not (tmp_path / "o").exists()


class _Client:
    reply = (
        '{"columns":["project","modules"],"rows":[["B12",3],["bp-index",18230],["empty",0]]}',
        False,
    )

    def __init__(self, url, timeout=60):
        pass

    def call_tool(self, name, arguments):
        assert name == "list_projects"
        return self.reply

    def close(self):
        pass


def test_project_check_requires_existing_nonempty_index(monkeypatch):
    import pytest

    from harness.navigators import mcp

    monkeypatch.setattr(mcp, "McpClient", _Client)
    nav = {"name": "gyrfalcon", "url": "http://nav/mcp"}
    real_task._check_project(nav, "bp-index")
    with pytest.raises(ValueError, match="нет проекта 'bp30'"):
        real_task._check_project(nav, "bp30")
    with pytest.raises(ValueError, match="пуст"):
        real_task._check_project(nav, "empty")
    with pytest.raises(ValueError, match="navigators/probes/чужой.yaml"):
        real_task._check_project({"name": "чужой", "url": "x"}, "bp-index")


def test_identity_probe_runs_on_task_project_without_touching_registry():
    from harness.navigators import registry as nav_registry

    nav = nav_registry.load("gyrfalcon")
    moved = real_task._probe_on_project(nav, "bp-index")
    assert moved["identity_probe"]["arguments"]["project"] == "bp-index"
    assert nav["identity_probe"]["arguments"]["project"] == "B12"


def test_read_tree_skips_links_out_of_delivery(tmp_path):
    import os

    import pytest

    from harness.agents.base import read_tree

    secret = tmp_path / "secret.env"
    secret.write_text("KEY=1", encoding="utf-8")
    cand = tmp_path / "candidate"
    cand.mkdir()
    (cand / "Configuration.xml").write_text("<cfg/>", encoding="utf-8")
    try:
        os.symlink(secret, cand / "leak.xml")
    except OSError:
        pytest.skip("символические ссылки недоступны без прав")
    out = AgentOutcome()
    read_tree(cand, out)
    assert out.files == {"Configuration.xml": "<cfg/>"}
    assert out.files_skipped == ["leak.xml (ссылка)"]
