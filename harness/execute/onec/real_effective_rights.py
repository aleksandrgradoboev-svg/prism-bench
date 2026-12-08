"""Проверка прав в сеансе временного пользователя на одноразовой копии БП."""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from harness.execute.sandbox import candidate_env

from . import local_runner as lr
from . import realistic as rl
from .real_rights import RoleRight
from .runner import OneCRunResult, parse_result

_SERVER_MODULE = Path("CommonModules/ПризмаПрогон_Сервер/Ext/Module.bsl")
_INPUT_NAME = re.compile(r"\w+(?:\.\w+)*")
_CANDIDATE_EXTENSION = "PrismRightsCandidate"
_OBSERVER_EXTENSION = "PrismRightsObserver"


def _validate_role_extension(source: Path) -> None:
    for path in source.rglob("*"):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ValueError(f"ссылка в исходниках расширения: {path.name}")
        if path.is_dir():
            continue
        suffix = path.suffix.lower()
        if suffix == ".xml":
            continue
        if suffix == ".bsl" and all(
            not line.strip() or line.lstrip().startswith("//")
            for line in path.read_text(encoding="utf-8-sig").splitlines()
        ):
            continue
        raise ValueError(
            f"для проверки фактических прав нужно расширение без исполняемых модулей и вложений: {path.name}"
        )


def _criteria_module(groups: list[list[tuple[int, RoleRight]]]) -> str:
    source = ["Функция ПризмаПрава_Критерии(Индекс)", "\tМассивПроверок = Новый Массив;"]
    for index, checks in enumerate(groups, 1):
        keyword = "Если" if index == 1 else "ИначеЕсли"
        source.append(f"\t{keyword} Индекс = {index} Тогда")
        for _, check in checks:
            source.append(
                f'\t\tМассивПроверок.Добавить(Новый Структура("Объект,Право", "{check.object}", "{check.right}"));'
            )
    source.extend(["\tКонецЕсли;", "\tВозврат МассивПроверок;", "КонецФункции"])
    return "\n".join(source) + "\n"


def _rename_extension(source: Path, name: str) -> bool:
    # Windows ibcmd в контейнере может терять кириллицу в аргументах командной строки.
    config = source / "Configuration.xml"
    text = config.read_text(encoding="utf-8-sig")
    match = rl._CFG_NAME_RE.search(text)
    if match is None:
        return False
    config.write_text(text[: match.start(1)] + name + text[match.end(1) :], encoding="utf-8-sig")
    return True


def _instrument(root: Path, groups: list[list[tuple[int, RoleRight]]]) -> Path:
    path = root / "observer"
    shutil.copytree(rl.RUNNER_TEMPLATE, path)
    if not _rename_extension(path, _OBSERVER_EXTENSION):
        raise RuntimeError("шаблон прогонного расширения без имени конфигурации")
    server = Path(__file__).with_name("effective_rights.bsl").read_text(encoding="utf-8-sig")
    client = Path(__file__).with_name("effective_rights_client.bsl").read_text(encoding="utf-8-sig")
    (path / _SERVER_MODULE).write_text(
        server + "\n" + _criteria_module(groups), encoding="utf-8-sig"
    )
    (path / rl.CLIENT_MODULE).write_text(client, encoding="utf-8-sig")
    return path


def _disable_safe_mode(ibcmd: Path, runner: rl.RealRunner, name: str) -> None:
    log = runner.work / f"ibcmd-{name}.log"
    log.unlink(missing_ok=True)
    details = []
    for operation in (("update", "--safe-mode=no"), ("info",)):
        command = [
            str(ibcmd),
            "infobase",
            "config",
            "extension",
            *operation,
            f"--name={name}",
            f"--db-path={runner.base.ib.resolve()}",
            f"--user={rl.USER}",
        ]
        result = subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            env=candidate_env(),
            timeout=rl.EXT_STEP_TIMEOUT_S,
            check=False,
        )
        detail = lr._decode(result.stdout + result.stderr)
        details.append(detail)
        log.write_text("\n".join(details), encoding="utf-8")
        if result.returncode != 0:
            raise RuntimeError(
                f"ibcmd {operation[0]}, расширение {name}, код {result.returncode}: {detail[:300]}"
            )
    if not re.search(r"(?im)^safe-mode\s*:\s*no\s*$", details[-1]):
        raise RuntimeError(f"ibcmd не подтвердил свойства расширения {name}")


def _session(runner: rl.RealRunner, mode: str, user: str, role: str, index: int) -> str:
    marker = uuid4().hex
    pattern = re.compile(rb"PRISM_EFFECTIVE " + marker.encode() + rb' ([^"\r\n]*) END"')
    result: str | None = None

    def result_written() -> bool:
        nonlocal result
        for log in (runner.base.ib / "1Cv8Log").glob("*.lgp"):
            try:
                match = pattern.search(log.read_bytes())
            except OSError:
                continue
            if match:
                result = match[1].decode("utf-8", errors="replace")
                return True
        return False

    arguments = f"{rl.RUNNER_EXT_NAME};{mode};{marker};{user};{role};{index};{rl.BSP_STARTUP_OFF}"
    command = [
        str(runner.exe),
        "ENTERPRISE",
        "/F",
        str(runner.base.ib),
        "/N",
        rl.USER if mode == "подготовка" else user,
        "/C",
        arguments,
        "/DisableStartupDialogs",
        "/DisableStartupMessages",
    ]
    started = time.monotonic()
    code, windows = lr._run(command, rl.ENTERPRISE_TIMEOUT_S, stop_when=result_written)
    if result is None:
        result_written()
    if result is None:
        raise RuntimeError(
            f"{mode}, роль {role}: нет записи результата, код {code}. {windows[:300]}"
        )
    with (runner.work / "effective-rights.log").open("a", encoding="utf-8") as log:
        log.write(f"{mode}\t{user}\t{role}\t{result}\t{time.monotonic() - started:.1f} с\n")
    if result.startswith("ERROR "):
        raise RuntimeError(f"{mode}, роль {role}: {result[6:]}")
    return result


