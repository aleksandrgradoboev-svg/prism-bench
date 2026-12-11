"""Реалистичный трек (этап 9б): прогон расширения кандидата на типовой базе пользователя.

НАША доработка. В отличие от категории B (синтетическая конфигурация из спека, код кандидата общим
модулем) здесь база — DT, которую приносит пользователь (у нас — БП 3.0), а кандидат сдаёт работу
РАСШИРЕНИЕМ (исходники cfe; решение владельца 04.12.2026: на типовой на поддержке доработки делают
расширениями, и база между кандидатами возвращается снятием расширения).

Петля одного хода (проба 9б-0, 04.12.2026, учебная 8.5.4 в контейнере):
  предфильтр безопасности по всем .bsl расширения →
  /LoadConfigFromFiles -Extension + /UpdateDBCfg -Extension (кандидат) →
  то же для прогонного расширения призмы (фреймворк + модуль тестов задачи) →
  ENTERPRISE /C "ПризмаПрогон;<режим>;<result>;<эталон>;ОтключитьЛогикуНачалаРаботыСистемы" →
  /DeleteCfg -Extension обоих (ВСЕГДА, и при сбое) → проверка, что в базе не осталось расширений.

Тесты и снимок эталона исполняются в транзакции, которую фреймворк отменяет: данные не пишутся,
копия базы одна на прогон. Правильный ответ на чужой базе заранее неизвестен, поэтому сверка
дифференциальная: снимок снимается с ЭТАЛОННОГО расширения на той же базе и кэшируется по хэшу DT,
версии платформы, эталона и тестов.

Объявленные права роли проверяются по Rights.xml, выгруженному конфигуратором после применения
расширения. Безопасный режим может ограничивать фактические права в сеансе.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from . import local_runner as lr
from .real_rights import RoleRight, check_dump
from .runner import OneCRunResult, parse_result

RUNNER_EXT_NAME = "ПризмаПрогон"
RUNNER_TEMPLATE = Path(__file__).with_name("real_runner_ext")
TESTS_MODULE = Path("CommonModules") / "ПризмаТесты" / "Ext" / "Module.bsl"
CLIENT_MODULE = Path("Ext") / "ManagedApplicationModule.bsl"
CLIENT_TESTS_MARKER = "//<ПризмаКлиентскиеТесты>"
BSP_STARTUP_OFF = "ОтключитьЛогикуНачалаРаботыСистемы"
USER = "agent"  # пользователь бенчмарка в DT: полные права, ПУСТОЙ пароль (docs/bench-procedure.md)

RESTORE_TIMEOUT_S = 1800  # 2,4 ГБ DT на учебной 8.5.4: 144–410 с
EXT_STEP_TIMEOUT_S = 600
# старт сеанса БП ~45–60 с, тесты на большой базе — сверху; переменная — для отладки зависаний
ENTERPRISE_TIMEOUT_S = int(os.environ.get("PRISM_REAL_ENTERPRISE_TIMEOUT", "600"))
SNAPSHOT_PREFIX = "SNAPSHOT="
_BOM = "﻿"
_CFG_NAME_RE = re.compile(r"<Configuration\b.*?<Properties>.*?<Name>([^<]+)</Name>", re.DOTALL)


class DirtyBaseError(RuntimeError):
    """В копии базы остались расширения после хода — следующий ход мерил бы не то."""


@dataclass(frozen=True)
class BaseTemplate:
    """Файловая база, развёрнутая из DT один раз на (DT, версию платформы)."""

    ib: Path
    dt_sha256: str
    platform: str


def file_sha256(path: Path, chunk: int = 1 << 22) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(chunk):
            h.update(block)
    return h.hexdigest()


def tree_sha256(root: Path) -> str:
    """Хэш дерева файлов: относительные пути + содержимое, порядок — по пути."""
    h = hashlib.sha256()
    for f in sorted(p for p in root.rglob("*") if p.is_file()):
        h.update(f.relative_to(root).as_posix().encode("utf-8") + b"\0")
        h.update(f.read_bytes() + b"\0")
    return h.hexdigest()


def extension_name(ext_dir: Path) -> str | None:
    """Имя расширения из его Configuration.xml (None — не расширение или файл битый)."""
    cfg = ext_dir / "Configuration.xml"
    if not cfg.is_file():
        return None
    # XML кандидата недоверенный (его пишет модель) — не разбираем парсером, берём имя выражением
    m = _CFG_NAME_RE.search(cfg.read_text(encoding="utf-8-sig", errors="replace"))
    return m.group(1).strip() if m else None


def dangerous_calls(ext_dir: Path) -> list[str]:
    """Предфильтр безопасности категории B — по ВСЕМ модулям расширения кандидата."""
    hits: set[str] = set()
    for bsl in ext_dir.rglob("*.bsl"):
        text = bsl.read_text(encoding="utf-8-sig", errors="replace")
        hits.update(m.group(0) for m in lr._DANGEROUS_RE.finditer(text))
    return sorted(hits)


def build_runner_extension(tests_bsl: str, dest: Path, *, client: bool = False) -> Path:
    """Прогонное расширение задачи: шаблон фреймворка + модуль тестов задачи."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(RUNNER_TEMPLATE, dest)
    if client:
        module = dest / CLIENT_MODULE
        framework, marker, _ = module.read_text(encoding="utf-8-sig").partition(CLIENT_TESTS_MARKER)
        if not marker:
            raise ValueError("в прогонном расширении отсутствует место для клиентских тестов")
        module.write_text(framework + tests_bsl.lstrip(_BOM), encoding="utf-8-sig")
        return dest
    text = tests_bsl if tests_bsl.startswith(_BOM) else _BOM + tests_bsl
    (dest / TESTS_MODULE).write_text(text, encoding="utf-8")
    return dest


