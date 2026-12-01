"""Шлюз к run_code: пересылка POST /mcp из сети nat в internal-сеть runcode (НАШЕ, этап 6б).

Зачем отдельный сервис. Харнесс в двух сетях получает два маршрута по умолчанию с равной метрикой, и
Windows отправляет часть запросов к шлюзу моделей в internal-сеть, откуда выхода нет (ConnectTimeout,
01.12.2026). Приоритет шлюза compose (gw_priority) Windows-контейнеры игнорируют, а менять маршруты
ContainerUser не может — давать права администратора контейнеру с ключом шлюза не стали.

Поэтому в двух сетях живёт только этот шлюз: секретов в нём нет, пересылает он ровно на один адрес
(run-code), открытым прокси не служит. Его собственная двусмысленность маршрутов не мешает: run-code
для него в непосредственно подключённой подсети, а харнесс приходит к нему сам.
"""

from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

_PASS_HEADERS = ("Content-Type", "Accept", "Mcp-Session-Id")


def serve(target: str, bind: str = "0.0.0.0", port: int = 8791, timeout: float = 900.0) -> None:  # noqa: S104
    t = urlparse(target)
    host, tport, path = t.hostname, t.port or 80, t.path or "/mcp"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            if self.path.rstrip("/") != path.rstrip("/"):
                self.send_error(404)
                return
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            headers = {h: self.headers[h] for h in _PASS_HEADERS if self.headers.get(h)}
            try:
                conn = http.client.HTTPConnection(host, tport, timeout=timeout)
                conn.request("POST", path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
            except OSError as e:
                self.send_error(502, f"run-code недоступен: {e}")
                return
            self.send_response(resp.status)
            for h in ("Content-Type", "Mcp-Session-Id"):
                if resp.getheader(h):
                    self.send_header(h, resp.getheader(h))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            conn.close()

        def log_message(self, fmt, *args):
            print(f"run-code-gate {self.address_string()} {fmt % args}", flush=True)

    print(f"run-code-gate: http://{bind}:{port}{path} → {target}", flush=True)
    ThreadingHTTPServer((bind, port), Handler).serve_forever()
