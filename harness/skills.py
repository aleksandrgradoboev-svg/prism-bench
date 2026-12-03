"""Слой скиллов испытуемого (НАША доработка, этап 7): «репозиторий + коммит», как есть.

Манифест испытуемого задаёт скиллы так:

    skills:
      repo: https://github.com/Nikolay-Shirokov/cc-1c-skills   # URL или путь к локальному git-репозиторию
      commit: 2299e17                                           # обязателен: без коммита числа несравнимы
      path: .claude/skills                                      # каталог скиллов внутри репозитория
      mode: full | descriptions                                 # descriptions — только SKILL.md, без скриптов
      include: [db-create, epf-build]                           # необязательно; по умолчанию — все

Скиллы НЕ правятся (решение 30.11.2026: «если переписывать скиллы под Линукс, это уже не тест»): харнесс
берёт дерево каталога `path` ровно на коммите и раскладывает его в work/skills/trees/<…>. Режим
descriptions — рука «только описания» (гипотеза H3): из каждого скилла остаётся SKILL.md, налог описаний
в контексте тот же, а исполнять нечего.

Отпечаток — коммит (полный), путь, режим, отбор, число скиллов и хэш разложенного дерева (пути + хэши
файлов). Адрес репозитория в отпечаток НЕ идёт: клон Широкова с GitHub и его зеркало на том же коммите —
один испытуемый; адрес пишется рядом, в запись эксперимента.

Детерминизм дерева: `git archive` с core.autocrlf=false — байты как в репозитории, на любой машине одни.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, field_validator

from harness.loaders import PRISM

SKILLS_ROOT = PRISM / "work" / "skills"
SKILL_FILE = "SKILL.md"
_MARK = ".prism-skills.json"  # отметка готового дерева: повторный прогон не раскладывает заново


class SkillsSpec(BaseModel):
    repo: str
    commit: str
    path: str = ""
    mode: Literal["full", "descriptions"] = "full"
    include: list[str] | None = None

    @field_validator("commit")
    @classmethod
    def _commit(cls, v: str) -> str:
        v = v.strip().lower()
        if len(v) < 7 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError(f"commit — хэш коммита (не короче 7 знаков), а не {v!r}: ветка плывёт")
        return v

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        p = PurePosixPath(v.replace("\\", "/").strip("/"))
        if p.is_absolute() or ".." in p.parts:
            raise ValueError(f"path — каталог внутри репозитория, а не {v!r}")
        return "" if str(p) == "." else str(p)


@dataclass
class Materialized:
    dir: Path  # каталог, где лежат <скилл>/SKILL.md
    commit: str  # полный хэш
    names: list[str]
    tree: str  # хэш разложенного дерева

    def identity(self, spec: SkillsSpec) -> dict:
        return {
            "commit": self.commit,
            "path": spec.path,
            "mode": spec.mode,
            "include": sorted(spec.include) if spec.include else None,
            "count": len(self.names),
            "tree": self.tree,
        }


class SkillsError(RuntimeError):
    """Слой скиллов не собрать — эксперимент не стартует (а не меряет «без скиллов» под их именем)."""


def safe_repo(repo: str) -> str:
    """Адрес репозитория без учётных данных — для записи эксперимента и отметки дерева."""
    if "://" not in repo:
        return repo
    p = urlparse(repo)
    host = p.hostname or ""
    if p.port:
        host += f":{p.port}"
    return p._replace(netloc=host, query="", fragment="").geturl()


def git_exe() -> str:
    return os.environ.get("PRISM_GIT", "").strip() or "git"


def _git(args: list[str], cwd: Path | None = None, binary: bool = False):
    cmd = [git_exe(), "-c", "core.autocrlf=false"]
    if cwd is not None:
        # Кэш клона — наш каталог в work/, но создать его мог другой пользователь (хост — владелец,
        # контейнер ходит под ContainerUser): git тогда отказывает «dubious ownership» (живая проверка
        # 03.12.2026). Доверие — только этому каталогу, не safe.directory=*.
        cmd += ["-c", f"safe.directory={Path(cwd).resolve().as_posix()}"]
    cmd += args
    try:
        # аргументы — из манифеста испытуемого (репозиторий, коммит, путь), не ввод модели
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=600)  # noqa: S603
    except FileNotFoundError as e:
        raise SkillsError(f"git не найден ({git_exe()}): задайте PRISM_GIT") from e
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace").strip()
        raise SkillsError(f"git {' '.join(args[:2])}: {err[:400]}")
    return r.stdout if binary else r.stdout.decode("utf-8", "replace").strip()


def _clone(repo: str, root: Path) -> Path:
    key = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:12]
    dst = root / "repos" / key
    if not (dst / "HEAD").exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        _git(["clone", "--bare", "--quiet", repo, str(tmp)])
        tmp.rename(dst)
    return dst


def _resolve(repo_dir: Path, commit: str) -> str:
    try:
        return _git(["rev-parse", "--verify", f"{commit}^{{commit}}"], cwd=repo_dir)
    except (
        SkillsError
    ):  # коммита нет в кэше — догоняем (новые коммиты, короткий хэш свежего коммита)
        _git(["fetch", "--quiet", "origin", "+refs/heads/*:refs/heads/*"], cwd=repo_dir)
        try:
            _git(["fetch", "--quiet", "origin", commit], cwd=repo_dir)
        except SkillsError:
            pass  # сервер не отдаёт коммит по хэшу — хватит веток
        return _git(["rev-parse", "--verify", f"{commit}^{{commit}}"], cwd=repo_dir)


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in root.rglob("*") if p.is_file() and p.name != _MARK):
        rel = f.relative_to(root).as_posix()
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()[:16]


def skill_names(root: Path) -> list[str]:
    return sorted(p.parent.name for p in root.glob(f"*/{SKILL_FILE}"))


def _extract(archive: bytes, dst: Path, spec: SkillsSpec) -> None:
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        members = []
        for m in tar.getmembers():
            pp = PurePosixPath(m.name)
            parts = pp.parts
            if not parts or pp.is_absolute() or m.issym() or m.islnk() or ".." in parts:
                continue  # дерево из чужого репозитория: ссылки и выход наружу не раскладываем
            if spec.include is not None and parts[0] not in spec.include:
                continue
            if (
                spec.mode == "descriptions"
                and m.isfile()
                and not (len(parts) == 2 and parts[1] == SKILL_FILE)
            ):
                continue  # «только описания»: из скилла остаётся SKILL.md, скриптов нет
            members.append(m)
        if hasattr(tarfile, "data_filter"):  # 3.12 / поздние 3.10–3.11; на прочих — отбор выше
            tar.extractall(dst, members=members, filter="data")
        else:
            tar.extractall(dst, members=members)  # noqa: S202 — ссылки и выход наружу отброшены выше


def check_skills_delivery(edition_mode: str, agent_name: str) -> None:
    """Скиллы в отпечатке, но не у модели — это ложь отпечатка. Отказ до прогона, если слою некуда ехать.

    Скиллы получает только агент (издание agent), и только тот, чей адаптер их доставляет: в его файле
    agents/<имя>.yaml поле `skills` описывает способ доставки (родной механизм агента). Нет поля —
    доставка не сделана, прогон не стартует.
    """
    if edition_mode != "agent":
        raise SkillsError(
            f"скиллы задаются только изданию agent (у издания mode={edition_mode!r} модель их не видит)"
        )
    from harness.agents import registry as agent_registry

    cfg = agent_registry.load(agent_name)
    if not cfg.get("skills"):
        raise SkillsError(
            f"агент {agent_name}: доставка скиллов не описана (agents/{agent_name}.yaml, поле skills) — "
            f"прогон со скиллами в отпечатке, но без скиллов у модели, был бы чужим испытуемым"
        )


def frontmatter(text: str) -> dict:
    """Шапка SKILL.md (YAML между `---`); нет шапки или она не разбирается — пусто."""
    import yaml

    lines = text.lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end = next((i for i, s in enumerate(lines[1:], 1) if s.strip() == "---"), None)
    if end is None:
        return {}
    try:
        data = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def catalog(layer: Materialized) -> list[dict]:
    """Скиллы слоя для модели: имя, описание и флаг disable-model-invocation (по шапке SKILL.md)."""
    out = []
    for name in layer.names:
        fm = frontmatter(
            (layer.dir / name / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        )
        out.append(
            {
                "name": name,
                "description": " ".join(str(fm.get("description") or "").split()),
                "hidden": fm.get("disable-model-invocation") is True,
            }
        )
    return out


def read_skill_file(layer: Materialized, name: str, file: str = "SKILL.md") -> str:
    """Текст файла скилла (по умолчанию SKILL.md) — только внутри каталога скилла; иначе ValueError."""
    if name not in layer.names:
        raise ValueError(f"скилла {name!r} нет")
    rel = PurePosixPath((file or "SKILL.md").replace("\\", "/"))
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ValueError(f"путь {file!r} вне каталога скилла")
    path = layer.dir / name / Path(*rel.parts)
    if not path.is_file():
        raise ValueError(f"в скилле {name} нет файла {rel}")
    return path.read_text(encoding="utf-8", errors="replace")


def own_skills(items: list[dict], fields: tuple[str, ...]) -> dict:
    """Свои скиллы агента — для отпечатка: имена, число и хэш по полям `fields` (решение 03.12.2026).

    Свои скиллы — часть агента «как есть»; их набор меняет испытуемого так же, как версия сервера. Пути
    в хэш не идут (они про раскладку, а не про то, что видит модель). Список — тот, что агент отдаёт
    модели, а не содержимое диска: скилл с disable-model-invocation модель не видит и в счёт не идёт.
    """
    rows = sorted(
        [str(it.get("name") or "")] + [str(it.get(f) or "") for f in fields] for it in items
    )
    digest = hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()[:16]
    return {"count": len(rows), "names": [r[0] for r in rows], "hash": digest}


def check_name_clash(agent_name: str, own: dict | None, layer: Materialized) -> None:
    """Скилл слоя с именем своего скилла агента — отказ до прогона: какой из двух увидит модель, решает
    агент, и отпечаток соврал бы в любую сторону."""
    clash = sorted(set((own or {}).get("names") or []) & set(layer.names))
    if clash:
        raise SkillsError(
            f"агент {agent_name}: скиллы слоя совпадают по имени со своими скиллами агента: "
            f"{', '.join(clash)} — подмена была бы тихой; сузьте слой (include) или смените агента"
        )


def materialize(spec: SkillsSpec, root: Path = SKILLS_ROOT) -> Materialized:
    """Дерево скиллов на коммите → work/skills/trees/<коммит>-<режим>-<отбор>/."""
    repo_dir = _clone(spec.repo, root)
    full = _resolve(repo_dir, spec.commit)
    sel = hashlib.sha256(
        json.dumps([spec.path, sorted(spec.include or [])], ensure_ascii=False).encode()
    ).hexdigest()[:8]
    dst = root / "trees" / f"{full[:12]}-{spec.mode}-{sel}"
    mark = dst / _MARK
    if mark.exists():
        info = json.loads(mark.read_text(encoding="utf-8"))
        if info.get("tree") == tree_hash(dst):  # отметка не врёт: дерево не трогали руками
            return Materialized(dst, full, skill_names(dst), info["tree"])
    shutil.rmtree(dst, ignore_errors=True)
    dst.mkdir(parents=True)
    treeish = f"{full}:{spec.path}" if spec.path else full
    try:
        archive = _git(["archive", "--format=tar", treeish], cwd=repo_dir, binary=True)
    except SkillsError as e:
        raise SkillsError(
            f"в {safe_repo(spec.repo)}@{full[:12]} нет каталога {spec.path!r}: {e}"
        ) from e
    _extract(archive, dst, spec)
    names = skill_names(dst)
    where = f"{safe_repo(spec.repo)}@{full[:12]}:{spec.path or '/'}"
    if spec.include:
        missing = sorted(set(spec.include) - set(names))
        if missing:
            raise SkillsError(f"include: нет скиллов {missing} в {where}")
    if not names:
        raise SkillsError(f"{where} — ни одного <скилл>/{SKILL_FILE}")
    tree = tree_hash(dst)
    mark.write_text(
        json.dumps({"repo": safe_repo(spec.repo), "commit": full, "tree": tree}), encoding="utf-8"
    )
    return Materialized(dst, full, names, tree)
