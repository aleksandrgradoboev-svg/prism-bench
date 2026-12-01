"""run_code (НАШЕ, этап 6б) — офлайн: сборка вызова, предфильтр, протокол MCP-сервера, составной
провайдер и слой tools испытуемого. Исполнение на платформе проверяется живым прогоном в контейнере.
"""

from __future__ import annotations

import pytest

from harness.navigators.composite import CompositeProvider
from harness.runcode import server
from harness.runcode.execute import RunCodeResult, build_call, export_all, refuse

MODULE = """Функция Сумма(А, Б)
\tВозврат А + Б;
КонецФункции

Процедура Пометить(Структура) Экспорт
\tСтруктура.Вставить("Готово", Истина);
КонецПроцедуры

Функция Многострочная(
\tА,
\tБ)
\tВозврат А;
КонецФункции
"""


def test_export_all_keeps_line_numbers():
    out = export_all(MODULE)
    assert out.count("\n") == MODULE.count("\n")  # строки ошибок компиляции = строки модели
    assert "Функция Сумма(А, Б) Экспорт" in out
    assert out.count("Экспорт") == 3  # уже экспортная процедура не получила второй «Экспорт»
    assert "\tБ) Экспорт" in out


def test_build_call_function_and_procedure():
    body, why = build_call(MODULE, "Сумма", ["1", "2"])
    assert not why and "Значение = КодКандидата.Сумма(1, 2);" in body and "ТипЗнч" in body
    body, _ = build_call(MODULE, "пометить", ["Новый Структура"])  # регистр имени не важен
    assert "КодКандидата.пометить(Новый Структура);" in body and "выполнено" in body
    body, why = build_call(MODULE, "Нет", [])
    assert body is None and "Сумма" in why and "Пометить" in why


def test_runner_module_keeps_bsl_braces():
    from harness.runcode.execute import runner_module

    body, _ = build_call(MODULE, "Сумма", ["1", "2"])
    text = runner_module(body)
    assert "КодКандидата.Сумма(1, 2)" in text and "{call}" not in text
    assert 'Возврат "{" + СтрСоединить(Части, ", ") + "}";' in text  # скобки BSL на месте


def test_own_module_compile_error_is_detected():
    from harness.runcode.execute import _OWN_MODULE_ERR_RE

    # фрагмент живого лога /CheckModules 01.12.2026 (функция стенда называлась «Выполнить»)
    log = (
        "{ОбщийМодуль.Прогон.Модуль(1,9)}: Ожидается имя функции\n"
        "Функция <<?>>Выполнить() Экспорт (Проверка: Сервер)\n"
        "{ОбщийМодуль.КодКандидата.Модуль(2,5)}: Переменная не определена\n"
    )
    assert _OWN_MODULE_ERR_RE.findall(log) == ["Ожидается имя функции"]
    assert not _OWN_MODULE_ERR_RE.findall(log.splitlines()[2])  # ошибка кандидата — не наша


def test_server_unexpected_exception_is_stand_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_task_dirs", lambda: {"B1": tmp_path})

    def boom(*a, **k):
        raise KeyError("дефект")

    monkeypatch.setattr(server, "run_code", boom)
    msg = _rpc(
        "tools/call",
        {"name": "run_code", "arguments": {"project": "B1", "code": "x", "function": "Ф"}},
    )
    assert server.handle(msg, tmp_path)["error"]["code"] == -32603


def test_refuse_checks_module_and_args():
    assert refuse(MODULE, ["1"]) == ""
    assert "HTTPСоединение" in refuse(MODULE, ['Новый HTTPСоединение("x")'])
    assert "УдалитьФайлы" in refuse(MODULE + '\nУдалитьФайлы("C:\\\\");', [])


# ── протокол сервера ────────────────────────────────────────────────────────


def _rpc(method, params=None, mid=1):
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}


def test_server_initialize_and_list(tmp_path):
    init = server.handle(_rpc("initialize"), tmp_path)["result"]
    assert init["serverInfo"]["name"] == "prism-run-code" and "tools" in init["capabilities"]
    assert (
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, tmp_path) is None
    )
    tools = server.handle(_rpc("tools/list"), tmp_path)["result"]["tools"]
    assert [t["name"] for t in tools] == ["run_code"]
    assert "project" in tools[0]["inputSchema"]["required"]


def test_server_outcomes(tmp_path, monkeypatch):
    tasks = {"B1": tmp_path}
    monkeypatch.setattr(server, "_task_dirs", lambda: tasks)
    calls = []

    def fake_run(task_dir, code, function, args, work_dir):
        calls.append((function, args))
        return {
            "Ок": RunCodeResult("ok", "[Число] 3"),
            "Битая": RunCodeResult("compile_error", "строка 2: Ошибка"),
            "Стенд": RunCodeResult("infra_error", "CREATEINFOBASE: отказ"),
        }[function]

    monkeypatch.setattr(server, "run_code", fake_run)

    def call(**args):
        return server.handle(_rpc("tools/call", {"name": "run_code", "arguments": args}), tmp_path)

    r = call(project="B1", code=MODULE, function="Ок", args=["1", "2"])["result"]
    assert r["content"][0]["text"] == "[Число] 3" and r["isError"] is False
    r = call(project="B1", code=MODULE, function="Битая")["result"]
    assert r["isError"] is True and r["content"][0]["text"].startswith("compile_error:")
    # сбой стенда и чужая задача — ошибка JSON-RPC: клиент призмы сочтёт ход invalid
    assert call(project="B1", code=MODULE, function="Стенд")["error"]["code"] == -32603
    assert "неизвестна" in call(project="Z9", code=MODULE, function="Ок")["error"]["message"]
    r = call(project="B1", code="", function="Ок")["result"]
    assert r["isError"] and "bad_call" in r["content"][0]["text"]
    assert calls == [("Ок", ["1", "2"]), ("Битая", []), ("Стенд", [])]


