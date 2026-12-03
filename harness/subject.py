"""Испытуемый и его отпечаток (НАША доработка, этап 5).

Испытуемый — набор сменных слоёв: модель, навигатор метаданных, издание, а дальше агент, скиллы и
правила (этапы 6–7). Описывается манифестом subjects/<имя>.yaml или неявно — флагами prism generate
(--models/--navigator/--edition): флаги строят тот же манифест, поэтому отпечаток есть у КАЖДОГО прогона.

Отпечаток отвечает на вопрос «кого именно мерили» машиночитаемо. Критерий этапа: два прогона одного
манифеста — один отпечаток; смена любого слоя — другой. Отсюда три правила:

  * в отпечаток идёт ЗАЯВЛЕННОЕ и РАЗРЕШЁННОЕ (что заказали и с чем реально соединились: версия
    навигатора из initialize, хэш его tools/list, проба identity_probe из реестра — например, какая
    справка платформы подключена к навигатору), но не НАБЛЮДАЕМОЕ в ответах — какая модель на деле
    ответила (answered_by), пишется рядом и сверяется отдельно: подмену надо видеть, а не прятать в хэш;
  * в отпечаток НЕ идёт код стенда (коммит харнесса, платформа 1С) — это блок stand: иначе правка README
    «меняла бы испытуемого» (решение 01.12.2026);
  * секреты не попадают никуда: от адреса шлюза берётся только хост, ключ не читается вовсе.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel

from harness.loaders import PRISM
from harness.skills import SkillsSpec

SUBJECTS_DIR = PRISM / "subjects"
FP_LEN = 16  # знаков hex: 64 бита — коллизий между испытуемыми одного стенда не будет


class Manifest(BaseModel):
    """Манифест испытуемого. Пустые слои — «нет слоя», они тоже часть отпечатка."""

    name: str = ""
    model: str  # ключ generation/models.yaml
    navigator: str = "spec"  # navigators/<имя>.yaml
    edition: str = "core"  # editions/<имя>.yaml
    agent: str | None = None  # этап 6
    tools: list[str] | None = None  # этап 6б: доп. MCP-сервисы агента (navigators/<имя>.yaml)
    skills: SkillsSpec | None = (
        None  # этап 7: {repo, commit, path, mode, include} — harness/skills.py
    )
    rules: str | None = None  # путь к файлу правил относительно корня репозитория


def load_manifest(path: str | Path) -> Manifest:
    p = Path(path)
    if not p.is_absolute() and not p.exists():
        p = PRISM / p
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    data.setdefault("name", p.stem)
    return Manifest(**data)


def _canon(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _agents_dir() -> Path:
    """Каталог реестра агентов — тот же, из которого реестр загружает агента (этап 8а)."""
    from harness.agents import registry

    return registry.AGENTS_DIR


def _file_sha(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.exists() else None


def _host(endpoint: str | None) -> str | None:
    """Хост шлюза без пути, параметров и учётных данных. 'env:ИМЯ' — по переменной, если задана."""
    if not endpoint:
        return None
    if endpoint.startswith("env:"):
        var = endpoint[4:]
        val = os.environ.get(var, "").strip()
        if not val:
            return f"env:{var}"  # адрес не задан — отпечаток помнит, откуда его брать
        endpoint = val
    return urlparse(endpoint).hostname or endpoint


def model_identity(key: str, entry, params: dict) -> dict:
    """Модель: канал, имя в API, хост шлюза, параметры генерации."""
    mp = (params.get("model_params") or {}).get(key, {})
    return {
        "key": key,
        "id": entry.id,
        "adapter": entry.access.adapter,
        "api_model": entry.api_id,
        "gateway_host": _host(entry.access.endpoint),
        "reasoning_effort": entry.access.reasoning_effort,
        "params": _sha(_canon(mp))[:16],
    }


def navigator_identity(nav: dict) -> dict:
    """Навигатор: файл реестра; для MCP — версия сервера и хэш tools/list (смена профиля видна)."""
    ident = {
        "name": nav["name"],
        "kind": nav["kind"],
        "registry": _file_sha(PRISM / "navigators" / f"{nav['name']}.yaml"),
    }
    if nav["kind"] == "mcp":
        from harness.navigators.mcp import McpClient
        from harness.navigators.registry import resolve_url

        client = McpClient(resolve_url(nav["url"]), timeout=float(nav.get("timeout_s", 60)))
        try:
            tools = client.list_tools()  # заодно предполётная проверка: навигатор жив
            probe = (
                probe_identity(client, nav["identity_probe"]) if nav.get("identity_probe") else None
            )
        finally:
            client.close()
        info = client.server_info
        ident["server"] = f"{info.get('name', '?')}@{info.get('version', '?')}"
        ident["tools"] = _sha(_canon(sorted(tools, key=lambda t: t.get("name", ""))))[:16]
        ident["tool_count"] = len(tools)
        if probe is not None:  # ключ — только у навигаторов с пробой: прочим отпечаток прежний
            ident["probe"] = probe
    return ident


def _dig(data, path: str):
    for part in path.split("."):
        if not isinstance(data, dict) or part not in data:
            raise KeyError(path)
        data = data[part]
    return data


def probe_identity(client, spec: dict) -> dict:
    """Проба навигатора для отпечатка (НАШЕ, 03.12.2026): то, чего не видно в tools/list.

    Пример — справка платформы gyrfalcon: набор инструментов с ней и без неё одинаков, а ответы
    assist_bsl — нет. Вызов и поля описаны в navigators/<имя>.yaml (identity_probe), имён инструментов в
    коде нет. fields — пути в JSON-ответе, их значения идут в отпечаток; expect — обязательные значения:
    не совпало, ответ не JSON или поля нет — навигатор собран не так, как описан, и эксперимент не
    стартует (ValueError), а не меряет урезанного испытуемого под прежним именем.
    """
    tool = spec["tool"]
    text, is_error = client.call_tool(tool, dict(spec.get("arguments") or {}))
    if is_error:
        raise ValueError(f"проба навигатора {tool}: ошибка инструмента: {text[:300]}")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"проба навигатора {tool}: ответ не JSON: {text[:200]}") from e
    out: dict = {}
    for path in [*(spec.get("fields") or []), *(spec.get("expect") or {})]:
        try:
            out[path] = _dig(data, path)
        except KeyError:
            raise ValueError(f"проба навигатора {tool}: в ответе нет поля {path}") from None
    for path, want in (spec.get("expect") or {}).items():
        if out[path] != want:
            raise ValueError(
                f"проба навигатора {tool}: {path} = {out[path]!r}, ожидалось {want!r}"
                + (f" ({spec['hint']})" if spec.get("hint") else "")
            )
    return dict(sorted(out.items()))


def subject_identity(
    manifest: Manifest,
    entry,
    params: dict,
    nav_ident: dict,
    prompts: dict,
    tools_ident: list[dict] | None = None,
    agent_ident: dict | None = None,
    skills_ident: dict | None = None,
) -> dict:
    """Каноническое описание испытуемого — то, что хэшируется в отпечаток.

    nav_ident — готовый navigator_identity(): навигатор один на эксперимент, опрашивается раз.
    skills_ident — Materialized.identity() (этап 7): полный коммит и хэш разложенного дерева; без него —
    заявленное в манифесте (так считают только тесты: прогон всегда раскладывает скиллы до отпечатка).
    """
    skills = manifest.skills
    if skills_ident is not None:
        skills = skills_ident
    elif isinstance(skills, BaseModel):
        skills = skills.model_dump(exclude={"repo"})  # адрес — не испытуемый (harness/skills.py)
    rules = None
    if manifest.rules:
        rules = {"path": manifest.rules, "sha": _file_sha(PRISM / manifest.rules)}
    ident = {
        "model": model_identity(manifest.model, entry, params),
        "navigator": nav_ident,
        "edition": {
            "name": manifest.edition,
            "sha": _file_sha(PRISM / "editions" / f"{manifest.edition}.yaml"),
        },
        "prompts": _sha(_canon(prompts))[:16],
        # этап 6: агент — имя и хэш файла реестра (бюджет и надстройка промпта — часть испытуемого)
        "agent": (
            {
                "name": manifest.agent,
                "registry": _file_sha(_agents_dir() / f"{manifest.agent}.yaml"),
                **(agent_ident or {}),  # этап 6в: версия сервера агента; у встроенного цикла пусто
            }
            if manifest.agent
            else None
        ),
        "skills": skills,
        "rules": rules,
    }
    # этап 6б: ключ появляется только при наличии сервисов — у прежних испытуемых отпечаток прежний
    if manifest.tools:
        ident["tools"] = tools_ident or [{"name": n} for n in manifest.tools]
    return ident


def fingerprint(identity: dict) -> str:
    return _sha(_canon(identity))[:FP_LEN]


def stand_info() -> dict:
    """Стенд (НЕ испытуемый): коммит харнесса и чистота дерева — рядом с отпечатком, не в нём."""

    def git(*args: str) -> str:
        try:
            # аргументы — константы этого модуля, не ввод модели; git ищется по PATH, как везде в харнессе
            return subprocess.run(  # noqa: S603
                ["git", *args],  # noqa: S607
                cwd=PRISM,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    commit = git("rev-parse", "HEAD")
    return {
        "harness_commit": (commit or os.environ.get("PRISM_HARNESS_COMMIT", ""))[:12] or None,
        "dirty": bool(git("status", "--porcelain", "--untracked-files=no")) if commit else None,
    }


def answered_mismatch(api_model: str, answered: str) -> bool:
    """Ответила не та модель? Префикс провайдера («openai/…») и регистр не считаются подменой."""
    if not answered:
        return False
    a, b = api_model.lower(), answered.lower()
    return a != b and a.split("/")[-1] != b.split("/")[-1]
