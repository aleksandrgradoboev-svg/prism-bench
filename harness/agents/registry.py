"""Реестр агентов: agents/<имя>.yaml → класс адаптера (НАША доработка, этапы 6 и 8а).

Агент подключается файлом реестра; код харнесса о конкретных агентах не знает (критерий этапа 8:
новый агент — без правки кода харнесса). Класс адаптера называет одно из двух полей:

    adapter: mybot.py:MyBotAgent          # файл рядом с yaml (каталог agents/) — новый агент целиком в agents/
    adapter: some.package.module:Class    # модуль, доступный для импорта (пакет, поставленный в образ)
    kind: builtin | bismarck | opencode   # псевдонимы адаптеров, поставляемых с призмой

`kind` оставлен ради отпечатков: yaml агента входит в отпечаток испытуемого (subject.py, хэш реестра),
и перевод старых файлов на `adapter:` сменил бы отпечаток трёх уже замеренных агентов без смены испытуемого.
Оба поля сразу — отказ: какой из двух адаптеров испытуемый, решал бы порядок проверки.

Адаптер — подкласс AgentAdapter; всё, что харнесс о нём спрашивает, — его атрибуты (identity,
accepts_manifest_tools), а не вид по имени.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import sys
from pathlib import Path

import yaml

from harness.loaders import PRISM

from .base import AgentAdapter, AgentBudget

AGENTS_DIR = PRISM / "agents"

# псевдонимы `kind` → адаптер, поставляемый с призмой
KINDS = {
    "builtin": "harness.agents.builtin:BuiltinLoopAgent",
    "bismarck": "harness.agents.bismarck:BismarckAgent",
    "opencode": "harness.agents.opencode:OpencodeAgent",
}


def _ref(cfg: dict) -> str:
    """Ссылка на класс адаптера из yaml: 'модуль:Класс' или 'файл.py:Класс'."""
    name = cfg.get("name", "?")
    if cfg.get("adapter") and cfg.get("kind"):
        raise ValueError(f"агент {name!r}: заданы и adapter, и kind — нужно одно из двух")
    if cfg.get("adapter"):
        return str(cfg["adapter"])
    kind = cfg.get("kind")
    if kind not in KINDS:
        raise ValueError(
            f"агент {name!r}: kind={kind!r} неизвестен ({', '.join(KINDS)}); "
            f"свой адаптер подключается полем adapter: файл.py:Класс"
        )
    return KINDS[kind]


def _file_module(path: Path):
    """Модуль из файла адаптера в каталоге агентов. Имя модуля — от пути, чтобы два каталога
    (тесты, стенд) с одноимёнными файлами не делили один модуль."""
    mod_name = "prism_agent_" + hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:12]
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"не загружается как модуль Python: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    return mod


def adapter_file(cfg: dict) -> Path | None:
    """Файл адаптера, если он задан файлом (agents/<…>.py); иначе None."""
    ref = cfg.get("adapter")
    if not ref:
        return None
    target = str(ref).rpartition(":")[0]
    return (Path(cfg.get("_dir") or AGENTS_DIR) / target) if target.endswith(".py") else None


def adapter_class(cfg: dict) -> type[AgentAdapter]:
    ref = _ref(cfg)
    name = cfg.get("name", "?")
    target, sep, cls_name = ref.rpartition(":")
    if not sep or not target or not cls_name:
        raise ValueError(
            f"агент {name!r}: adapter={ref!r} — нужно 'файл.py:Класс' или 'модуль:Класс'"
        )
    try:
        path = adapter_file(cfg)
        if path is not None:
            if not path.is_file():
                raise ValueError(f"агент {name!r}: файла адаптера нет: {path}")
            mod = _file_module(path)
        else:
            mod = importlib.import_module(target)
    except ValueError:
        raise
    except Exception as e:  # noqa: BLE001 — сбой импорта чужого адаптера: прогон не стартует, причина названа
        raise ValueError(f"агент {name!r}: адаптер {ref!r} не загружается: {e}") from e
    cls = getattr(mod, cls_name, None)
    if not (isinstance(cls, type) and issubclass(cls, AgentAdapter)):
        raise ValueError(f"агент {name!r}: {ref!r} — не подкласс AgentAdapter")
    return cls


def identity(cfg: dict) -> dict:
    """Что агент сообщает о себе для отпечатка — у его адаптера.

    Адаптер, заданный полем adapter, — сам часть испытуемого: его ссылка, а у файла и хэш содержимого,
    идут в отпечаток (yaml с прежней ссылкой и правленым .py — другой испытуемый). У псевдонимов kind
    код адаптера — код харнесса, его меряет версия призмы; ключа нет, отпечатки прежних прогонов целы.
    """
    ident = dict(adapter_class(cfg).identity(cfg))
    if cfg.get("adapter"):
        ident["adapter"] = str(cfg["adapter"])
        path = adapter_file(cfg)
        if path is not None:
            ident["adapter_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return ident


def load(name: str, agents_dir: Path | None = None) -> dict:
    base = Path(agents_dir or AGENTS_DIR)
    path = base / f"{name}.yaml"
    if not path.exists():
        known = sorted(p.stem for p in base.glob("*.yaml"))
        raise ValueError(f"агент {name!r}: нет файла agents/{name}.yaml (есть: {', '.join(known)})")
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg.setdefault("name", name)
    if agents_dir is not None:
        cfg["_dir"] = str(base)  # файл адаптера ищется рядом с yaml
    adapter_class(cfg)  # неизвестный вид или незагружаемый адаптер — отказ здесь, до прогона
    return cfg


def make_agent(cfg: dict) -> AgentAdapter:
    return adapter_class(cfg)()


def budget(cfg: dict, max_tokens: int) -> AgentBudget:
    return AgentBudget(**(cfg.get("budget") or {}), max_tokens=max_tokens)
