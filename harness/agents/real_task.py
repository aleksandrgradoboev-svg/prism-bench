"""Генерация ответа реалистичной задачи внешним агентом без доступа к эталону.

Два профиля (НАШЕ):

* голый (этап 10, ``--agent`` + ``--model``) — агент видит только текст задачи и возвращает один общий
  модуль блоком ```bsl; призма кладёт его в шаблон расширения. Годится только для задач «Код».
* полная среда (11.12.2026, ``--subject``) — испытуемый из манифеста: модель, агент, навигатор, слой
  скиллов, как в экспериментах A/B/T. Агент сам собирает исходники расширения в каталоге хода
  ``candidate/`` (любой вид работ: метаданные, формы, печать, СКД, права), адаптер сдаёт дерево
  файлами. Проект навигатора — база задачи (``--project``), а не id задачи.

Платформа, база и проверки остаются у оценщика (``prism real-run``).
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from uuid import uuid4

from harness.agents import AgentSetup, AgentTask, registry, run_agent
from harness.agents.base import safe_relpath
from harness.loaders import load_generation

SYSTEM = (
    "Выполните задачу на встроенном языке 1С. Верните исходный текст одного общего модуля "
    "в одном блоке ```bsl. Включите заявленную экспортную функцию и необходимые "
    "вспомогательные функции. XML расширения не требуется."
)
COLLECT_DIR = "candidate"
SYSTEM_FULL = (
    "Выполните задачу доработкой в расширении конфигурации 1С. Сдайте исходники расширения в "
    "формате выгрузки конфигурации в файлы (XML и BSL, Configuration.xml расширения в корне) в "
    f"каталоге `{COLLECT_DIR}` в корне рабочего каталога — на приёмке принимается только он. "
    "Расширение загружают в базу задачи отдельно и проверяют автоматически; информационной базы "
    "в рабочем каталоге нет. В ответе кратко перечислите, что сделано."
)
_BSL_BLOCK = re.compile(r"^[ \t]*```bsl[ \t]*\n(.*?)^[ \t]*```[ \t]*$", re.M | re.S | re.I)


def generate_module(
    task: Path, template: Path, output: Path, *, agent_name: str, model_key: str
) -> bool:
    """Голый профиль: один ход на тексте задачи, ответ — модуль в шаблоне расширения."""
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
    prompt = _prompt(task)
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
    candidate = output / "candidate"
    if valid:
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
    _write_report(output, report)
    return valid


def generate_candidate(
    task: Path, output: Path, *, subject: Path | str, project: str, wall_s: float | None = None
) -> bool:
    """Полная среда: испытуемый из манифеста, ответ — дерево расширения из каталога хода.

    wall_s — предел времени хода реалистичного трека поверх бюджета агента (agents/*.yaml общий с A/B/T,
    его правка сдвинула бы их отпечатки); значение идёт в generation.json и в отпечаток прогона real-run."""
    from harness import subject as subj
    from harness.execute.onec.realistic import extension_name, tree_sha256
    from harness.navigators import registry as nav_registry

    manifest = subj.load_manifest(subject)
    if not manifest.agent:
        raise ValueError(f"манифест {manifest.name}: полной среде нужен агент (agent:)")
    if manifest.tools:
        raise ValueError(
            f"манифест {manifest.name}: доп. сервисы (tools) реалистичный трек не подаёт"
        )
    nav = nav_registry.load(manifest.navigator)
    if nav["kind"] != "mcp":
        raise ValueError(
            f"манифест {manifest.name}: навигатор {nav['name']!r} — спек синтетической задачи; "
            "реалистичному треку нужен MCP-навигатор с индексом базы"
        )
    if not project.strip():
        raise ValueError("укажите --project: имя проекта базы задачи в навигаторе")
    if wall_s is not None and wall_s <= 0:
        raise ValueError("--wall-s: предел времени хода в секундах, больше нуля")
    catalog = load_generation()
    entry = catalog.models.get(manifest.model)
    if entry is None:
        raise ValueError(f"неизвестная модель {manifest.model!r}")
    cfg = registry.load(manifest.agent)
    prompt = _prompt(task)
    params = catalog.params["model_params"].get(manifest.model, {})
    budget = registry.budget(cfg, params.get("max_tokens") or catalog.params["max_tokens"])
    if wall_s is not None:
        budget = budget.model_copy(update={"wall_s": float(wall_s)})

    # отпечаток — тем же путём, что в экспериментах: навигатор и сервер агента опрашиваются до хода,
    # скиллы раскладываются до отпечатка (в него идёт хэш дерева)
    agent_ident = registry.identity(cfg)
    nav_ident = subj.navigator_identity(_probe_on_project(nav, project))
    _check_project(nav, project)
    skills, skills_ident = _materialize_skills(manifest, cfg, agent_ident)
    ident = subj.subject_identity(
        manifest,
        entry,
        catalog.params,
        nav_ident,
        {"real": SYSTEM_FULL},
        agent_ident=agent_ident,
        skills_ident=skills_ident,
    )

    output.mkdir(parents=True)
    provider = nav_registry.make_provider(nav, project, {})
    try:
        result = run_agent(
            registry.make_agent(cfg),
            AgentSetup(
                config=cfg,
                model_key=manifest.model,
                model_api_id=entry.api_id,
                model_entry=entry,
                tools=provider,
                navigator=nav,
                skills=skills,
            ),
            AgentTask(
                id=task.stem,
                category="real",
                prompt=prompt,
                system=SYSTEM_FULL,
                project=project,
                collect=COLLECT_DIR,
            ),
            budget,
        )
    finally:
        close = getattr(provider, "close", None)
        if close is not None:
            close()

    (output / "answer.md").write_text(result.answer, encoding="utf-8")
    candidate = output / "candidate"
    unsafe, seen = [], set()
    for rel, text in sorted(result.files.items()):
        safe = safe_relpath(rel)
        if safe is None:
            unsafe.append(f"{rel} (путь вне каталога)")
            continue
        if safe.casefold() in seen:  # Windows: имена, различные только регистром, — один файл
            unsafe.append(f"{rel} (совпадает с другим файлом без учёта регистра)")
            continue
        seen.add(safe.casefold())
        target = candidate / safe
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    name = extension_name(candidate) if candidate.is_dir() else None
    if result.invalid:
        status = "stand_error"
    elif name is None:
        status = "no_candidate"
    else:
        status = "ready"
    report = {
        "sample": uuid4().hex,
        "status": status,
        "environment": "full",
        "subject": manifest.name,
        "subject_fingerprint": subj.fingerprint(ident),
        "identity": ident,
        "agent": cfg["name"],
        "model_key": manifest.model,
        "requested_model": entry.api_id,
        "navigator_project": project,
        "reasoning_effort": cfg.get("reasoning_effort") or entry.access.reasoning_effort,
        "budget": budget.model_dump(),
        "extension": name,
        "candidate_files": len(result.files) - len(unsafe),
        "candidate_skipped": [*result.files_skipped, *unsafe],
        "candidate_sha256": tree_sha256(candidate) if status == "ready" else None,
        "task_sha256": hashlib.sha256(task.read_bytes()).hexdigest(),
        "prompt": SYSTEM_FULL,
        "outcome": result.model_dump(exclude={"answer", "files", "files_skipped"}),
    }
    _write_report(output, report)
    return status == "ready"


def _probe_on_project(nav: dict, project: str) -> dict:
    """Проба отпечатка навигатора — на проекте задачи: в описании навигатора проба смотрит синтетический
    проект (B12), которого у навигатора с одной базой нет. Файл реестра (его хэш) не меняется."""
    probe = nav.get("identity_probe")
    if not probe or "project" not in (probe.get("arguments") or {}):
        return nav
    arguments = dict(probe["arguments"], project=project)
    return dict(nav, identity_probe=dict(probe, arguments=arguments))


def _check_project(nav: dict, project: str) -> None:
    """Проект базы есть в навигаторе и индекс не пуст — иначе ход шёл бы вслепую, а засчитался годным.
    Как спросить — в navigators/probes/<навигатор>.yaml (имён инструментов в коде нет)."""
    import yaml

    from harness.loaders import PRISM
    from harness.navigators.mcp import McpClient
    from harness.navigators.registry import resolve_url

    path = PRISM / "navigators" / "probes" / f"{nav['name']}.yaml"
    if not path.is_file():
        raise ValueError(
            f"навигатор {nav['name']!r}: нет проверки проекта для реалистичного трека "
            f"(navigators/probes/{nav['name']}.yaml)"
        )
    spec = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    client = McpClient(resolve_url(nav["url"]), timeout=float(nav.get("timeout_s", 60)))
    try:
        text, is_error = client.call_tool(spec["tool"], dict(spec.get("arguments") or {}))
    finally:
        client.close()
    if is_error:
        raise ValueError(f"проверка проекта {project!r}: ошибка навигатора: {text[:300]}")
    try:
        data = json.loads(text)
        cols = data["columns"]
        i_name, i_size = cols.index(spec["columns"]["name"]), cols.index(spec["columns"]["size"])
        rows = {str(r[i_name]): r[i_size] for r in data["rows"]}
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise ValueError(f"проверка проекта: ответ навигатора не в ожидаемом виде ({e})") from e
    if project not in rows:
        have = ", ".join(sorted(rows)[:10])
        raise ValueError(f"в навигаторе нет проекта {project!r} (есть: {have})")
    if not rows[project]:
        raise ValueError(f"индекс проекта {project!r} в навигаторе пуст или не читается")


def _materialize_skills(manifest, cfg: dict, agent_ident: dict):
    """Слой скиллов манифеста → (дерево, отпечаток); без слоя — (None, None). Совпадение имени со
    своим скиллом агента — отказ до хода, как в экспериментах."""
    if manifest.skills is None:
        return None, None
    from harness.skills import check_name_clash, materialize

    skills = materialize(manifest.skills)
    check_name_clash(cfg["name"], agent_ident.get("skills"), skills)
    return skills, skills.identity(manifest.skills)


def _prompt(task: Path) -> str:
    prompt = task.read_text(encoding="utf-8-sig")
    if not prompt.strip():
        raise ValueError("текст задачи пуст")
    return prompt


def _write_report(output: Path, report: dict) -> None:
    (output / "generation.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
