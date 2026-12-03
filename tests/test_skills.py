"""Этап 7: слой скиллов — «репозиторий + коммит», как есть. Без сети: репозиторий — временный локальный."""

from __future__ import annotations

import subprocess

import pytest

from harness import skills as sk
from harness import subject as subj
from harness.loaders import load_generation


def git(cwd, *args) -> str:
    r = subprocess.run(  # noqa: S603 — аргументы — константы теста
        [sk.git_exe(), "-c", "core.autocrlf=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """Репозиторий с двумя скиллами в .claude/skills и мусором рядом; → (путь, коммит1, коммит2)."""
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q")
    git(r, "config", "user.email", "t@example.invalid")
    git(r, "config", "user.name", "t")
    s = r / ".claude" / "skills"
    (s / "db-create" / "scripts").mkdir(parents=True)
    (s / "db-create" / "SKILL.md").write_text("---\nname: db-create\n---\nбаза\n", encoding="utf-8")
    (s / "db-create" / "scripts" / "db-create.ps1").write_bytes(b"Write-Host 1\r\n")
    (s / "epf-build").mkdir()
    (s / "epf-build" / "SKILL.md").write_text("---\nname: epf-build\n---\n", encoding="utf-8")
    (s / "epf-build" / "build.py").write_text("print(1)\n", encoding="utf-8")
    (r / "README.md").write_text("не скилл\n", encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "1")
    c1 = git(r, "rev-parse", "HEAD")
    (s / "epf-build" / "SKILL.md").write_text(
        "---\nname: epf-build\n---\nновее\n", encoding="utf-8"
    )
    git(r, "commit", "-qam", "2")
    c2 = git(r, "rev-parse", "HEAD")
    return r, c1, c2


def spec(repo, commit, **kw) -> sk.SkillsSpec:
    return sk.SkillsSpec(repo=str(repo), commit=commit, path=".claude/skills", **kw)


def files(root) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} - {sk._MARK}


def test_full_tree_as_is_at_commit(repo, tmp_path):
    r, c1, _ = repo
    m = sk.materialize(spec(r, c1[:7]), tmp_path / "w")
    assert m.commit == c1 and m.names == ["db-create", "epf-build"]
    assert files(m.dir) == {
        "db-create/SKILL.md",
        "db-create/scripts/db-create.ps1",
        "epf-build/SKILL.md",
        "epf-build/build.py",
    }
    # байты как в репозитории: CRLF не превращается и не теряется
    assert (m.dir / "db-create" / "scripts" / "db-create.ps1").read_bytes() == b"Write-Host 1\r\n"
    assert "новее" not in (m.dir / "epf-build" / "SKILL.md").read_text(encoding="utf-8")


def test_second_call_reuses_tree_and_keeps_hash(repo, tmp_path):
    r, c1, _ = repo
    a = sk.materialize(spec(r, c1), tmp_path / "w")
    b = sk.materialize(spec(r, c1), tmp_path / "w")
    assert (a.dir, a.tree) == (b.dir, b.tree)


def test_tampered_tree_is_rebuilt(repo, tmp_path):
    r, c1, _ = repo
    a = sk.materialize(spec(r, c1), tmp_path / "w")
    (a.dir / "epf-build" / "SKILL.md").write_text("правка руками", encoding="utf-8")
    b = sk.materialize(spec(r, c1), tmp_path / "w")
    assert b.tree == a.tree and "правка" not in (b.dir / "epf-build" / "SKILL.md").read_text(
        "utf-8"
    )


def test_descriptions_mode_keeps_only_skill_md(repo, tmp_path):
    r, c1, _ = repo
    m = sk.materialize(spec(r, c1, mode="descriptions"), tmp_path / "w")
    assert files(m.dir) == {"db-create/SKILL.md", "epf-build/SKILL.md"}


def test_include_selects_and_unknown_name_refuses(repo, tmp_path):
    r, c1, _ = repo
    m = sk.materialize(spec(r, c1, include=["epf-build"]), tmp_path / "w")
    assert m.names == ["epf-build"]
    with pytest.raises(sk.SkillsError, match="нет скиллов"):
        sk.materialize(spec(r, c1, include=["нет-такого"]), tmp_path / "w2")


def test_every_layer_change_changes_identity(repo, tmp_path):
    r, c1, c2 = repo
    w = tmp_path / "w"
    ids = [
        sk.materialize(s, w).identity(s)
        for s in (
            spec(r, c1),
            spec(r, c2),
            spec(r, c1, mode="descriptions"),
            spec(r, c1, include=["db-create"]),
        )
    ]
    assert len({subj.fingerprint(i) for i in ids}) == 4


def test_repo_address_is_not_identity(repo, tmp_path):
    """Тот же коммит из другого адреса (зеркало) — тот же испытуемый."""
    r, c1, _ = repo
    mirror = tmp_path / "mirror"
    git(tmp_path, "clone", "-q", str(r), str(mirror))
    a = sk.materialize(spec(r, c1), tmp_path / "w")
    b = sk.materialize(spec(mirror, c1), tmp_path / "w")
    assert a.identity(spec(r, c1)) == b.identity(spec(mirror, c1))


def test_missing_commit_and_path_refuse(repo, tmp_path):
    r, c1, _ = repo
    with pytest.raises(sk.SkillsError):
        sk.materialize(spec(r, "0" * 40), tmp_path / "w")
    with pytest.raises(sk.SkillsError, match="нет каталога"):
        sk.materialize(sk.SkillsSpec(repo=str(r), commit=c1, path="нет/тут"), tmp_path / "w")
    with pytest.raises(sk.SkillsError, match="ни одного"):
        sk.materialize(sk.SkillsSpec(repo=str(r), commit=c1, path=".claude"), tmp_path / "w")


@pytest.mark.parametrize("bad", ["main", "abc", "HEAD~1"])
def test_commit_must_be_a_hash(bad):
    with pytest.raises(ValueError, match="хэш коммита"):
        sk.SkillsSpec(repo="x", commit=bad)


@pytest.mark.parametrize("bad", ["../x", "a/../../x"])
def test_path_stays_inside_repo(bad):
    with pytest.raises(ValueError, match="внутри репозитория"):
        sk.SkillsSpec(repo="x", commit="abcdef1", path=bad)


@pytest.mark.parametrize(
    "given,want",
    [("/.claude/skills/", ".claude/skills"), (".claude\\skills", ".claude/skills"), ("", "")],
)
def test_path_is_normalized_from_repo_root(given, want):
    assert sk.SkillsSpec(repo="x", commit="abcdef1", path=given).path == want


def test_safe_repo_drops_credentials():
    got = sk.safe_repo("https://x-access-token:SECRET@github.com/o/r.git?t=zzz")
    assert got == "https://github.com/o/r.git" and "SECRET" not in got
    assert sk.safe_repo("C:/repos/skills") == "C:/repos/skills"


def test_skills_need_agent_edition_and_declared_delivery():
    with pytest.raises(sk.SkillsError, match="только изданию agent"):
        sk.check_skills_delivery("single-shot", "builtin")
    # встроенный цикл доставку скиллов пока не описывает — прогон со скиллами не стартует
    with pytest.raises(sk.SkillsError, match="доставка скиллов не описана"):
        sk.check_skills_delivery("agent", "builtin")
    # Бисмарк слой не принимает (копия набора уже в связке), DoC&coD — принимает (этап 7б)
    with pytest.raises(sk.SkillsError, match="доставка скиллов не описана"):
        sk.check_skills_delivery("agent", "bismarck")
    sk.check_skills_delivery("agent", "docicod")


def test_subject_identity_takes_materialized_skills():
    gen = load_generation()
    key = "glm53_flash_litellm"
    m = subj.Manifest(
        model=key, skills=sk.SkillsSpec(repo="https://a/b", commit="abcdef1", mode="descriptions")
    )
    nav = {"name": "spec", "kind": "spec", "registry": "x"}

    def fp(skills_ident=None, manifest=m):
        ident = subj.subject_identity(
            manifest, gen.models[key], gen.params, nav, gen.prompts, skills_ident=skills_ident
        )
        return subj.fingerprint(ident), ident

    declared, ident = fp()
    assert ident["skills"]["mode"] == "descriptions" and "repo" not in ident["skills"]
    resolved, ident = fp({"commit": "a" * 40, "tree": "t1"})
    assert ident["skills"] == {"commit": "a" * 40, "tree": "t1"}
    assert len({declared, resolved, fp({"commit": "a" * 40, "tree": "t2"})[0]}) == 3
    # без слоя скиллов — отпечаток как до этапа 7 (ключ None)
    assert fp(manifest=subj.Manifest(model=key))[1]["skills"] is None


def test_name_clash_with_agent_own_skills_refuses(tmp_path):
    layer = sk.Materialized(tmp_path, "a" * 40, ["db-create", "epf-build"], "t" * 16)
    sk.check_name_clash("docicod", {"names": ["grill-me"]}, layer)  # без пересечения — молча
    sk.check_name_clash("builtin", None, layer)  # своих скиллов нет вовсе
    with pytest.raises(sk.SkillsError, match="epf-build"):
        sk.check_name_clash("bismarck", {"names": ["cf-info", "epf-build"]}, layer)


def test_own_skills_counts_what_model_sees():
    own = sk.own_skills(
        [{"name": "b", "description": "2"}, {"name": "a", "description": "1"}], ("description",)
    )
    assert own["count"] == 2 and own["names"] == ["a", "b"]
    # порядок выдачи сервера отпечаток не меняет
    again = sk.own_skills(
        [{"name": "a", "description": "1"}, {"name": "b", "description": "2"}], ("description",)
    )
    assert again["hash"] == own["hash"]
