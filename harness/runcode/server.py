"""MCP-сервер run_code по Streamable HTTP — минимум спецификации 2025-06-18 (НАША доработка, этап 6б).

Отдельный сервис compose (`run-code`), сменный слой испытуемого, как навигатор: харнесс видит его через
тот же сквозной провайдер (harness/navigators), реестр — navigators/run-code.yaml. Ответы — обычный JSON
(без SSE), сессий нет: сервер без состояния, вызовы исполняются по одному (учебная платформа).

Разделение исходов принципиально:
  * ошибка компиляции / исполнения / отказ предфильтра — ОТВЕТ инструмента (isError=true): модель
    его читает и правит код, это и есть работа инструмента;
  * сбой стенда (нет платформы, база не создалась, неизвестная задача) — ошибка JSON-RPC: клиент
    призмы считает её сбоем транспорта, и ход агента помечается invalid — в баллы не идёт.
"""

from __future__ import annotations

import json
import tempfile
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from harness.loaders import load_tasks

from .execute import run_code

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "prism-run-code"
SERVER_VERSION = "0.1.0"

TOOL = {
    "name": "run_code",
    "description": (
        "Исполнить функцию или процедуру твоего модуля на учебной платформе 1С в ПУСТОЙ базе с "
        "метаданными этой задачи (данных в базе нет). Модуль собирается общим серверным модулем; "
        "вызывается <function>(<args>). Ответ — значение с типом, например «[Число] 42», либо текст "
        "ошибки компиляции (со строкой модуля) или исполнения. Запуск идёт десятки секунд: проверь "
        "итоговый код один раз, исправь, если нужно, и дай ответ. Код с процессами, COM, сетью и "
        "файлами не исполняется."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string", "description": "id задачи"},
            "code": {"type": "string", "description": "полный текст модуля на встроенном языке 1С"},
            "function": {"type": "string", "description": "имя функции или процедуры модуля"},
            "args": {
                "type": "array",
                "items": {"type": "string"},
                "description": 'аргументы — выражения встроенного языка: "\\"123\\"", "Дата(2026,1,15)", "10"',
            },
        },
        "required": ["project", "code", "function"],
    },
}


class StandFailure(RuntimeError):
    """Сбой стенда: уходит ошибкой JSON-RPC, ход агента становится invalid."""


def _task_dirs() -> dict[str, Path]:
    return {t.id: t.dir for t in load_tasks() if (t.dir / "config_spec.yaml").exists()}


def call_run_code(
    arguments: dict, work_root: Path, tasks: dict[str, Path] | None = None
) -> tuple[str, bool]:
    """tools/call run_code → (текст, isError). StandFailure — сбой стенда."""
    tasks = tasks if tasks is not None else _task_dirs()
    task_id = str(arguments.get("project") or "")
    if task_id not in tasks:
        raise StandFailure(f"задача {task_id!r} неизвестна сервису run_code")
    code = str(arguments.get("code") or "")
    function = str(arguments.get("function") or "").strip()
    args = [str(a) for a in (arguments.get("args") or [])]
    if not code.strip() or not function:
        return "bad_call: нужны code (текст модуля) и function (имя)", True
    res = run_code(tasks[task_id], code, function, args, work_root / uuid.uuid4().hex[:12])
    if res.status == "infra_error":
        raise StandFailure(res.text)
    return res.as_tool_text(), res.status != "ok"


def handle(msg: dict, work_root: Path) -> dict | None:
    """Один JSON-RPC запрос → ответ (None — уведомление, ответа нет)."""
    if "id" not in msg:
        return None
    mid, method, params = msg["id"], msg.get("method"), msg.get("params") or {}

    def ok(result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code: int, text: str) -> dict:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        return ok(
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [TOOL]})
    if method == "tools/call":
        if params.get("name") != TOOL["name"]:
            return err(-32602, f"инструмента {params.get('name')!r} нет")
        try:
            text, is_error = call_run_code(params.get("arguments") or {}, work_root)
        except StandFailure as e:
            return err(-32603, f"сбой стенда run_code: {e}")
        except Exception as e:  # noqa: BLE001 — дефект сервиса — тоже сбой стенда, не обрыв связи
            return err(-32603, f"сбой стенда run_code: {type(e).__name__}: {e}")
        return ok({"content": [{"type": "text", "text": text}], "isError": is_error})
    return err(-32601, f"метод {method!r} не поддержан")


def serve(bind: str = "0.0.0.0", port: int = 8790, work_root: Path | None = None) -> None:  # noqa: S104
    root = work_root or Path(tempfile.gettempdir()) / "prism-run-code"
    root.mkdir(parents=True, exist_ok=True)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 — имя задаёт http.server
            if self.path.rstrip("/") != "/mcp":
                self.send_error(404)
                return
            try:
                msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            except (ValueError, json.JSONDecodeError):
                self.send_error(400, "не JSON")
                return
            reply = handle(msg, root)
            if reply is None:
                self.send_response(202)
                self.end_headers()
                return
            body = json.dumps(reply, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):  # журнал: одна строка на запрос в stdout контейнера
            print(f"run-code {self.address_string()} {fmt % args}", flush=True)

    print(f"run-code: MCP на http://{bind}:{port}/mcp, работа — {root}", flush=True)
    ThreadingHTTPServer((bind, port), Handler).serve_forever()
