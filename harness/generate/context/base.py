"""Контракт провайдера метаданных — инструменты навигации для агентного режима.

Агент-loader получает tools() (в OpenAI function-формате), модель вызывает их, loader
исполняет call() и собирает контекст. Реализаций может быть несколько (синтетический
спек сейчас, реальный MCP позже) — loader зависит только от этого контракта.
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class MetadataProvider(ABC):
    """Источник метаданных как набор вызываемых инструментов.

    НАША правка (этап 3, сменный навигатор): три свойства, которыми загрузчик раньше владел сам и
    знал при этом имена инструментов спек-провайдера. Умолчания — ровно прежнее поведение вендора,
    поэтому SpecMetadataProvider и издание core не меняются; сквозной MCP-провайдер их переопределяет.
    """

    caps_objects: bool = True  # загрузчик останавливается после max_objects собранных структур
    system_prompt: str | None = None  # None — системный промпт загрузчика (вендорский)

    def collects(self, tool: str, result: str) -> bool:
        """Класть ли результат вызова в контекст генерации (вендор: только найденные структуры)."""
        return tool == "get_object_structure" and "не найден" not in result

    @abstractmethod
    def tools(self) -> list[dict]:
        """Определения инструментов в OpenAI function-формате (передаются модели)."""
        ...

    @abstractmethod
    def call(self, name: str, arguments: dict) -> str:
        """Исполнить вызов инструмента → текстовый результат для модели."""
        ...
