"""Клиент MCP по Streamable HTTP (спецификация 2025-06-18) — минимум для навигатора.

initialize → notifications/initialized → tools/list → tools/call. Ответ сервера бывает обычным JSON
или потоком SSE с одним сообщением; заголовок Mcp-Session-Id, если сервер его выдал, повторяется
в каждом запросе. Сеть и протокол — здесь; что делать с инструментами — провайдер (provider.py).
"""

from __future__ import annotations

import json
import threading

import requests

PROTOCOL_VERSION = "2025-06-18"


class McpError(RuntimeError):
    """Сбой транспорта или протокола (не ошибка инструмента — та приходит в результате)."""


class McpClient:
    def __init__(self, url: str, timeout: float = 60.0, client_name: str = "prism"):
        self.url = url
        self.timeout = timeout
        self.client_name = client_name
        self.server_info: dict = {}
        self._session = requests.Session()
        self._headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        self._id = 0
        self._lock = threading.Lock()
        self._ready = False

    # ── протокол ─────────────────────────────────────────────────────────────
    def _post(self, body: dict) -> dict | None:
        try:
            r = self._session.post(self.url, json=body, headers=self._headers, timeout=self.timeout)
        except requests.RequestException as e:
            raise McpError(f"{self.url}: {e}") from e
        if sid := r.headers.get("Mcp-Session-Id"):
            self._headers["Mcp-Session-Id"] = sid
        if r.status_code >= 400:
            raise McpError(f"{self.url}: HTTP {r.status_code} {r.text[:200]}")
        text = r.text.strip()
        if "id" not in body or not text:
            return None
        if r.headers.get("Content-Type", "").startswith("text/event-stream"):
            data = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
            if not data:
                raise McpError(f"{self.url}: пустой поток SSE")
            text = data[-1]
        try:
            msg = json.loads(text)
        except json.JSONDecodeError as e:
            raise McpError(f"{self.url}: не JSON: {text[:200]}") from e
        if "error" in msg:
            raise McpError(f"{body.get('method')}: {msg['error']}")
        return msg.get("result") or {}

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        with self._lock:
            self._id += 1
            body = {"jsonrpc": "2.0", "id": self._id, "method": method}
            if params is not None:
                body["params"] = params
            return self._post(body) or {}

    def connect(self) -> None:
        if self._ready:
            return
        res = self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": self.client_name, "version": "1"},
            },
        )
        self.server_info = res.get("serverInfo") or {}
        with self._lock:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._ready = True

    def list_tools(self) -> list[dict]:
        self.connect()
        tools: list[dict] = []
        cursor = None
        while True:
            res = self._rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools += res.get("tools") or []
            cursor = res.get("nextCursor")
            if not cursor:
                return tools

    def call_tool(self, name: str, arguments: dict) -> tuple[str, bool]:
        """→ (текст результата, это ошибка инструмента)."""
        self.connect()
        res = self._rpc("tools/call", {"name": name, "arguments": arguments})
        parts = [c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text"]
        if not parts and "structuredContent" in res:
            parts = [json.dumps(res["structuredContent"], ensure_ascii=False)]
        return "\n".join(parts), bool(res.get("isError"))

    def close(self) -> None:
        self._session.close()