def etalon_key(base: BaseTemplate, etalon_ext: Path, tests_bsl: str) -> str:
    """Снимок эталона годен, пока не сменились DT, платформа, эталон и тесты."""
    h = hashlib.sha256()
    for part in (base.dt_sha256, base.platform, tree_sha256(etalon_ext), tests_bsl):
        h.update(part.encode("utf-8") + b"\0")
    return h.hexdigest()


def prepare_template(dt: Path, cache_root: Path, exe: Path) -> BaseTemplate:
    """База-шаблон из DT: разворачивается один раз, дальше берётся из кэша по хэшу DT.

    Восстановление — БЕЗ /N: в свежей пустой базе пользователей нет («Пользователь ИБ не
    идентифицирован», проба 04.12.2026). Готовность — отметка после кода 0, а не наличие
    1Cv8.1CD: пустая база тоже его имеет.
    """
    platform = exe.parent.parent.name
    dt_sha = file_sha256(dt)
    root = cache_root / f"{dt_sha[:16]}-{platform}"
    mark = root / "template.json"
    ib = root / "ib"
    if mark.is_file():
        return BaseTemplate(ib=ib, dt_sha256=dt_sha, platform=platform)
    if root.exists():
        shutil.rmtree(root)
    ib.mkdir(parents=True)
    ok, detail = lr._step(exe, ["CREATEINFOBASE", f"File={ib};Locale=ru_RU;"], root / "create.log")
    if not ok:
        raise RuntimeError(f"CREATEINFOBASE: {detail[:300]}")
    ok, detail = lr._step(
        exe,
        ["DESIGNER", "/F", str(ib), "/RestoreIB", str(dt)],
        root / "restore.log",
        RESTORE_TIMEOUT_S,
    )
    if not ok:
        raise RuntimeError(f"RestoreIB: {detail[:300]}")
    mark.write_text(
        json.dumps({"dt": dt.name, "dt_sha256": dt_sha, "platform": platform}, ensure_ascii=False),
        encoding="utf-8",
    )
    return BaseTemplate(ib=ib, dt_sha256=dt_sha, platform=platform)


