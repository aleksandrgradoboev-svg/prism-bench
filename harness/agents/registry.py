"""Реестр агентов: agents/<имя>.yaml → адаптер по полю kind (НАША доработка, этап 6).

Агент подключается файлом реестра и классом адаптера; код харнесса о конкретных агентах не знает.
"""

from __future__ import annotations

import yaml

from harness.loaders import PRISM

from .base import AgentAdapter, AgentBudget

AGENTS_DIR = PRISM / "agents"


def _kinds() -> dict[str, type[AgentAdapter]]:
    from .bismarck import BismarckAgent
    from .builtin import BuiltinLoopAgent
    from .opencode import OpencodeAgent

    return {"builtin": BuiltinLoopAgent, "bismarck": BismarckAgent, "opencode": OpencodeAgent}


def identity(cfg: dict) -> dict:
    """Что агент сообщает о себе для отпечатка (версия сервера и т.п.); у встроенного цикла — ничего.

    Опрос идёт до прогона: неподнятый сервер агента роняет эксперимент сразу, а не тихо на каждой паре.
    """
    if cfg.get("kind") == "bismarck":
        from .bismarck import identity as bismarck_identity

        return bismarck_identity(cfg)
    if cfg.get("kind") == "opencode":
        from .opencode import identity as opencode_identity

        return opencode_identity(cfg)
    return {}


def load(name: str) -> dict:
    path = AGENTS_DIR / f"{name}.yaml"
    if not path.exists():
        known = sorted(p.stem for p in AGENTS_DIR.glob("*.yaml"))
        raise ValueError(f"агент {name!r}: нет файла agents/{name}.yaml (есть: {', '.join(known)})")
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg.setdefault("name", name)
    if cfg.get("kind") not in _kinds():
        raise ValueError(
            f"агент {name!r}: kind={cfg.get('kind')!r} неизвестен ({', '.join(_kinds())})"
        )
    return cfg


def make_agent(cfg: dict) -> AgentAdapter:
    return _kinds()[cfg["kind"]]()


def budget(cfg: dict, max_tokens: int) -> AgentBudget:
    return AgentBudget(**(cfg.get("budget") or {}), max_tokens=max_tokens)
