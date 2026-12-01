"""Сквозной провайдер метаданных поверх MCP-навигатора.

Инструменты модели — ровно `tools/list` навигатора, как он их отдаёт: имена, описания и схемы не
переписываются, имён инструментов в коде харнесса нет. Единственное вмешательство — привязка
аргументов из реестра (navigators/<имя>.yaml, раздел bind): их провайдер подставляет сам и убирает из
схемы, которую видит модель. У gyrfalcon это `project` — индекс задачи; модели он не нужен и не должен
быть виден (иначе она могла бы заглянуть в индекс чужой задачи).

В контекст генерации идут результаты ВСЕХ успешных вызовов — у сквозного провайдера нет «главного»
инструмента структуры, и выбирать его по имени значило бы зашить имена навигатора в код.
"""

from __future__ import annotations

import copy

from harness.generate.context.base import MetadataProvider

from .mcp import McpClient, McpError

SYSTEM_PROMPT = (
    "Ты эксперт по 1С:Предприятие. По описанию задачи найди в конфигурации нужные объекты метаданных "
    "и изучи их структуру с помощью инструментов навигатора. Когда собрал достаточно для написания "
    "кода — вызови finish_research с кратким резюме. Не выдумывай объекты, которых нет в конфигурации."
)


class McpMetadataProvider(MetadataProvider):
    caps_objects = (
        False  # предел max_objects у загрузчика — про «структуры объектов» спека, не про MCP
    )
    system_prompt = SYSTEM_PROMPT

    def __init__(self, url: str, bind: dict[str, str] | None = None, timeout: float = 60.0):
        self.client = McpClient(url, timeout=timeout, client_name="prism-navigator")
        self.bind = dict(bind or {})
        self._tools: list[dict] | None = None
        self.failures = 0  # сбои транспорта за сеанс — сбой стенда, а не ответ навигатора

    @property
    def server_info(self) -> dict:
        return self.client.server_info

    def tools(self) -> list[dict]:
        if self._tools is None:
            self._tools = [self._as_function(t) for t in self.client.list_tools()]
        return self._tools

    def _as_function(self, tool: dict) -> dict:
        schema = copy.deepcopy(tool.get("inputSchema") or {"type": "object", "properties": {}})
        props = schema.get("properties") or {}
        for arg in self.bind:
            props.pop(arg, None)
        if "required" in schema:
            schema["required"] = [r for r in schema["required"] if r not in self.bind]
            if not schema["required"]:
                schema.pop("required")
        return {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": schema,
            },
        }

    def call(self, name: str, arguments: dict) -> str:
        args = {
            **(arguments or {}),
            **self.bind,
        }  # привязка сильнее модели: чужой проект не открыть
        try:
            text, is_error = self.client.call_tool(name, args)
        except McpError as e:
            self.failures += 1
            return f"ошибка навигатора: {e}"
        return f"ошибка инструмента: {text}" if is_error else text

    def collects(self, tool: str, result: str) -> bool:
        return not result.startswith(("ошибка навигатора:", "ошибка инструмента:"))

    def close(self) -> None:
        self.client.close()
