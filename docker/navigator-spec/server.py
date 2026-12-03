"""Навигатор-заглушка поверх спека задачи — второй MCP-навигатор стенда (этап 8б).

Назначение — доказать сменность делом: навигатор подключается файлом navigators/spec-mcp.yaml и сервисом
compose, БЕЗ правки кода харнесса. Поэтому он нарочно не похож на gyrfalcon: свои имена инструментов, свой
формат ответа (JSON), свой способ сказать «не найдено». Харнесс видит его тем же сквозным провайдером
(harness/navigators/provider.py) и узнаёт о нём только из реестра.

Данные — config_spec.yaml задачи (та же конфигурация, из которой собирается база задачи), проект = id задачи
(привязка bind в реестре; модели параметр не виден). Код харнесса отсюда только читается: загрузчик задач.

Протокол — минимум Streamable HTTP 2025-06-18: POST /mcp, ответ обычным JSON, без сессий. Неизвестный проект —
ошибка JSON-RPC (сбой стенда: ход агента invalid, в баллы не идёт), а «объекта нет» — ответ инструмента.

Запуск (образ prism-harness): python C:\\nav-spec\\server.py --port 8789
"""

from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "prism-spec-navigator"
SERVER_VERSION = "0.1.0"

# секция спека → вид объекта, как его называет 1С
KINDS = {
    "catalogs": "Справочник",
    "documents": "Документ",
    "accumulation_registers": "РегистрНакопления",
    "information_registers": "РегистрСведений",
    "charts_of_accounts": "ПланСчетов",
    "accounting_registers": "РегистрБухгалтерии",
    "chart_of_characteristic_types": "ПланВидовХарактеристик",
    "constants": "Константа",
    "enums": "Перечисление",
}

TOOLS = [
    {
        "name": "metadata_objects",
        "description": (
            "Объекты метаданных конфигурации задачи: список «Вид.Имя». Необязательно — отбор по виду "
            "и по подстроке имени (без учёта регистра)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "проект (конфигурация задачи)"},
                "kind": {
                    "type": "string",
                    "enum": list(KINDS.values()),
                    "description": "вид объекта",
                },
                "contains": {"type": "string", "description": "подстрока имени"},
            },
            "required": ["project"],
        },
    },
    {
        "name": "metadata_object",
        "description": (
            "Описание одного объекта метаданных в JSON: реквизиты, табличные части, измерения, ресурсы, "
            "вид регистра, значения перечисления — с типами. Имя — «Имя» или «Вид.Имя». "
            "Если объекта нет — found=false."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "проект (конфигурация задачи)"},
                "object": {"type": "string", "description": "имя объекта или «Вид.Имя»"},
            },
            "required": ["project", "object"],
        },
    },
]


class StandFailure(RuntimeError):
    """Сбой стенда: уходит ошибкой JSON-RPC."""


class Specs:
    """Спеки задач по id; читаются при первом обращении."""

    def __init__(self, dirs: dict[str, Path]):
        self.dirs = dirs
        self._cache: dict[str, dict] = {}

    def get(self, project: str) -> dict:
        if project not in self.dirs:
            raise StandFailure(f"проект {project!r} неизвестен навигатору")
        if project not in self._cache:
            text = (self.dirs[project] / "config_spec.yaml").read_text(encoding="utf-8")
            self._cache[project] = yaml.safe_load(text) or {}
        return self._cache[project]


def task_dirs() -> dict[str, Path]:
    from harness.loaders import load_tasks

    return {t.id: t.dir for t in load_tasks() if (t.dir / "config_spec.yaml").exists()}


def _index(spec: dict) -> dict[str, tuple[str, str]]:
    return {
        name: (section, kind) for section, kind in KINDS.items() for name in spec.get(section) or {}
    }


def objects(spec: dict, kind: str | None, contains: str | None) -> dict:
    q = (contains or "").strip().lower()
    items = [
        f"{k}.{n}"
        for n, (_s, k) in _index(spec).items()
        if (not kind or k == kind) and (not q or q in n.lower())
    ]
    return {"count": len(items), "objects": sorted(items)}


def obj(spec: dict, name: str) -> dict:
    name = (name or "").strip()
    head, _, tail = name.partition(".")
    bare = tail if tail and head in KINDS.values() else name
    hit = _index(spec).get(bare)
    if hit is None:
        return {"found": False, "object": name}
    section, kind = hit
    body = spec[section][bare]
    out: dict = {"found": True, "object": f"{kind}.{bare}", "kind": kind}
    if section == "enums":
        out["values"] = list(body or [])
    elif section == "constants":
        out["type"] = body
    else:
        out.update(body or {})
        if section == "accumulation_registers":
            out["register_type"] = (body or {}).get("register_type", "Balance")
    return out


def handle(msg: dict, specs: Specs) -> dict | None:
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
        return ok({"tools": TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        try:
            spec = specs.get(str(args.get("project") or ""))
            if name == "metadata_objects":
                res = objects(spec, args.get("kind"), args.get("contains"))
            elif name == "metadata_object":
                res = obj(spec, str(args.get("object") or ""))
            else:
                return err(-32602, f"инструмента {name!r} нет")
        except StandFailure as e:
            return err(-32603, f"сбой стенда: {e}")
        except Exception as e:  # noqa: BLE001 — дефект сервиса — сбой стенда, а не ответ модели
            return err(-32603, f"сбой стенда: {type(e).__name__}: {e}")
        text = json.dumps(res, ensure_ascii=False)
        return ok({"content": [{"type": "text", "text": text}], "isError": False})
    return err(-32601, f"метод {method!r} не поддержан")


def make_server(bind: str, port: int, specs: Specs) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            if self.path.rstrip("/") != "/mcp":
                self.send_error(404)
                return
            try:
                msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            except (ValueError, json.JSONDecodeError):
                self.send_error(400, "не JSON")
                return
            reply = handle(msg, specs)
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

        def log_message(self, fmt, *args):
            print(f"navigator-spec {self.address_string()} {fmt % args}", flush=True)

    return ThreadingHTTPServer((bind, port), Handler)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bind", default="0.0.0.0")  # noqa: S104 — сервис внутри сети стенда
    ap.add_argument("--port", type=int, default=8789)
    a = ap.parse_args()
    specs = Specs(task_dirs())
    print(
        f"navigator-spec: MCP на http://{a.bind}:{a.port}/mcp, проектов {len(specs.dirs)}",
        flush=True,
    )
    make_server(a.bind, a.port, specs).serve_forever()


if __name__ == "__main__":
    main()
