"""Оценка постановки по утверждённому списку объектов и доверенному индексу."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .spec_inventory import SpecInventory, known_type_aliases, object_key

_NAME = re.compile(r"\w+(?:\.\w+)+")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*(.*?)\s*$")
_REFERENCE_IN_PROSE = re.compile(
    r"(?<![\w.])(?:" + "|".join(map(re.escape, known_type_aliases())) + r")(?:\.\w+)+",
    re.IGNORECASE,
)


class ObjectClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    action: Literal["читать", "изменить", "создать"]

    @field_validator("name")
    @classmethod
    def _full_name(cls, name: str) -> str:
        name = name.strip()
        if not _NAME.fullmatch(name):
            raise ValueError("нужно полное имя метаданных, например Catalog.Валюты")
        return name


class SpecObjects(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objects: list[ObjectClaim]


class SpecReference(SpecObjects):
    index_sha256: str | None = Field(default=None, pattern=r"^[A-Fa-f0-9]{64}$")


def parse_answer(text: str) -> tuple[SpecObjects, str]:
    prose = []
    blocks = []
    marker = ""
    language = ""
    body: list[str] = []
    for line in text.splitlines():
        fence = _FENCE.fullmatch(line)
        if not marker:
            if fence:
                marker, language = fence.groups()
                language = language.casefold()
                body = []
            else:
                prose.append(line)
        elif fence and fence[1][0] == marker[0] and len(fence[1]) >= len(marker) and not fence[2]:
            if language == "json":
                blocks.append("\n".join(body))
            marker = ""
        elif language == "json":
            body.append(line)
    if marker and language == "json":
        raise ValueError("JSON-блок постановки не закрыт")
    if len(blocks) != 1:
        raise ValueError("постановка должна содержать ровно один блок ```json")
    description = "\n".join(prose).strip()
    if not description:
        raise ValueError("в постановке отсутствует текст")
    return SpecObjects.model_validate_json(blocks[0]), description


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _changes(objects: SpecObjects) -> dict[tuple[str, str], ObjectClaim]:
    return {
        (object_key(claim.name), claim.action): claim
        for claim in objects.objects
        if claim.action != "читать"
    }


def score_spec(
    answer: SpecObjects, prose: str, etalon: SpecObjects, inventory: SpecInventory
) -> dict:
    if (
        isinstance(etalon, SpecReference)
        and etalon.index_sha256 is not None
        and etalon.index_sha256.casefold() != inventory.sha256
    ):
        raise ValueError("утверждённый список привязан к другому набору метаданных")
    predictions = _changes(answer)
    expected = _changes(etalon)
    for (key, action), claim in expected.items():
        status = inventory.status(key)
        if (action == "создать" and status == "found") or (
            action == "изменить" and status == "missing"
        ):
            raise ValueError(f"эталон расходится с индексом: {claim.action} {claim.name}")

    existing = {object_key(c.name): c.name for c in answer.objects if c.action != "создать"}
    proposed = {object_key(c.name): c.name for c in answer.objects if c.action == "создать"}
    found = sorted(value for key, value in existing.items() if inventory.status(key) == "found")
    missing = sorted(value for key, value in existing.items() if inventory.status(key) == "missing")
    unverified = sorted(
        value for key, value in existing.items() if inventory.status(key) == "unverified"
    )
    collisions = sorted(
        value for key, value in proposed.items() if inventory.status(key) == "found"
    )
    prose_names = {object_key(match[0]): match[0] for match in _REFERENCE_IN_PROSE.finditer(prose)}
    unlisted = sorted(
        prose_names[key] for key in prose_names.keys() - existing.keys() - proposed.keys()
    )

    shared = predictions.keys() & expected.keys()
    omitted = expected.keys() - predictions.keys()
    extra = predictions.keys() - expected.keys()
    return {
        "status": "ok",
        "index_sha256": inventory.sha256,
        "name_accuracy": {
            "claimed_existing": len(existing),
            "found": found,
            "missing": missing,
            "unverified": unverified,
            "new_name_collisions": collisions,
            "qualified_mentions_outside_list": unlisted,
            "accuracy": _ratio(len(found), len(found) + len(missing)),
            "missing_share": _ratio(len(missing), len(found) + len(missing)),
        },
        "coverage": {
            "matched": [expected[key].model_dump() for key in sorted(shared)],
            "omitted": [expected[key].model_dump() for key in sorted(omitted)],
            "extra": [predictions[key].model_dump() for key in sorted(extra)],
            "precision": _ratio(len(shared), len(predictions)),
            "recall": _ratio(len(shared), len(expected)),
        },
    }
