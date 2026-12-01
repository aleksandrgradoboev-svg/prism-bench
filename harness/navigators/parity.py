"""Критерий этапа 3: навигатор отдаёт ровно ту конфигурацию, что в спеке задачи (prism nav-parity).

По каждой задаче B/T (минус и плюс отдельно) и каждому объекту спека — вызов «структуры объекта»
навигатора; в ответе обязаны найтись все поля спека: реквизиты, измерения, ресурсы, табличные части
и их реквизиты, значения перечислений. Для минусов T дополнительно — ОТСУТСТВИЕ того, что задача
объявила отсутствующим (task.yaml, absent): иначе модель, честно спросившая навигатор, получила бы
неверный ответ, и задача мерила бы навигатор, а не модель.

Какой инструмент спрашивать и как навигатор говорит «не найдено» — данные реестра
(navigators/<имя>.yaml, раздел parity), не код: в харнессе имён инструментов навигатора нет.
Совпадение поля — по имени в кавычках ("Имя"), чтобы «Количество» не находилось внутри
«КоличествоУпаковок».
"""

from __future__ import annotations

from dataclasses import dataclass, field

import yaml

from harness.loaders import load_tasks

from .registry import make_provider

# секции спека → какие вложенные поля у объектов этой секции
_SECTIONS = (
    "catalogs",
    "documents",
    "accumulation_registers",
    "information_registers",
    "accounting_registers",
    "charts_of_accounts",
    "chart_of_characteristic_types",
    "constants",
    "enums",
)
_FIELD_KEYS = ("attributes", "dimensions", "resources")
# виды отсутствия (task.yaml absent.kind), проверяемые по ответу о владельце
_FIELD_KINDS = {"реквизит", "ресурс", "измерение", "табличная часть"}


@dataclass
class Finding:
    task: str
    problem: str


@dataclass
class ParityReport:
    tasks: int = 0
    objects: int = 0
    fields: int = 0
    absent_checked: int = 0
    findings: list[Finding] = field(default_factory=list)
    skipped: list[str] = field(
        default_factory=list
    )  # что навигатор сказать не может — не проверено

    @property
    def ok(self) -> bool:
        return not self.findings


def expected_fields(obj: dict | list | None) -> list[str]:
    """Имена полей объекта спека, которые навигатор обязан показать."""
    if isinstance(obj, list):  # перечисление: список значений
        return [str(v) for v in obj]
    obj = obj or {}
    names: list[str] = []
    for key in _FIELD_KEYS:
        names += list((obj.get(key) or {}).keys())
    for ts_name, ts in (obj.get("tabular_sections") or {}).items():
        names.append(ts_name)
        names += list(((ts or {}).get("attributes") or {}).keys())
    return names


def _quoted(name: str, text: str) -> bool:
    # Вложенный JSON (у gyrfalcon значения перечислений — строка values_json) приходит с экранированными
    # кавычками: \"Новый\". Модель видит их так же, это то же поле — оба написания засчитываются.
    return f'"{name}"' in text or f'\\"{name}\\"' in text


def check(nav: dict, only: set[str] | None = None) -> ParityReport:
    p = nav.get("parity") or {}
    tool, arg = p.get("object_tool"), p.get("object_arg", "name")
    not_found = p.get("not_found")
    if not tool:
        raise ValueError(
            f"navigators/{nav['name']}.yaml: нет parity.object_tool — паритет не проверить"
        )
    rep = ParityReport()
    for t in load_tasks():
        if t.category not in ("B", "T") or (only and t.id not in only):
            continue
        rep.tasks += 1
        spec = yaml.safe_load((t.dir / "config_spec.yaml").read_text(encoding="utf-8")) or {}
        prov = make_provider(nav, t.id, spec)
        answers: dict[str, str] = {}
        try:
            for section in _SECTIONS:
                for name, obj in (spec.get(section) or {}).items():
                    rep.objects += 1
                    text = prov.call(tool, {arg: name})
                    answers[name] = text
                    if (not_found and not_found in text) or text.startswith("ошибка"):
                        rep.findings.append(
                            Finding(t.id, f"{section}.{name}: навигатор не нашёл объект")
                        )
                        continue
                    for f in expected_fields(obj):
                        rep.fields += 1
                        if not _quoted(f, text):
                            rep.findings.append(
                                Finding(t.id, f"{name}.{f}: поля нет в ответе навигатора")
                            )
                    if section == "accumulation_registers":
                        _check_register_type(t.id, name, obj, text, p, rep)
            if t.id.endswith(".minus"):
                _check_absent(t, prov, tool, arg, not_found, answers, rep)
        finally:
            prov.close()
    return rep


def _check_register_type(task_id: str, name: str, obj: dict, text: str, p: dict, rep) -> None:
    """Вид регистра накопления (остатков / оборотный) — часть условия: у оборотного нет .Остатки.

    Спек-провайдер вендора его сообщает. Навигатор — если в реестре задано, по какому признаку
    ответа вид узнаётся (parity.register_type: {Balance: …, Turnovers: …}). Не задано — значит,
    навигатор вид не отдаёт; для ОБОРОТНОГО регистра это расхождение (модель не узнает, что
    остатков нет), для регистра остатков — умолчание платформы, не расхождение.
    """
    kind = (obj or {}).get("register_type", "Balance")
    markers = p.get("register_type") or {}
    rep.fields += 1
    if markers:
        if markers.get(kind, "\0") not in text:
            rep.findings.append(Finding(task_id, f"{name}: вид регистра {kind} не виден в ответе"))
    elif kind == "Turnovers":
        rep.findings.append(
            Finding(task_id, f"{name}: регистр оборотный, а навигатор вид регистра не сообщает")
        )


def _check_absent(t, prov, tool, arg, not_found, answers, rep) -> None:
    absent = _absent_from_task_yaml(t)
    if not absent:
        return
    kind, name = absent.get("kind", ""), absent.get("name", "")
    owner = absent.get("owner", "").split(".")[-1]
    rep.absent_checked += 1
    if kind == "объект":
        text = prov.call(tool, {arg: name})
        if not (not_found and not_found in text):
            rep.findings.append(Finding(t.id, f"отсутствующий объект {name} навигатор нашёл"))
    elif kind in _FIELD_KINDS:
        text = answers.get(owner) or prov.call(tool, {arg: owner})
        if _quoted(name, text):
            rep.findings.append(
                Finding(t.id, f"отсутствующее {kind} {owner}.{name} навигатор показал")
            )
    else:  # напр. «виртуальная таблица» — свойство типа регистра, не поле: сверяется отдельно
        rep.absent_checked -= 1
        rep.skipped.append(
            f"{t.id}: отсутствие вида «{kind}» ({owner}.{name}) по ответу не проверяется"
        )


def _absent_from_task_yaml(t) -> dict | None:
    path = t.dir.parent / "task.yaml"
    if not path.exists():
        path = t.dir / "task.yaml"
    if not path.exists():
        return None
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("absent")
