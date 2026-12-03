"""Адаптер «Бисмарк» (НАШЕ, этап 6в) — офлайн, на поддельном сервере с настоящим HTTP и потоком SSE.

Проверяется: шаги контракта против API (вход, проект на ход с навигатором и индексом задачи, сессия с
моделью, вопрос в рамке, поток до done, итог из истории, архив и удаление проекта), исходы invalid (error в
потоке, обрыв потока, отказ входа), категория без навигатора, версия сервера для отпечатка и то, что пределы
сервера равны пределам встроенного цикла.
"""

from __future__ import annotations

import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from harness.agents import AgentBudget, AgentSetup, AgentTask, run_agent
from harness.agents import registry as agent_registry
from harness.agents.bismarck import BismarckAgent, BismarckError, identity

CODE = "```bsl\nФункция Ф() Экспорт\nКонецФункции\n```"
KEY = "ключ-стенда-0123456789"
SKILLS = [
    {"path": "C:/run/skills/epf-init", "name": "epf-init", "description": "Создать обработку"},
    {"path": "C:/run/skills/cf-info", "name": "cf-info", "description": "Анализ конфигурации"},
]


class Fake:
    """Поддельный сервер: сценарий потока задаётся списком (событие, данные); None — оборвать без done."""

    def __init__(self, events, login_ok=True):
        self.events, self.login_ok = events, login_ok
        self.calls: list[tuple[str, str, dict | None]] = []
        self.prompted = threading.Event()
        fake = self

        class H(BaseHTTPRequestHandler):
            def _send(self, code, body=None):
                data = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
                self.send_response(code)
                if body is not None:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n)) if n else None

            def do_GET(self):  # noqa: N802
                fake.calls.append(("GET", self.path, None))
                if self.path == "/api/health":
                    return self._send(200, {"status": "ok", "version": "v0.1.26"})
                if self.path == "/api/admin/settings":
                    if self.headers.get("Authorization") != "Bearer t1":
                        return self._send(401, {"error": "нет входа"})
                    return self._send(200, {"skills": SKILLS})
                if self.path == "/api/projects/navigators":
                    return self._send(
                        200, [{"name": "gyrfalcon", "url": "http://navigator:8788/mcp"}]
                    )
                if re.fullmatch(r"/api/sessions/s1/events", self.path):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b': ping\n\nevent: state\ndata: {"busy": false}\n\n')
                    self.wfile.flush()
                    fake.prompted.wait(5)
                    for item in fake.events:
                        if item is None:
                            return  # обрыв: соединение закрывается без done
                        ev, data = item
                        self.wfile.write(
                            f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()
                        )
                        self.wfile.flush()
                    return
                if self.path == "/api/sessions/s1":
                    return self._send(
                        200,
                        {
                            "id": "s1",
                            "busy": False,
                            "model": "glm-5.3-flash",
                            "messages": [
                                {"role": "user", "text": "…"},
                                {"role": "assistant", "text": CODE, "model": "glm-5.3-flash"},
                            ],
                        },
                    )
                return self._send(404, {"error": "нет"})

            def do_POST(self):  # noqa: N802
                body = self._body()
                fake.calls.append(("POST", self.path, body))
                if self.path == "/api/login":
                    if fake.login_ok and body.get("key") == KEY:
                        return self._send(200, {"token": "t1"})
                    return self._send(401, {"error": "неверный логин или ключ"})
                if self.headers.get("Authorization") != "Bearer t1":
                    return self._send(401, {"error": "нет входа"})
                if self.path == "/api/projects":
                    return self._send(
                        201, {"id": "p-prism-abc123", "title": body["title"], "nav": body["nav"]}
                    )
                if self.path == "/api/sessions":
                    return self._send(201, {"id": "s1"})
                if self.path == "/api/sessions/s1/prompt":
                    fake.prompted.set()
                    return self._send(202, {})
                if self.path in (
                    "/api/sessions/s1/abort",
                    "/api/projects/p-prism-abc123/archive",
                    "/api/admin/local-projects/p-prism-abc123/delete",
                ):
                    return self._send(204)
                return self._send(404, {"error": "нет"})

            def log_message(self, *a):
                pass

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.srv = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def paths(self, method="POST"):
        return [p for m, p, _ in self.calls if m == method]

    def body(self, path):
        return next(b for m, p, b in self.calls if p == path and m == "POST")


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("PRISM_BISMARCK_KEY", KEY)


def _setup(url, tools=True):
    cfg = {
        "name": "bismarck",
        "kind": "bismarck",
        "url": url,
        "login": "prism",
        "key_env": "PRISM_BISMARCK_KEY",
    }
    return AgentSetup(config=cfg, model_api_id="glm-5.3-flash", tools=object() if tools else None)


TASK = AgentTask(id="B12", category="B", prompt="Напиши функцию", system="Рамка категории")
DONE = [
    ("usage", {"prompt": 900, "output": 120}),
    ("tool_start", {"id": "c1", "name": "codemode", "parent": ""}),
    ("tool_start", {"id": "c1/1", "name": "mcp__gyrfalcon__object", "parent": "c1"}),
    ("text", {"delta": "Функция"}),
    ("usage", {"prompt": 1500, "output": 300}),
    ("done", {"stopReason": "stop"}),
]


