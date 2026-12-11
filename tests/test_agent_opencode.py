"""Адаптер opencode / DoC&coD (НАШЕ, этап 6д) — офлайн, на поддельном сервере с настоящим HTTP.

Проверяется: шаги контракта против API opencode 1.19.4 (сессия в своём каталоге хода, вопрос в рамке с проектом
навигатора, режим и модель, опрос до простоя, ответ на разрешение «once» и на вопрос агента политикой,
итог, токены и журнал из сообщений, удаление сессии и экземпляра каталога), исходы (ошибка провайдера —
invalid, предел времени — abort и не invalid, сервер недоступен — invalid), задача без навигатора, версии для
отпечатка и то, что время хода равно бюджету встроенного цикла.
"""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from harness.agents import AgentBudget, AgentSetup, AgentTask, run_agent
from harness.agents import registry as agent_registry
from harness.agents.base import NO_ANSWER
from harness.agents.opencode import OpencodeAgent, OpencodeError, identity

CODE = "```bsl\nФункция Ф() Экспорт\nКонецФункции\n```"
PLUGIN = "file:///C:/docicod/ext/docicod.docicod-vscode-2.1.44/plugin/plugin-loop-guard.js"
LAYER = ["db-create", "epf-build"]
OWN_SKILLS = [
    {
        "name": "grill-me",
        "description": "Допрос",
        "location": "C:\\ext\\grill-me\\SKILL.md",
        "content": "тело",
    },
    {
        "name": "customize-opencode",
        "description": "Настройка",
        "location": "<built-in>",
        "content": "встроенный",
    },
]


def _assistant(parts, error=None):
    info = {
        "role": "assistant",
        "modelID": "glm-5.3-flash",
        "finish": "stop",
        "time": {"completed": 1},
    }
    if error:
        info["error"] = error
    return {"info": info, "parts": parts}


STEP = {
    "type": "step-finish",
    "tokens": {"input": 900, "output": 120, "reasoning": 40, "cache": {"read": 300}},
}
OK_MESSAGES = [
    {"info": {"role": "user"}, "parts": [{"type": "text", "text": "…"}]},
    _assistant(
        [
            {"type": "step-start"},
            {
                "type": "tool",
                "tool": "gyrfalcon_object",
                "state": {
                    "status": "completed",
                    "input": {"project": "B12", "name": "Контрагенты"},
                },
            },
            STEP,
        ]
    ),
    _assistant(
        [
            {"type": "step-start"},
            {"type": "text", "text": "служебное", "synthetic": True},
            {"type": "text", "text": CODE},
            STEP,
        ]
    ),
]