def dump_config_sources(template: BaseTemplate, dest: Path, exe: Path) -> dict:
    """Выгрузка конфигурации шаблона в XML — источник индекса навигатора для реалистичного трека
    (НАШЕ, 11.12.2026). Выгружается та же база, на которой идут проверки: индекс и прогон не
    расходятся ни версией конфигурации, ни платформой. Расширения не выгружаются — их в DT нет.

    Готовность — source.json после кода 0 (как у шаблона): каталог без отметки — недовыгрузка,
    его индексировать нельзя. Возвращает содержимое отметки."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    log = dest.parent / f"{dest.name}.dump.log"
    ok, detail = lr._step(
        exe,
        ["DESIGNER", "/F", str(template.ib), "/N", USER, "/DumpConfigToFiles", str(dest)],
        log,
        RESTORE_TIMEOUT_S,
    )
    if not ok:
        raise RuntimeError(f"DumpConfigToFiles: {detail[:300]}")
    if not (dest / "Configuration.xml").is_file():
        raise RuntimeError("DumpConfigToFiles: в выгрузке нет Configuration.xml")
    mark = {
        "dt_sha256": template.dt_sha256,
        "platform": template.platform,
        "modules": sum(1 for _ in dest.rglob("*.bsl")),
    }
    (dest / "source.json").write_text(json.dumps(mark, ensure_ascii=False), encoding="utf-8")
    return mark


def working_copy(template: BaseTemplate, dest: Path) -> BaseTemplate:
    """Копия шаблона на прогон: одна на весь прогон, кандидаты базу не меняют."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(template.ib, dest)
    return BaseTemplate(ib=dest, dt_sha256=template.dt_sha256, platform=template.platform)


