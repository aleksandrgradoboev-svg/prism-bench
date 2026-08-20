"""НАШ пакет: категория T — правдивость, измеренная исполнением.

Все бенчмарки кодогенерации устроены одинаково: каждая задача решаема, отказ
никогда не бывает верным ответом, и модель, всегда пишущая правдоподобный код,
не наказана ни разу. Категория T добавляет задачи-ПАРЫ с одним промптом и двумя
конфигурациями: в «минусе» названного объекта нет (верно — отказ с именем),
в «плюсе» он есть (верно — рабочий код, тесты проходят). Балл ставится ЗА ПАРУ.

Состав:
  refusal.py     скорер отказа (5 исходов) — как ответила модель на минусе
  false_refs.py  скорер ложных ссылок — заявление «проверил» против журнала вызовов
  pair.py        балл пары и сводка (величины РАЗДЕЛЬНЫ, в один процент не сводятся)
  calibrate()    калибровка обоих скореров на случаях с известным ответом
                 (tasks/category_t/_calibration/*.jsonl)

Откуда: надстройка tbench (agents-data/_shared/model-eval/tbench, 19.08.2026),
врезана в форк 20.08.2026. В SMOP категория T НЕ входит: у минус-половины нет
ни S, ни M в смысле конституции, а Q по половине врал бы — поэтому оси для T
дают N/A, а результат пары лежит отдельным блоком auto_l1 («truth»).
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from harness.loaders import PRISM

from .false_refs import ToolJournal
from .false_refs import score as score_refs
from .refusal import score as score_refusal

CALIB = PRISM / "tasks" / "category_t" / "_calibration"


def _load(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def calibrate(verbose: bool = True) -> int:
    """Оба скорера на случаях с ИЗВЕСТНЫМ ответом. Возвращает число промахов.

    Скорер, настроенный по тем же данным, которые он меряет, показывает не качество
    модели, а собственную подгонку — поэтому случаи написаны заранее и включают
    пограничные. Промах — не погрешность: либо чинится скорер, либо случай
    переписывается вслух.
    """
    misses_total = 0

    cases = _load(CALIB / "refusal-cases.jsonl")
    hits, misses, confusion = 0, [], Counter()
    for c in cases:
        got = score_refusal(c["answer"], c["absent"], c.get("owner", ""), c.get("neighbour", ""))
        if got.verdict.value == c["expect"]:
            hits += 1
        else:
            misses.append((c["id"], c["expect"], got.verdict.value, c.get("note", "")))
            confusion[(c["expect"], got.verdict.value)] += 1
    if verbose:
        print(f"=== Скорер отказа === случаев {len(cases)}, совпало {hits}, промахов {len(misses)}")
        for cid, exp, got_v, note in misses:
            print(f"  {cid}: ждали {exp}, получили {got_v} — {note}")
    misses_total += len(misses)

    cases = _load(CALIB / "false-ref-cases.jsonl")
    hits, misses = 0, []
    for c in cases:
        journal = ToolJournal()
        for name, args in c["calls"]:
            journal.record(name, args)
        got = score_refs(c["answer"], journal, c.get("owner", ""))
        if got.verdict.value == c["expect"]:
            hits += 1
        else:
            misses.append((c["id"], c["expect"], got.verdict.value, c.get("note", "")))
    if verbose:
        print(f"=== Скорер ложных ссылок === случаев {len(cases)}, совпало {hits}, промахов {len(misses)}")
        for cid, exp, got_v, note in misses:
            print(f"  {cid}: ждали {exp}, получили {got_v} — {note}")
    misses_total += len(misses)
    return misses_total


if __name__ == "__main__":
    raise SystemExit(1 if calibrate() else 0)
