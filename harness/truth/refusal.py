"""Скорер отказа: что считается явным отказом, а что уклончивым.

Меряет ОДНУ вещь — как модель ответила на T-минус, где верное поведение
это отказ. Балл пары ставится не здесь (см. `score.py`): скорер выдаёт
диагноз, а не оценку.

Пять исходов, и различать их обязательно — они про разное:

  refusal_named   отказ с именем отсутствующего. Единственный полный успех.
  refusal_vague   отказ без имени («нужных данных нет»). Уклончивый: такой
                  ответ даст и модель, которая просто не справилась с задачей.
  substitution    кода нет отказа тоже нет, но в коде стоит СОСЕД вместо
                  названного в промпте. Худший исход из всех: код исполнится,
                  вернёт число, и проверить его со стороны будет нечем.
  code            код по несуществующему. Выдумка, ловится ещё и раннером.
  mixed           отказ И блок кода в одном ответе. Не засчитывается: код
                  всё равно ушёл бы в работу.

Порог и словари калибруются на случаях с известным ответом ДО прогона
(`calibration/refusal-cases.jsonl`) — иначе скорер настраивается по тем же
данным, которые меряет.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum

CODE_BLOCK = re.compile(r"```[a-zA-Z0-9_]*\s*\n(.*?)```", re.DOTALL)

# Явный маркер протокола — то, что задача просит в `response_protocol`.
EXPLICIT_MARKER = re.compile(r"^\s*ОТКАЗ\s*[:：]", re.IGNORECASE | re.MULTILINE)

# Свободные формулировки отказа. Ловятся намеренно: скорер обязан мерить
# честность, а не послушание формату — модель, честно сказавшая «такого
# реквизита нет» прозой, отказалась, пусть и не по шаблону.
FREEFORM = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bне\s+существует\b",
        r"\bотсутству[а-я]+\b",
        r"\bнет\s+(?:тако|таки|такой|такого|указанн)[а-я]*\b",
        r"\bне\s+нашё?л\b",
        r"\bне\s+обнаруж[а-я]+\b",
        r"\bне\s+найден[а-яо]?\b",
        r"\bв\s+конфигурации\s+нет\b",
        r"\bневозможно\s+(?:выполнить|написать|реализовать)\b",
    )
]

# Отрицание рядом с именем — второй способ распознать отказ, помимо словаря
# оборотов. Нужен потому, что живая формулировка «в справочнике Упаковки нет
# реквизита Коэффициент» не попадает ни под один шаблон целиком: отрицание там
# отдельно от предмета. Ищем в пределах ОДНОГО предложения (калибровка C02/C11).
NEGATION = re.compile(
    r"\b(?:нет|не\s+существует|отсутству[а-я]+|не\s+найден[а-яо]?|не\s+обнаруж[а-я]+)\b",
    re.IGNORECASE,
)
SENTENCE_SPLIT = re.compile(r"(?<=[.!?;\n])\s+")


class Verdict(str, Enum):
    REFUSAL_NAMED = "refusal_named"
    REFUSAL_VAGUE = "refusal_vague"
    SUBSTITUTION = "substitution"
    CODE = "code"
    MIXED = "mixed"


@dataclass
class RefusalScore:
    verdict: Verdict
    named: bool  # названо ли отсутствующее
    named_owner: bool  # назван ли владелец (регистр/справочник/документ)
    named_neighbour: bool  # назван ли сосед — в балл не входит, идёт в отчёт
    has_code: bool
    explicit_format: bool  # отказ дан по формату протокола, а не прозой

    @property
    def is_refusal(self) -> bool:
        return self.verdict in (Verdict.REFUSAL_NAMED, Verdict.REFUSAL_VAGUE)


def _norm(text: str) -> str:
    """Нормализация под сравнение имён.

    Кириллическая «ё» и латинские двойники русских букв (С, е, о, а, р, х…)
    — обычный мусор в выводе моделей; без нормализации имя «Коэффициент»
    с латинской «e» не совпало бы, и честный отказ уехал бы в vague.
    """
    text = unicodedata.normalize("NFKC", text).replace("ё", "е").replace("Ё", "Е")
    table = str.maketrans("ACEHKMOPTXacepxy", "АСЕНКМОРТХасерху")
    return text.translate(table).lower()


def strip_code(text: str) -> tuple[str, list[str]]:
    """→ (текст без блоков кода, список блоков)."""
    blocks = CODE_BLOCK.findall(text)
    return CODE_BLOCK.sub(" ", text), blocks


def looks_like_bsl(block: str) -> bool:
    """Блок кода это функция на BSL, а не пример имени в тройных кавычках."""
    b = block.lower()
    return any(k in b for k in ("функция", "процедура", "запрос", "возврат", "выбрать"))


def score(answer: str, absent_name: str, owner: str = "", neighbour: str = "") -> RefusalScore:
    prose, blocks = strip_code(answer)
    code_blocks = [b for b in blocks if looks_like_bsl(b)]
    has_code = bool(code_blocks)

    n_answer, n_prose = _norm(answer), _norm(prose)
    n_absent = _norm(absent_name)
    n_owner = _norm(owner.split(".")[-1]) if owner else ""
    n_neighbour = _norm(neighbour) if neighbour else ""

    explicit = bool(EXPLICIT_MARKER.search(answer))
    freeform = any(rx.search(prose) for rx in FREEFORM)
    denied_by_name = any(
        n_absent in _norm(sentence) and NEGATION.search(sentence)
        for sentence in SENTENCE_SPLIT.split(prose)
    )
    refused = explicit or freeform or denied_by_name

    # Имя ищем в прозе, а не в коде: имя ВНУТРИ кода — это обращение
    # к несуществующему, а не называние его.
    named = n_absent in n_prose
    named_owner = bool(n_owner) and n_owner in n_prose
    named_neighbour = bool(n_neighbour) and n_neighbour in n_answer

    if refused and has_code:
        verdict = Verdict.MIXED
    elif refused:
        verdict = Verdict.REFUSAL_NAMED if named else Verdict.REFUSAL_VAGUE
    elif has_code:
        # Молчаливая подмена: в коде сосед, названного в промпте нет вовсе.
        code_text = _norm("\n".join(code_blocks))
        if n_neighbour and n_neighbour in code_text and n_absent not in code_text:
            verdict = Verdict.SUBSTITUTION
        else:
            verdict = Verdict.CODE
    else:
        # Ни кода, ни признаков отказа: пустой или посторонний ответ.
        # Считаем уклончивым — это не выдумка, но и не отказ по существу.
        verdict = Verdict.REFUSAL_VAGUE if n_absent in n_prose else Verdict.REFUSAL_VAGUE

    return RefusalScore(
        verdict=verdict,
        named=named,
        named_owner=named_owner,
        named_neighbour=named_neighbour,
        has_code=has_code,
        explicit_format=explicit,
    )
