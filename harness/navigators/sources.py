"""Выгрузки конфигураций задач для индексатора навигатора (prism nav-src).

На задачу B/T — каталог work/nav/src/<id> с деревом XML формата /LoadConfigFromFiles из её
config_spec.yaml; T даёт два каталога (<id>.minus, <id>.plus — разные конфигурации одного промпта).
Дерево собирает тот же synthconfig, что и прогонную базу, — навигатор видит ровно базу задачи.

Каркас (Configuration.xml и языки) берётся из выгрузки пустой конфигурации платформой, поэтому
команда запускается там, где платформа есть (сервис оценки harness-onec).

Якорь. Индексатор gyrfalcon без единого модуля .bsl отказывает («модулей .bsl не найдено»), а у
синтетических задач модулей нет. Кладём пустой Ext/ManagedApplicationModule.bsl — модуль, который есть
в любой настоящей конфигурации: в выдаче навигатора он не всплывает (проверено 01.12.2026). Корневой
файл вроде _anchor.bsl всплывал в find как модуль — лишний объект перед моделью.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import yaml

from harness.loaders import PRISM, Task, load_tasks
from harness.synthconfig import build as build_config

ANCHOR = Path("Ext") / "ManagedApplicationModule.bsl"


def project_name(task: Task) -> str:
    """Имя проекта навигатора для задачи — её id (T01.minus/T01.plus — разные проекты)."""
    return task.id


def _empty_cfg() -> Path | None:
    """Каркас пустой конфигурации из той платформы, что исполняет кандидатов."""
    from harness.execute.onec import local_runner
    from harness.execute.onec.runner import _empty_cfg_cache

    if local_runner.enabled():
        exe = local_runner.find_platform()
        return local_runner._empty_cfg_cache(exe) if exe else None
    return _empty_cfg_cache()


def build_sources(out_dir: Path | None = None, only: set[str] | None = None) -> list[str]:
    """Собрать выгрузки задач B/T в out_dir (по умолчанию work/nav/src). → список проектов."""
    out_dir = out_dir or PRISM / "work" / "nav" / "src"
    empty = _empty_cfg()
    if empty is None:
        raise RuntimeError(
            "нет выгрузки пустой конфигурации — нужна платформа 1С (сервис harness-onec)"
        )
    tasks = [t for t in load_tasks() if t.category in ("B", "T") and (not only or t.id in only)]
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    names = []
    for t in tasks:
        spec = yaml.safe_load((t.dir / "config_spec.yaml").read_text(encoding="utf-8"))
        dest = out_dir / project_name(t)
        build_config(spec, empty, dest)
        anchor = dest / ANCHOR
        anchor.parent.mkdir(parents=True, exist_ok=True)
        anchor.write_text("", encoding="utf-8-sig")
        names.append(project_name(t))
    return names