def test_happy_path(key):
    f = Fake(DONE)
    out = run_agent(BismarckAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert not out.invalid and out.answer == CODE and out.stopped_by == "answer"
    assert out.answered_by == "glm-5.3-flash"
    assert (out.turns, out.tokens_input, out.tokens_output, out.tool_calls) == (2, 2400, 420, 2)
    assert out.journal == [["codemode", {}], ["mcp__gyrfalcon__object", {}]]
    # проект на ход: навигатор сервера + индекс задачи
    assert f.body("/api/projects")["nav"] == {"url": "http://navigator:8788/mcp", "index": "B12"}
    assert f.body("/api/sessions") == {"project": "p-prism-abc123", "model": "glm-5.3-flash"}
    assert f.body("/api/sessions/s1/prompt")["text"] == "Рамка категории\n\n---\n\nНапиши функцию"
    # teardown: архив, затем удаление администратором
    posts = f.paths()
    assert posts[-2:] == [
        "/api/projects/p-prism-abc123/archive",
        "/api/admin/local-projects/p-prism-abc123/delete",
    ]


def test_category_without_navigator(key):
    f = Fake(DONE)
    out = run_agent(BismarckAgent(), _setup(f.url, tools=False), TASK, AgentBudget(wall_s=30))
    assert not out.invalid
    assert f.body("/api/projects")["nav"] is None
    assert "/api/projects/navigators" not in f.paths("GET")


def test_error_event_is_invalid(key):
    f = Fake(
        [("error", {"error": "модель временно недоступна"}), ("done", {"stopReason": "error"})]
    )
    out = run_agent(BismarckAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert out.invalid and "модель временно недоступна" in out.error


def test_stream_cut_is_invalid(key):
    f = Fake([("usage", {"prompt": 10, "output": 1}), None])
    out = run_agent(BismarckAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert out.invalid and "без done" in out.error


def test_login_refused_is_invalid(key):
    f = Fake(DONE, login_ok=False)
    out = run_agent(BismarckAgent(), _setup(f.url), TASK, AgentBudget(wall_s=30))
    assert out.invalid and "401" in out.error and f.paths() == ["/api/login"]


def test_missing_key_is_invalid(monkeypatch):
    monkeypatch.delenv("PRISM_BISMARCK_KEY", raising=False)
    out = run_agent(BismarckAgent(), _setup("http://127.0.0.1:9"), TASK, AgentBudget())
    assert out.invalid and "PRISM_BISMARCK_KEY" in out.error


def test_identity_reports_server_version_and_own_skills(key):
    f = Fake(DONE)
    ident = identity({"url": f.url})
    assert ident["server"] == "bismarck@v0.1.26"
    sk = ident["skills"]
    assert sk["count"] == 2 and sk["names"] == ["cf-info", "epf-init"] and len(sk["hash"]) == 16
    # путь в хэш не идёт: та же раскладка в другом каталоге — тот же испытуемый
    moved = [dict(s, path="D:/elsewhere/" + s["name"]) for s in SKILLS]
    from harness.skills import own_skills

    assert own_skills(moved, ("description",))["hash"] == sk["hash"]
    # а описание — идёт
    changed = [dict(SKILLS[0], description="другое"), SKILLS[1]]
    assert own_skills(changed, ("description",))["hash"] != sk["hash"]
    with pytest.raises(BismarckError, match="не отвечает"):
        identity({"url": "http://127.0.0.1:9", "timeout_s": 2})


def test_identity_needs_key(monkeypatch):
    monkeypatch.delenv("PRISM_BISMARCK_KEY", raising=False)
    with pytest.raises(BismarckError, match="PRISM_BISMARCK_KEY"):
        identity({"url": "http://127.0.0.1:9"})


def test_identity_refused_login_fails(key):
    f = Fake(DONE, login_ok=False)
    with pytest.raises(BismarckError, match="401"):
        identity({"url": f.url})


def test_registry_knows_bismarck():
    cfg = agent_registry.load("bismarck")
    assert cfg["kind"] == "bismarck" and isinstance(agent_registry.make_agent(cfg), BismarckAgent)


def test_server_limits_equal_builtin_budget():
    """Руки отличаются харнессом, а не пределами: answerBudget сервера = бюджет встроенного цикла."""
    tmpl = Path(__file__).resolve().parent.parent / "docker" / "bismarck" / "bismarck.json.tmpl"
    server = json.loads(re.sub(r"\$\{\w+\}", "x", tmpl.read_text(encoding="utf-8")))["answerBudget"]
    builtin = agent_registry.load("builtin")["budget"]
    assert server["maxToolCalls"] == builtin["max_tool_calls"]
    assert (
        server["maxSeconds"]
        == builtin["wall_s"]
        == agent_registry.load("bismarck")["budget"]["wall_s"]
    )


def test_runner_refuses_tools_for_server_agent():
    from harness.generate.run import GenerationRunner

    runner = GenerationRunner(
        models={}, params={"model_params": {}}, agent="bismarck", tools=["run-code"]
    )
    with pytest.raises(ValueError, match="только встроенному циклу"):
        runner.run_experiment(
            "B", model_keys=[], task_ids=["B1"], edition_name="agent", write=False
        )