def test_server_unknown_tool_and_method(tmp_path):
    assert server.handle(_rpc("tools/call", {"name": "rm"}), tmp_path)["error"]["code"] == -32602
    assert server.handle(_rpc("resources/list"), tmp_path)["error"]["code"] == -32601


def test_client_through_gate_to_server(tmp_path, monkeypatch):
    """Клиент призмы → run-code-gate → сервер run_code: протокол целиком, на localhost."""
    import socket
    import threading

    from harness.navigators.mcp import McpClient, McpError
    from harness.runcode import relay

    monkeypatch.setattr(server, "_task_dirs", lambda: {"B1": tmp_path})
    monkeypatch.setattr(server, "run_code", lambda *a: RunCodeResult("ok", "[Число] 3"))

    def free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    sp, gp = free_port(), free_port()
    for target in (
        lambda: server.serve("127.0.0.1", sp, tmp_path),
        lambda: relay.serve(f"http://127.0.0.1:{sp}/mcp", "127.0.0.1", gp),
    ):
        threading.Thread(target=target, daemon=True).start()
    c = McpClient(f"http://127.0.0.1:{gp}/mcp", timeout=10)
    for _ in range(50):  # серверы поднимаются в своих потоках
        try:
            tools = c.list_tools()
            break
        except McpError:
            threading.Event().wait(0.05)
    assert [t["name"] for t in tools] == ["run_code"]
    assert c.server_info["name"] == "prism-run-code"
    assert c.call_tool("run_code", {"project": "B1", "code": MODULE, "function": "Сумма"}) == (
        "[Число] 3",
        False,
    )
    with pytest.raises(McpError, match="-32603"):  # сбой стенда доходит до клиента как сбой
        c.call_tool("run_code", {"project": "Z9", "code": MODULE, "function": "Сумма"})
    c.close()


# ── составной провайдер ─────────────────────────────────────────────────────


class P:
    def __init__(self, names, failures=0):
        self.names, self.failures, self.calls, self.closed = names, failures, [], False

    def tools(self):
        return [{"type": "function", "function": {"name": n}} for n in self.names]

    def call(self, name, args):
        self.calls.append(name)
        return f"{self.names[0]}:{name}"

    def close(self):
        self.closed = True


def test_composite_routes_and_sums():
    a, b = P(["find", "object"], failures=1), P(["run_code"], failures=2)
    c = CompositeProvider([a, b])
    assert [t["function"]["name"] for t in c.tools()] == ["find", "object", "run_code"]
    assert c.call("run_code", {}) == "run_code:run_code" and b.calls == ["run_code"]
    assert c.call("object", {}) == "find:object"
    assert c.call("нет", {}).startswith("ошибка")
    assert c.failures == 3
    c.close()
    assert a.closed and b.closed


def test_composite_name_clash():
    with pytest.raises(ValueError, match="двух сервисов"):
        CompositeProvider([P(["object"]), P(["object"])]).tools()


# ── слой tools испытуемого ──────────────────────────────────────────────────


def test_tools_layer_in_fingerprint_only_when_present():
    from harness import subject as subj
    from harness.loaders import ModelAccess, ModelEntry

    entry = ModelEntry(
        id="m", name="M", vendor="v", access=ModelAccess(adapter="openrouter"), capabilities={}
    )
    plain = subj.subject_identity(subj.Manifest(model="m"), entry, {}, {"name": "spec"}, {})
    assert "tools" not in plain  # прежние испытуемые — прежний отпечаток
    with_tools = subj.subject_identity(
        subj.Manifest(model="m", edition="agent", agent="builtin", tools=["run-code"]),
        entry,
        {},
        {"name": "spec"},
        {},
        [{"name": "run-code", "server": "prism-run-code@0.1.0", "tools": "abc"}],
    )
    assert with_tools["tools"][0]["server"] == "prism-run-code@0.1.0"
    assert subj.fingerprint(plain) != subj.fingerprint(with_tools)


def test_score_edition_from_experiment(tmp_path):
    import json

    from harness.cli import _edition_of

    def exp(*editions):
        p = tmp_path / f"e{len(editions)}{editions[:1]}.json"
        subjects = {f"m{i}": {"identity": {"edition": {"name": e}}} for i, e in enumerate(editions)}
        p.write_text(json.dumps({"subjects": subjects}), encoding="utf-8")
        return p

    assert _edition_of(exp("agent"), None) == "agent"
    assert _edition_of(exp("agent"), "core") == "core"  # явный флаг сильнее
    assert _edition_of(exp("agent", "core"), None) == "core"  # смесь — прежнее умолчание
    assert _edition_of(tmp_path / "нет.json", None) == "core"


def test_tools_only_for_agent_edition():
    from harness.generate.run import GenerationRunner

    runner = GenerationRunner(models={}, params={"model_params": {}}, tools=["run-code"])
    with pytest.raises(ValueError, match="только агенту"):
        runner.run_experiment("B", model_keys=[], task_ids=["B1"], write=False)
