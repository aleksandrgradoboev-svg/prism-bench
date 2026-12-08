"""Генерация модуля реалистичной задачи внешним CLI без доступа к эталону."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from uuid import uuid4

from harness.agents import AgentSetup, AgentTask, registry, run_agent
from harness.loaders import load_generation

SYSTEM = (
    "Выполните задачу на встроенном языке 1С. Верните исходный текст одного общего модуля "
    "в одном блоке ```bsl. Включите заявленную экспортную функцию и необходимые "
    "вспомогательные функции. XML расширения не требуется."
)
_BSL_BLOCK = re.compile(r"^[ \t]*```bsl[ \t]*\n(.*?)^[ \t]*```[ \t]*$", re.M | re.S | re.I)


def generate_module(
    task: Path, template: Path, output: Path, *, agent_name: str, model_key: str
) -> bool:
    """Один ход на тексте задачи. Платформа и проверочные данные остаются у оценщика."""
    if not (template / "Configuration.xml").is_file():
        raise ValueError("шаблон расширения должен содержать Configuration.xml")
    modules = list((template / "CommonModules").glob("*.xml"))
    if len(modules) != 1:
        raise ValueError("шаблон должен объявлять ровно один общий модуль")
    catalog = load_generation()
    entry = catalog.models.get(model_key)
    if entry is None:
        raise ValueError(f"неизвестная модель {model_key!r}")
    cfg = registry.load(agent_name)
    identity = registry.identity(cfg)
    params = catalog.params["model_params"].get(model_key, {})
    budget = registry.budget(cfg, params.get("max_tokens") or catalog.params["max_tokens"])
    prompt = task.read_text(encoding="utf-8-sig")
    if not prompt.strip():
        raise ValueError("текст задачи пуст")
    output.mkdir(parents=True)
    result = run_agent(
        registry.make_agent(cfg),
        AgentSetup(config=cfg, model_key=model_key, model_api_id=entry.api_id, model_entry=entry),
        AgentTask(id=task.stem, category="real", prompt=prompt, system=SYSTEM),
        budget,
    )
    (output / "answer.md").write_text(result.answer, encoding="utf-8")
    blocks = _BSL_BLOCK.findall(result.answer.replace("\r\n", "\n"))
    valid = not result.invalid and len(blocks) == 1 and bool(blocks[0].strip())
    if valid:
        candidate = output / "candidate"
        for xml in template.rglob("*.xml"):
            target = candidate / xml.relative_to(template)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(xml, target)
        module = candidate / "CommonModules" / modules[0].stem / "Ext" / "Module.bsl"
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(blocks[0].rstrip() + "\n", encoding="utf-8-sig")
    from harness.execute.onec.realistic import tree_sha256

    report = {
        "sample": uuid4().hex,
        "status": "ready" if valid else ("stand_error" if result.invalid else "no_module"),
        "agent": agent_name,
        "identity": identity,
        "model_key": model_key,
        "requested_model": entry.api_id,
        "reasoning_effort": cfg.get("reasoning_effort") or entry.access.reasoning_effort,
        "budget": budget.model_dump(),
        "candidate_sha256": tree_sha256(candidate) if valid else None,
        "task_sha256": hashlib.sha256(task.read_bytes()).hexdigest(),
        "prompt": SYSTEM,
        "outcome": result.model_dump(exclude={"answer", "files"}),
    }
    (output / "generation.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return valid
