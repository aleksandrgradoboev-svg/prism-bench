"""Один набор проверок 9б-2 для обычного и сравнительного прогонов."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from . import realistic as rl
from .real_effective_rights import run_effective_rights
from .real_rights import RoleRight, parse_checks
from .runner import OneCRunResult


@dataclass(frozen=True)
class RealCheck:
    mode: str
    sha256: str
    tests_bsl: str = ""
    rights: list[RoleRight] | None = None
    etalon: Path | None = None
    ibcmd: Path | None = None


def load_check(
    mode: str, path: Path, etalon: Path | None = None, ibcmd: Path | None = None
) -> RealCheck:
    if mode not in {"server", "client", "rights", "effective-rights"}:
        raise ValueError(f"неизвестный режим проверок: {mode}")
    if etalon is not None and mode != "server":
        raise ValueError("эталонный снимок доступен в серверном режиме (--tests)")
    if mode == "effective-rights" and (ibcmd is None or not ibcmd.is_file()):
        raise ValueError("режим effective-rights требует путь к утилите ibcmd")
    if ibcmd is not None and mode != "effective-rights":
        raise ValueError("ibcmd применяется в режиме effective-rights")
    content = path.read_bytes()
    text = content.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    sha256 = hashlib.sha256(content).hexdigest()
    if mode in {"rights", "effective-rights"}:
        return RealCheck(mode, sha256, rights=parse_checks(text), ibcmd=ibcmd)
    return RealCheck(mode, sha256, tests_bsl=text, etalon=etalon)


def run_check(
    exe: Path,
    template: rl.BaseTemplate,
    run_root: Path,
    candidate: Path,
    check: RealCheck,
    snapshot_cache: Path,
) -> tuple[OneCRunResult, Path | None]:
    if check.mode == "effective-rights":
        if check.rights is None or check.ibcmd is None:
            raise ValueError("режим effective-rights требует критерии проверки и ibcmd")
        return run_effective_rights(
            exe, template, run_root / "work", candidate, check.rights, check.ibcmd
        ), None

    base = rl.working_copy(template, run_root / "ib")
    runner = rl.RealRunner(exe, base, run_root / "work")
    snapshot = (
        runner.capture_snapshot(check.etalon, check.tests_bsl, snapshot_cache)
        if check.etalon is not None
        else None
    )
    result = runner.run_candidate(
        candidate, check.tests_bsl, snapshot, rights=check.rights, client=check.mode == "client"
    )
    return result, snapshot
