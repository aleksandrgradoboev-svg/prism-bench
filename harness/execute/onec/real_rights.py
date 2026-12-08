"""Проверка объявленных прав роли по выгрузке расширения из конфигуратора."""

from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET

from pydantic import BaseModel, ConfigDict, Field, StrictBool, TypeAdapter

NAMESPACE = {"r": "http://v8.1c.ru/8.2/roles"}


class RoleRight(BaseModel):
    """Одна проверка права в роли расширения."""

    model_config = ConfigDict(extra="forbid")

    role: str = Field(pattern=r"^[\w]+$")
    object: str = Field(min_length=1)
    right: str = Field(min_length=1)
    granted: StrictBool


def load_checks(path: Path) -> list[RoleRight]:
    return parse_checks(path.read_text(encoding="utf-8-sig"))


def parse_checks(text: str) -> list[RoleRight]:
    checks = TypeAdapter(list[RoleRight]).validate_json(text)
    if not checks:
        raise ValueError("список проверок прав пуст")
    return checks


def _role_grants(dump: Path, role: str) -> set[tuple[str, str]] | None:
    directory = dump / "Roles"
    if not (directory / f"{role}.xml").is_file():
        return None
    path = directory / role / "Ext" / "Rights.xml"
    if not path.is_file():
        return set()
    try:
        # Читаем только XML, который заново сериализовал конфигуратор в пустой каталог.
        root = ET.parse(path).getroot()  # noqa: S314
    except ET.ParseError as error:
        raise ValueError(f"некорректный {path.name} роли {role}: {error}") from error
    if root.tag != f"{{{NAMESPACE['r']}}}Rights":
        raise ValueError(f"неожиданный формат {path.name} роли {role}")
    return {
        (
            obj.findtext("r:name", default="", namespaces=NAMESPACE),
            right.findtext("r:name", default="", namespaces=NAMESPACE),
        )
        for obj in root.findall("r:object", NAMESPACE)
        for right in obj.findall("r:right", NAMESPACE)
        if right.findtext("r:value", namespaces=NAMESPACE) in ("true", "1")
    }


def check_dump(dump: Path, checks: list[RoleRight]) -> str:
    if not (dump / "Configuration.xml").is_file():
        raise ValueError("выгрузка расширения не содержит Configuration.xml")
    grants = {role: _role_grants(dump, role) for role in {item.role for item in checks}}
    passed = 0
    log = []
    for number, item in enumerate(checks, 1):
        label = f"тест{number} {item.role} {item.object} {item.right}"
        role_grants = grants[item.role]
        if role_grants is None:
            log.append(f"{label} FAIL (роль отсутствует)")
            continue
        granted = (item.object, item.right) in role_grants
        if granted == item.granted:
            passed += 1
            log.append(f"{label} OK")
        else:
            expected = "разрешено" if item.granted else "запрещено"
            log.append(f"{label} FAIL (ожидалось {expected})")
    return f"PASSED={passed};TOTAL={len(checks)};" + "; ".join(log)