class Fake:
    """Поддельный opencode. busy — сколько опросов статуса сессия занята (None — всегда)."""

    def __init__(
        self,
        messages=OK_MESSAGES,
        busy=2,
        ask=False,
        v2=True,
        shell_ok=True,
        sees=None,
        mcp="connected",
        heal=True,
        mcp_after=None,
        files=None,
    ):
        self.messages, self.busy, self.ask = messages, busy, ask
        # файлы каталога хода для GET /file и /file/content: путь a/b → текст (None — двоичный)
        self.files = files or {}
        # навигатор агента в каталоге хода: статус до вопроса; heal — переподключение помогает;
        # mcp_after — статус после вопроса (навигатор отвалился посреди хода)
        self.mcp, self.heal, self.mcp_after = mcp, heal, mcp_after
        self.connects = 0
        self.v2, self.shell_ok = v2, shell_ok
        self.calls: list[tuple[str, str, dict, dict | None]] = []
        self.prompted = False
        self.perm_done = self.q_done = False
        self.shell: list[str] = []
        # имена скиллов, которые «увидит» сервер в каталоге хода после копирования (None — все из слоя)
        self.sees = sees
        self.delivered: list[str] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # тишина в выводе тестов
                pass

            def _send(self, code, body=None):
                data = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
                self.send_response(code)
                if body is not None:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _req(self, method):
                u = urlsplit(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                fake.calls.append((method, u.path, q, body))
                return u.path, q, body

            def do_GET(self):  # noqa: N802
                path, q, _ = self._req("GET")
                if path == "/global/health":
                    return self._send(200, {"healthy": True, "version": "1.19.4"})
                if path == "/config":
                    return self._send(200, {"plugin": [PLUGIN]})
                if path == "/skill":
                    extra = [{"name": n, "description": "", "content": ""} for n in fake.delivered]
                    return self._send(200, OWN_SKILLS + (extra if q.get("directory") else []))
                if path == "/mcp":
                    st = fake.mcp_after if fake.prompted and fake.mcp_after else fake.mcp
                    return self._send(200, {"gyrfalcon": {"status": st}} if st else {})
                if path == "/session/status":
                    busy = fake.prompted and (fake.busy is None or fake.busy > 0)
                    if busy and fake.busy is not None:
                        fake.busy -= 1
                    return self._send(200, {"ses1": {"type": "busy"}} if busy else {})
                if path.startswith("/api/") and not fake.v2:  # opencode до 1.19
                    return self._send(404, {"error": "нет"})
                if path == "/api/permission/request":
                    data = []
                    if fake.ask and fake.prompted and not fake.perm_done:
                        data = [
                            {
                                "id": "per1",
                                "sessionID": "ses1",
                                "action": "bash",
                                "resources": ["ls"],
                            },
                            {"id": "per9", "sessionID": "чужая", "action": "bash", "resources": []},
                        ]
                    return self._send(200, {"location": {}, "data": data})
                if path == "/api/question/request":
                    data = []
                    if fake.ask and fake.prompted and not fake.q_done:
                        data = [
                            {
                                "id": "que1",
                                "sessionID": "ses1",
                                "questions": [{"question": "Какой проект?"}],
                            }
                        ]
                    return self._send(200, {"location": {}, "data": data})
                if path == "/file":
                    base = q.get("path", "").strip("/")
                    pre = f"{base}/" if base else ""
                    kids: dict[str, str] = {}
                    for rel in fake.files:
                        if rel.startswith(pre):
                            head, _, rest = rel[len(pre) :].partition("/")
                            kids[head] = "directory" if rest else "file"
                    if base and not kids:
                        return self._send(404, {"error": "ENOENT"})
                    nodes = [
                        {"name": k, "path": pre + k, "absolute": "", "type": t, "ignored": False}
                        for k, t in kids.items()
                    ]
                    return self._send(200, nodes)
                if path == "/file/content":
                    text = fake.files.get(q.get("path", ""), "")
                    if text is None:
                        return self._send(
                            200, {"type": "binary", "content": "", "encoding": "base64"}
                        )
                    return self._send(200, {"type": "text", "content": text})
                if path == "/session/ses1/message":
                    return self._send(200, fake.messages if fake.prompted else [])
                return self._send(404, {"error": "нет"})

            def do_POST(self):  # noqa: N802
                path, q, body = self._req("POST")
                if path == "/session":  # служебная сессия — в корне рабочих каталогов
                    root = q.get("directory") == "C:\\run\\ws"
                    return self._send(200, {"id": "root" if root else "ses1"})
                if path == "/session/root/shell":
                    fake.shell.append(body["command"])
                    if "Copy-Item" in body["command"] and fake.shell_ok:
                        fake.delivered = list(fake.sees if fake.sees is not None else LAYER)
                    # как настоящий сервер: статус completed и при ошибке команды — успех виден по выводу
                    output = "prism-shell-ok\n" if fake.shell_ok else "New-Item: Access is denied."
                    state = {"status": "completed", "output": output}
                    return self._send(200, {"parts": [{"type": "tool", "state": state}]})
                if path == "/mcp/gyrfalcon/connect":
                    fake.connects += 1
                    if fake.heal:
                        fake.mcp = "connected"
                    return self._send(200, True)
                if path == "/session/ses1/prompt_async":
                    fake.prompted = True
                    return self._send(204)
                if path == "/api/session/ses1/permission/per1/reply":
                    fake.perm_done = True
                    return self._send(204)
                if path == "/api/session/ses1/question/que1/reply":
                    fake.q_done = True
                    return self._send(204)
                if path in ("/session/ses1/abort", "/instance/dispose"):
                    fake.busy = 0
                    return self._send(200, True)
                return self._send(404, {"error": "нет"})

            def do_DELETE(self):  # noqa: N802
                path, _, _ = self._req("DELETE")
                ok = path in ("/session/ses1", "/session/root")
                return self._send(200, True) if ok else self._send(404, {})

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.srv = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def body(self, path):
        return next(b for m, p, _, b in self.calls if p == path and m == "POST")

    def query(self, method, path):
        return next(q for m, p, q, _ in self.calls if p == path and m == method)

    def paths(self, method):
        return [p for m, p, _, _ in self.calls if m == method]


def _setup(url, tools=True, skills=None):
    cfg = dict(agent_registry.load("docicod"), url=url, poll_s=0.01)
    return AgentSetup(
        config=cfg, model_api_id="glm-5.3-flash", tools=object() if tools else None, skills=skills
    )


TASK = AgentTask(id="B12", category="B", prompt="Напиши функцию", system="Рамка категории")


def test_happy_path():
    f = Fake()
    out = run_agent(OpencodeAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert not out.invalid and out.answer == CODE and out.stopped_by == "answer"
    assert out.answered_by == "glm-5.3-flash"
    assert (out.turns, out.tool_calls) == (2, 1)
    # семантика OpenAI, как у встроенного цикла: вход = input + кэш, выход = output + рассуждения
    # (на шаг: 900 + 300 кэша, 120 + 40 рассуждений; шагов два)
    assert (out.tokens_input, out.tokens_output, out.tokens_reasoning, out.tokens_cached) == (
        2400,
        320,
        80,
        600,
    )
    assert out.journal == [["gyrfalcon_object", {"project": "B12", "name": "Контрагенты"}]]
    # своя сессия в своём каталоге хода
    ws = [q for m, p, q, _ in f.calls if m == "POST" and p == "/session"][1]["directory"]
    assert ws.startswith("C:\\run\\ws\\B12-")
    body = f.body("/session/ses1/prompt_async")
    assert body["agent"] == "code"
    assert body["model"] == {"providerID": "litellm", "modelID": "glm-5.3-flash"}
    text = body["parts"][0]["text"]
    assert text.startswith("Рамка категории\n\n---\n\nНапиши функцию")
    assert "проект «B12» в навигаторе gyrfalcon" in text
    # каталог хода создан до сессии и удалён после dispose — командами оболочки сервера (служебная сессия)
    name = ws.rsplit("\\", 1)[-1]
    assert f.shell == [
        f"New-Item -ItemType Directory -Force '{name}' -ErrorAction Stop | Out-Null; 'prism-shell-ok'",
        f"Remove-Item -Recurse -Force '{name}' -ErrorAction Stop; 'prism-shell-ok'",
    ]
    posts = f.paths("POST")
    assert posts.index("/instance/dispose") < len(posts) - 1 - posts[::-1].index(
        "/session/root/shell"
    )
    # teardown: удалить сессию хода и служебные; погасить экземпляр ЭТОГО каталога
    assert f.paths("DELETE") == ["/session/root", "/session/ses1", "/session/root"]
    assert f.query("POST", "/instance/dispose")["directory"] == ws


def test_category_without_navigator_has_no_project_hint():
    f = Fake()
    out = run_agent(OpencodeAgent(), _setup(f.url, tools=False), TASK, AgentBudget(wall_s=30))
    assert not out.invalid
    assert "навигаторе" not in f.body("/session/ses1/prompt_async")["parts"][0]["text"]


def test_permission_once_and_question_by_policy():
    f = Fake(ask=True, busy=5)
    out = run_agent(OpencodeAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert not out.invalid
    assert f.body("/api/session/ses1/permission/per1/reply") == {"reply": "once"}
    assert f.body("/api/session/ses1/question/que1/reply") == {"answers": [[NO_ANSWER]]}
    # чужие запросы не трогаем; v2 адресуется location[directory], а не directory
    assert "/api/session/ses1/permission/per9/reply" not in f.paths("POST")
    q = f.query("GET", "/api/permission/request")
    assert "directory" not in q and q["location[directory]"].startswith("C:\\run\\ws\\B12-")


def test_provider_error_is_invalid():
    err = {"name": "APIError", "data": {"message": "429 лимит шлюза"}}
    f = Fake(messages=[_assistant([{"type": "step-start"}], error=err)])
    out = run_agent(OpencodeAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert out.invalid and "429 лимит шлюза" in out.error and out.stopped_by == "error"


def test_wall_budget_aborts_and_is_not_invalid():
    aborted = {"name": "MessageAbortedError", "data": {"message": "aborted"}}
    f = Fake(
        messages=[_assistant([{"type": "text", "text": "не успел"}], error=aborted)], busy=None
    )
    out = run_agent(OpencodeAgent(), _setup(f.url), TASK, AgentBudget(wall_s=0.2))
    assert not out.invalid and out.stopped_by == "budget:wall"
    assert "/session/ses1/abort" in f.paths("POST")


def test_server_down_is_invalid():
    out = run_agent(OpencodeAgent(), _setup("http://127.0.0.1:9"), TASK, AgentBudget(wall_s=5))
    assert out.invalid and "/global/health" in out.error


def test_identity_reports_opencode_and_product():
    f = Fake()
    ident = identity({"url": f.url})
    sk = ident.pop("skills")
    assert ident == {"server": "opencode@1.19.4", "product": "docicod.docicod-vscode@2.1.44"}
    assert sk["count"] == 2 and sk["names"] == ["customize-opencode", "grill-me"]
    from harness.skills import own_skills

    # содержимое скилла идёт в хэш (у opencode оно есть), путь — нет
    assert (
        own_skills([dict(s, location="X") for s in OWN_SKILLS], ("description", "content"))["hash"]
        == sk["hash"]
    )
    edited = [dict(OWN_SKILLS[0], content="правка"), OWN_SKILLS[1]]
    assert own_skills(edited, ("description", "content"))["hash"] != sk["hash"]
    with pytest.raises(OpencodeError, match="не отвечает"):
        identity({"url": "http://127.0.0.1:9", "timeout_s": 2})


def test_registry_knows_docicod():
    cfg = agent_registry.load("docicod")
    assert cfg["kind"] == "opencode" and isinstance(agent_registry.make_agent(cfg), OpencodeAgent)


def test_wall_equals_builtin_budget():
    """Руки отличаются харнессом, а не временем: ход DoC&coD = ход встроенного цикла и Бисмарка."""
    assert (
        agent_registry.load("docicod")["budget"]["wall_s"]
        == agent_registry.load("builtin")["budget"]["wall_s"]
        == agent_registry.load("bismarck")["budget"]["wall_s"]
    )


def test_prompt_never_started_is_invalid_without_waiting_wall():
    """Сервер не взял вопрос (режим/модель/конфиг): ни занятости, ни ответа — invalid за start_grace_s."""
    f = Fake(messages=[], busy=0)
    setup = _setup(f.url)
    setup.config["start_grace_s"] = 0.2
    out = run_agent(OpencodeAgent(), setup, TASK, AgentBudget(wall_s=600))
    assert out.invalid and "нет ответа" in out.error and out.elapsed < 5


def test_old_server_without_v2_api_still_runs():
    f = Fake(v2=False)
    out = run_agent(OpencodeAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert not out.invalid and out.answer == CODE


def test_shell_failure_is_reported_not_swallowed():
    """Статус оболочки «completed» и при ошибке — сбой виден по отсутствию метки в выводе."""
    f = Fake(shell_ok=False)
    out = run_agent(OpencodeAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert out.invalid and "Access is denied" in out.error
    assert "/session/ses1/prompt_async" not in f.paths("POST")


def _layer():
    from pathlib import Path

    from harness.skills import Materialized

    return Materialized(
        Path("work/skills/trees/2299e17cdbd8-full-abcdef12"), "a" * 40, LAYER, "t" * 16
    )


def test_skills_layer_delivered_into_run_dir():
    f = Fake()
    out = run_agent(OpencodeAgent(), _setup(f.url, skills=_layer()), TASK, AgentBudget(wall_s=30))
    assert not out.invalid, out.error
    cmd = f.shell[0]
    # одной командой оболочки сервера: каталог хода, копия дерева слоя в <ход>\.docicod\skills, метка — прочь
    assert "Copy-Item -Recurse 'C:\\prism-skills\\2299e17cdbd8-full-abcdef12'" in cmd
    assert "\\.docicod\\skills' -ErrorAction Stop" in cmd
    assert ".prism-skills.json" in cmd
    # v8path учебной платформы для скриптов скиллов — в корень хода, только вместе со слоем
    assert "Copy-Item 'C:\\docicod\\v8-project.json'" in cmd and "\\.v8-project.json'" in cmd
    # сверка: GET /skill каталога хода — до вопроса модели
    seen_at = next(i for i, c in enumerate(f.calls) if c[1] == "/skill")
    asked_at = next(i for i, c in enumerate(f.calls) if c[1] == "/session/ses1/prompt_async")
    assert seen_at < asked_at and f.calls[seen_at][2]["directory"].startswith("C:\\run\\ws\\B12-")


def test_skills_layer_not_seen_is_invalid_and_cleaned():
    f = Fake(sees=["db-create"])
    out = run_agent(OpencodeAgent(), _setup(f.url, skills=_layer()), TASK, AgentBudget(wall_s=30))
    assert out.invalid and "не видит 1 из 2" in out.error and "epf-build" in out.error
    assert not f.prompted  # модель не спрашивали
    assert any("Remove-Item -Recurse" in c for c in f.shell)  # каталог хода убран


def test_no_layer_no_copy():
    f = Fake()
    run_agent(OpencodeAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert "Copy-Item" not in f.shell[0] and not [c for c in f.calls if c[1] == "/skill"]


# ── навигатор агента (MCP продукта) в каталоге хода ─────────────────────────


def test_mcp_checked_before_prompt():
    f = Fake()
    out = run_agent(OpencodeAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert not out.invalid, out.error
    mcp_at = next(i for i, c in enumerate(f.calls) if c[1] == "/mcp")
    asked_at = next(i for i, c in enumerate(f.calls) if c[1] == "/session/ses1/prompt_async")
    assert mcp_at < asked_at and f.calls[mcp_at][2]["directory"].startswith("C:\\run\\ws\\B12-")
    assert f.connects == 0


def test_mcp_failed_is_reconnected():
    """Прогон 03.12.2026: gyrfalcon «failed» в свежем каталоге под нагрузкой — переподключаем."""
    f = Fake(mcp="failed")
    out = run_agent(OpencodeAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert not out.invalid, out.error
    assert f.connects == 1 and f.prompted


def test_mcp_never_connects_is_invalid_without_prompt():
    f = Fake(mcp="failed", heal=False)
    setup = _setup(f.url)
    setup.config["mcp_wait_s"] = 0.2
    out = run_agent(OpencodeAgent(), setup, TASK, AgentBudget(wall_s=30))
    assert out.invalid and "навигатор агента не подключён: gyrfalcon=failed" in out.error
    assert not f.prompted and f.connects >= 1
    assert any("Remove-Item -Recurse" in c for c in f.shell)  # каталог хода убран


def test_no_mcp_servers_is_invalid():
    f = Fake(mcp="")
    setup = _setup(f.url)
    setup.config["mcp_wait_s"] = 0
    out = run_agent(OpencodeAgent(), setup, TASK, AgentBudget(wall_s=30))
    assert out.invalid and "нет серверов" in out.error and not f.prompted


def test_mcp_dropped_during_run_is_invalid():
    """Навигатор отвалился посреди хода — модель доделывала без него: ход не годен."""
    f = Fake(mcp_after="failed")
    out = run_agent(OpencodeAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert out.invalid and "отключился во время хода" in out.error
    assert out.answer == CODE  # ответ сохранён для разбора, в баллы не идёт


def test_mcp_not_checked_without_navigator():
    f = Fake(mcp="failed", heal=False)
    out = run_agent(OpencodeAgent(), _setup(f.url, tools=False), TASK, AgentBudget(wall_s=30))
    assert not out.invalid and not [c for c in f.calls if c[1] == "/mcp"]


# ── реалистичный трек: проект базы и сдача файлами (11.12.2026) ───────────────
REAL = AgentTask(
    id="2.1",
    category="real",
    prompt="Добавьте реквизит",
    system="Рамка",
    project="bp30",
    collect="candidate",
)


def test_real_task_names_base_project_and_collects_candidate_tree():
    f = Fake(
        files={
            "candidate/Configuration.xml": "<cfg/>",
            "candidate/Catalogs/Валюты.xml": "<cat/>",
            "candidate/Catalogs/Валюты/Ext/ObjectModule.bsl": "Процедура А()\nКонецПроцедуры",
            "candidate/pic.png": None,
            ".docicod/skills/x/SKILL.md": "скилл",
        }
    )
    out = run_agent(OpencodeAgent(), _setup(f.url), REAL, AgentBudget(wall_s=30))
    assert not out.invalid
    text = f.body("/session/ses1/prompt_async")["parts"][0]["text"]
    assert "проект «bp30» в навигаторе gyrfalcon" in text and "«2.1»" not in text
    assert out.files == {
        "Configuration.xml": "<cfg/>",
        "Catalogs/Валюты.xml": "<cat/>",
        "Catalogs/Валюты/Ext/ObjectModule.bsl": "Процедура А()\nКонецПроцедуры",
    }
    assert out.files_skipped == ["pic.png (не текст UTF-8)"]
    # файлы читаются в каталоге хода, до teardown
    q = f.query("GET", "/file/content")
    assert q["directory"].startswith("C:\\run\\ws\\2.1-")
    order = [p for _, p, _, _ in f.calls]
    assert max(i for i, p in enumerate(order) if p == "/file/content") < order.index(
        "/instance/dispose"
    )


def test_real_task_without_candidate_dir_is_answer_not_stand_error():
    f = Fake(files={"notes.md": "пусто"})
    out = run_agent(OpencodeAgent(), _setup(f.url), REAL, AgentBudget(wall_s=30))
    assert not out.invalid and out.files == {} and out.files_skipped == []


def test_collect_dir_outside_run_dir_is_refused():
    f = Fake()
    bad = REAL.model_copy(update={"collect": "../чужое"})
    out = run_agent(OpencodeAgent(), _setup(f.url), bad, AgentBudget(wall_s=30))
    assert out.invalid and "вне каталога хода" in (out.error or "")


def test_nested_collect_dir_missing_is_answer_not_stand_error():
    f = Fake(files={"out/readme.md": "x"})
    nested = REAL.model_copy(update={"collect": "out/candidate"})
    out = run_agent(OpencodeAgent(), _setup(f.url), nested, AgentBudget(wall_s=30))
    assert not out.invalid and out.files == {}
