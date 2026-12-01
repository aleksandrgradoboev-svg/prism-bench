"""Составной провайдер: инструменты нескольких MCP-сервисов одним набором (НАША доработка, этап 6б).

Агент издания agent получает навигатор метаданных и дополнительные сервисы манифеста (поле tools,
например run_code) как один список инструментов; вызов уходит тому сервису, чей инструмент назван.
Совпадение имён инструментов у двух сервисов — ошибка конфигурации испытуемого, а не «первый
победил»: иначе модель звала бы не тот сервис, и никто бы этого не увидел.
"""

from __future__ import annotations


class CompositeProvider:
    def __init__(self, providers: list):
        self.providers = list(providers)
        self._route: dict[str, object] | None = None
        self._tools: list[dict] = []

    def _build(self) -> None:
        if self._route is not None:
            return
        route: dict[str, object] = {}
        tools: list[dict] = []
        for p in self.providers:
            for t in p.tools():
                name = t["function"]["name"]
                if name in route:
                    raise ValueError(f"инструмент {name!r} есть у двух сервисов испытуемого")
                route[name] = p
                tools.append(t)
        self._route, self._tools = route, tools

    def tools(self) -> list[dict]:
        self._build()
        return self._tools

    def call(self, name: str, arguments: dict) -> str:
        self._build()
        p = self._route.get(name)
        if p is None:
            return f"ошибка: инструмента {name} нет"
        return p.call(name, arguments)

    @property
    def failures(self) -> int:
        return sum(getattr(p, "failures", 0) for p in self.providers)

    @property
    def server_info(self) -> dict:  # версия — у навигатора (первого); остальные — в отпечатке
        return getattr(self.providers[0], "server_info", {}) if self.providers else {}

    def close(self) -> None:
        for p in self.providers:
            close = getattr(p, "close", None)
            if close:
                close()