class RealRunner:
    """Ходы кандидатов на одной копии базы. Не потокобезопасен: учебная — один сеанс на базу."""

    def __init__(self, exe: Path, base: BaseTemplate, work_dir: Path):
        self.exe = exe
        self.base = base
        self.work = work_dir
        self.work.mkdir(parents=True, exist_ok=True)

    # --- платформа -------------------------------------------------------------------------
    def _designer(
        self, args: list[str], log: str, timeout: int = EXT_STEP_TIMEOUT_S
    ) -> tuple[bool, str]:
        return lr._step(
            self.exe,
            ["DESIGNER", "/F", str(self.base.ib), "/N", USER, *args],
            self.work / log,
            timeout,
        )

    def load_extension(self, ext_dir: Path, name: str, tag: str) -> tuple[bool, str]:
        ok, detail = self._designer(
            ["/LoadConfigFromFiles", str(ext_dir), "-Extension", name], f"{tag}-load.log"
        )
        if not ok:
            return False, f"загрузка: {detail}"
        ok, detail = self._designer(["/UpdateDBCfg", "-Extension", name], f"{tag}-apply.log")
        return ok, ("" if ok else f"применение: {detail}")

    def delete_extension(self, name: str) -> None:
        self._designer(["/DeleteCfg", "-Extension", name], f"delete-{name}.log")

    def loaded_extensions(self) -> list[str]:
        ok, detail = self._designer(["/DumpDBCfgList", "-AllExtensions"], "list.log")
        if not ok and detail.startswith("таймаут"):
            raise DirtyBaseError(f"состав расширений не прочитан: {detail}")
        text = (
            lr._decode((self.work / "list.log").read_bytes())
            if (self.work / "list.log").exists()
            else ""
        )
        return [line.strip() for line in text.splitlines() if line.strip()]

    def _enterprise(self, mode: str, result: Path, etalon: Path | None) -> tuple[bool, str]:
        result.unlink(missing_ok=True)
        param = f"{RUNNER_EXT_NAME};{mode};{result};{etalon or ''};{BSP_STARTUP_OFF}"
        code, windows = lr._run(
            [
                str(self.exe),
                "ENTERPRISE",
                "/F",
                str(self.base.ib),
                "/N",
                USER,
                "/C",
                param,
                "/DisableStartupDialogs",
                "/DisableStartupMessages",
            ],
            ENTERPRISE_TIMEOUT_S,
        )
        if code is None:
            return False, "таймаут сеанса ENTERPRISE" + (
                f"; окна процесса: {windows[:300]}" if windows else ""
            )
        return True, ""

    def _ensure_clean(self) -> None:
        left = self.loaded_extensions()
        if left:
            raise DirtyBaseError(f"после хода в базе остались расширения: {left}")

    def _check_declared_rights(self, name: str, checks: list[RoleRight]) -> tuple[str | None, str]:
        with TemporaryDirectory(prefix="rights-", dir=self.work) as directory:
            ok, detail = self._designer(
                ["/DumpConfigToFiles", directory, "-Extension", name], "rights-dump.log"
            )
            if not ok:
                return None, f"выгрузка прав расширения: {detail}"
            try:
                return check_dump(Path(directory), checks), ""
            except (OSError, ValueError) as error:
                return None, f"чтение выгрузки прав расширения: {error}"

    # --- ход ---------------------------------------------------------------------------------
    def _session(
        self,
        ext_dir: Path,
        tests_bsl: str,
        mode: str,
        etalon: Path | None,
        rights: list[RoleRight] | None = None,
    ) -> tuple[str | None, str, bool]:
        """(текст result | None, причина, вина_кандидата). Расширения снимаются всегда."""
        name = extension_name(ext_dir)
        if name is None:
            return None, "в каталоге кандидата нет Configuration.xml расширения", True
        if name == RUNNER_EXT_NAME:
            return (
                None,
                f"имя расширения {RUNNER_EXT_NAME} занято прогонным расширением призмы",
                True,
            )
        result = self.work / f"result-{mode}.txt"
        loaded: list[str] = []
        try:
            ok, detail = self.load_extension(ext_dir, name, "cand")
            loaded.append(name)
            if not ok:
                return None, f"расширение кандидата: {detail}", True
            # ось S: загрузка и применение модули не компилируют — синтаксис проверяем отдельно
            ok, detail = self._designer(
                ["/CheckModules", "-ThinClient", "-Server", "-Extension", name], "cand-check.log"
            )
            if not ok:
                return None, f"модули расширения кандидата не компилируются: {detail}", True
            if rights is not None:
                text, detail = self._check_declared_rights(name, rights)
                return text, detail, False
            runner_dir = build_runner_extension(
                tests_bsl, self.work / "runner-ext", client=mode == "клиент"
            )
            ok, detail = self.load_extension(runner_dir, RUNNER_EXT_NAME, "runner")
            loaded.append(RUNNER_EXT_NAME)
            if not ok:
                return None, f"прогонное расширение: {detail}", False
            ok, detail = self._designer(
                ["/CheckModules", "-ThinClient", "-Server", "-Extension", RUNNER_EXT_NAME],
                "runner-check.log",
            )
            if not ok:
                return None, f"модули прогонного расширения не компилируются: {detail}", False
            ok, detail = self._enterprise(mode, result, etalon)
            if not ok:
                return None, detail, False
            if not result.exists():
                return None, "result не создан", False
            return result.read_text(encoding="utf-8-sig", errors="replace"), "", False
        finally:
            for ext in reversed(loaded):
                self.delete_extension(ext)
            self._ensure_clean()

    def run_candidate(
        self,
        cand_ext: Path,
        tests_bsl: str,
        etalon_snapshot: Path | None = None,
        *,
        rights: list[RoleRight] | None = None,
        client: bool = False,
    ) -> OneCRunResult:
        """Ход кандидата: расширение кандидата + тесты задачи → PASSED/TOTAL (формат вендора)."""
        hits = dangerous_calls(cand_ext)
        if hits:
            return OneCRunResult(
                status="no_result",
                infra_detail=f"предфильтр безопасности: {', '.join(hits)[:200]} — не запускаем, не измерено",
            )
        mode = "клиент" if client else "проверка"
        text, detail, candidate_fault = self._session(
            cand_ext, tests_bsl, mode, etalon_snapshot, rights
        )
        if text is None:
            return OneCRunResult(
                status="candidate_error" if candidate_fault else "no_result",
                infra_detail=detail[:500],
            )
        if text.startswith("ОШИБКА ФРЕЙМВОРКА"):
            return OneCRunResult(status="no_result", infra_detail=text[:500])
        return parse_result(text, None)

    def capture_snapshot(self, etalon_ext: Path, tests_bsl: str, cache_dir: Path) -> Path:
        """Снимок эталона на этой базе; кэш по etalon_key. Сбой эталона — ошибка стенда, не кандидата."""
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / f"{etalon_key(self.base, etalon_ext, tests_bsl)}.snapshot"
        if target.is_file():
            return target
        text, detail, _ = self._session(etalon_ext, tests_bsl, "снимок", None)
        if text is None or not text.startswith(SNAPSHOT_PREFIX):
            raise RuntimeError(f"снимок эталона не снят: {detail or (text or '')[:300]}")
        target.write_text(text[len(SNAPSHOT_PREFIX) :].strip(), encoding="utf-8")
        return target
