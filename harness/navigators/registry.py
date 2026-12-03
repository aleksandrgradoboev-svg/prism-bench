"""Реестр навигаторов: navigators/<имя>.yaml → провайдер метаданных для задачи.

Формат файла:
    name: gyrfalcon
    kind: mcp | spec
    url: env:PRISM_NAVIGATOR_URL|http://navigator:8788/mcp   # mcp: env-переменная|умолчание
    bind: {project: "{task}"}                                # mcp: аргументы, подставляемые провайдером
    timeout_s: 60
    identity_probe: {tool, arguments, fields, expect, hint}  # mcp, необязательно: проба для отпечатка
                                                             # (harness/subject.py, probe_identity)
Подстановки в bind: {task} — id задачи (= имя проекта индекса, см. sources.project_name).
"""

from __future__ import annotations

import os
from pathlib import Path

import yaml

from harness.loaders import PRISM

NAV_DIR = PRISM / "navigators"
DEFAULT = "spec"


def load(name: str) -> dict:
    path = NAV_DIR / f"{name}.yaml"
    if not path.exists():
        have = sorted(p.stem for p in NAV_DIR.glob("*.yaml"))
        raise ValueError(f"навигатор {name!r} не описан (navigators/{name}.yaml); есть: {have}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data.setdefault("name", name)
    if data.get("kind") not in ("spec", "mcp"):
        raise ValueError(f"navigators/{name}.yaml: kind должен быть spec или mcp")
    return data


def resolve_url(value: str) -> str:
    """'env:VAR|умолчание' → значение переменной или умолчание; иначе строка как есть."""
    if not value.startswith("env:"):
        return value
    var, _, default = value[4:].partition("|")
    got = os.environ.get(var, "").strip() or default
    if not got:
        raise ValueError(f"адрес навигатора не задан: переменная {var} пуста и умолчания нет")
    return got


def make_provider(nav: dict, task_id: str, spec: dict):
    """Провайдер для задачи. spec — config_spec задачи (нужен только навигатору kind=spec)."""
    if nav["kind"] == "spec":
        from harness.generate.context import SpecMetadataProvider

        return SpecMetadataProvider(spec)
    from .provider import McpMetadataProvider

    bind = {k: str(v).replace("{task}", task_id) for k, v in (nav.get("bind") or {}).items()}
    return McpMetadataProvider(
        resolve_url(nav["url"]), bind=bind, timeout=float(nav.get("timeout_s", 60))
    )


def make_tools_provider(nav: dict, extra: list[dict], task_id: str, spec: dict):
    """НАШЕ (этап 6б): навигатор + дополнительные MCP-сервисы испытуемого одним провайдером."""
    if not extra:
        return make_provider(nav, task_id, spec)
    from .composite import CompositeProvider

    return CompositeProvider([make_provider(n, task_id, spec) for n in [nav, *extra]])


def describe(path: Path = NAV_DIR) -> list[str]:
    return sorted(p.stem for p in path.glob("*.yaml"))