def _run_checks(
    runner: rl.RealRunner, root: Path, candidate: Path, checks: list[RoleRight], ibcmd: Path
) -> OneCRunResult:
    # После отключения безопасного режима исполняются только проверенные файлы этой копии.
    source = root / "candidate"
    shutil.copytree(candidate, source, symlinks=True)
    try:
        _validate_role_extension(source)
    except (OSError, ValueError) as error:
        return OneCRunResult(status="no_result", infra_detail=str(error)[:500])
    name = _CANDIDATE_EXTENSION
    if not _rename_extension(source, name):
        return OneCRunResult(status="candidate_error", infra_detail="некорректное имя расширения")
    ok, detail = runner.load_extension(source, name, "candidate")
    if not ok:
        return OneCRunResult(status="candidate_error", infra_detail=detail)

    dump = root / "dump"
    dump.mkdir()
    ok, detail = runner._designer(
        ["/DumpConfigToFiles", str(dump), "-Extension", name], "rights-dump.log"
    )
    if not ok or not (dump / "Configuration.xml").is_file():
        raise RuntimeError(f"не получена выгрузка расширения: {detail}")

    groups: dict[str, list[tuple[int, RoleRight]]] = {}
    verdicts = ["MISSING_ROLE"] * len(checks)
    for index, check in enumerate(checks):
        if (dump / "Roles" / f"{check.role}.xml").is_file():
            groups.setdefault(check.role, []).append((index, check))

    if groups:
        probe = _instrument(root, list(groups.values()))
        ok, detail = runner.load_extension(probe, _OBSERVER_EXTENSION, "observer")
        if not ok:
            raise RuntimeError(f"прогонное расширение: {detail}")
        ok, detail = runner._designer(
            ["/CheckModules", "-ThinClient", "-Server", "-Extension", _OBSERVER_EXTENSION],
            "observer-check.log",
        )
        if not ok:
            raise RuntimeError(f"модули прогонного расширения: {detail}")
        for extension in (name, _OBSERVER_EXTENSION):
            _disable_safe_mode(ibcmd, runner, extension)
        for index, (role, group) in enumerate(groups.items(), 1):
            user = f"PrismRole_{uuid4().hex[:12]}"
            if _session(runner, "подготовка", user, role, index) != "READY":
                raise RuntimeError(f"пользователь для роли {role} не создан")
            flags = _session(runner, "проверка", user, role, index)
            if len(flags) != len(group) or set(flags) - set("YNM"):
                raise RuntimeError(f"некорректный отчёт сеанса для роли {role}")
            for (position, _), flag in zip(group, flags, strict=True):
                verdicts[position] = flag
    return _report(checks, verdicts)


def _report(checks: list[RoleRight], verdicts: list[str]) -> OneCRunResult:
    passed = 0
    messages = []
    for index, (check, actual) in enumerate(zip(checks, verdicts, strict=True), 1):
        label = f"тест{index} {check.role} {check.object} {check.right}"
        expected = "Y" if check.granted else "N"
        if actual == expected:
            passed += 1
            messages.append(f"{label} OK")
        else:
            reason = {
                "MISSING_ROLE": "роль отсутствует в расширении",
                "M": "объект отсутствует в сеансе",
                "Y": "право фактически разрешено",
                "N": "право фактически запрещено",
            }[actual]
            messages.append(f"{label} FAIL ({reason})")
    return parse_result(f"PASSED={passed};TOTAL={len(checks)};" + "; ".join(messages))


def run_effective_rights(
    exe: Path,
    template: rl.BaseTemplate,
    work: Path,
    candidate: Path,
    checks: list[RoleRight],
    ibcmd: Path,
) -> OneCRunResult:
    if not checks or any(
        not _INPUT_NAME.fullmatch(check.object) or not re.fullmatch(r"\w+", check.right)
        for check in checks
    ):
        return OneCRunResult(
            status="no_result", infra_detail="некорректные критерии фактических прав"
        )
    if not (candidate / "Configuration.xml").is_file():
        return OneCRunResult(
            status="candidate_error", infra_detail="нет Configuration.xml расширения"
        )
    work.mkdir(parents=True, exist_ok=True)
    try:
        with TemporaryDirectory(prefix="access-", dir=work.parent) as directory:
            root = Path(directory)
            # 1Cv8.1CD содержит базу и пользователей. Служебные файлы и журнал создаст платформа.
            ib = root / "ib"
            ib.mkdir()
            shutil.copyfile(template.ib / "1Cv8.1CD", ib / "1Cv8.1CD")
            base = rl.BaseTemplate(ib, template.dt_sha256, template.platform)
            runner = rl.RealRunner(exe, base, work)
            (work / "effective-rights.log").unlink(missing_ok=True)
            ok, detail = runner._designer(
                ["/DumpDBCfgList", "-AllExtensions"], "effective-list.log"
            )
            if not ok:
                raise RuntimeError(f"не удалось проверить состав расширений: {detail}")
            if lr._decode((work / "effective-list.log").read_bytes()).strip():
                raise RuntimeError("исходная DT уже содержит расширения")
            return _run_checks(runner, root, candidate, checks, ibcmd.resolve())
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        return OneCRunResult(status="no_result", infra_detail=str(error)[:500])
