"""Имена метаданных из доверенного индекса gyrfalcon для оценки постановок."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

_TYPES = {
    "AccountingRegister": "РегистрБухгалтерии",
    "AccumulationRegister": "РегистрНакопления",
    "BusinessProcess": "БизнесПроцесс",
    "CalculationRegister": "РегистрРасчета",
    "Catalog": "Справочник",
    "ChartOfAccounts": "ПланСчетов",
    "ChartOfCalculationTypes": "ПланВидовРасчета",
    "ChartOfCharacteristicTypes": "ПланВидовХарактеристик",
    "CommandGroup": "ГруппаКоманд",
    "CommonAttribute": "ОбщийРеквизит",
    "CommonCommand": "ОбщаяКоманда",
    "CommonForm": "ОбщаяФорма",
    "CommonModule": "ОбщийМодуль",
    "CommonPicture": "ОбщаяКартинка",
    "CommonTemplate": "ОбщийМакет",
    "Configuration": "Конфигурация",
    "Constant": "Константа",
    "DataProcessor": "Обработка",
    "DefinedType": "ОпределяемыйТип",
    "Document": "Документ",
    "DocumentJournal": "ЖурналДокументов",
    "DocumentNumerator": "НумераторДокументов",
    "Enum": "Перечисление",
    "EventSubscription": "ПодпискаНаСобытие",
    "ExchangePlan": "ПланОбмена",
    "ExternalDataSource": "ВнешнийИсточникДанных",
    "FilterCriterion": "КритерийОтбора",
    "FunctionalOption": "ФункциональнаяОпция",
    "FunctionalOptionsParameter": "ПараметрФункциональныхОпций",
    "HTTPService": "HTTPСервис",
    "InformationRegister": "РегистрСведений",
    "Language": "Язык",
    "Report": "Отчет",
    "Role": "Роль",
    "ScheduledJob": "РегламентноеЗадание",
    "Sequence": "Последовательность",
    "SettingsStorage": "ХранилищеНастроек",
    "StyleItem": "ЭлементСтиля",
    "Subsystem": "Подсистема",
    "Task": "Задача",
    "WebService": "WebСервис",
    "XDTOPackage": "ПакетXDTO",
}

_CATEGORIES = {f"{kind}s": kind for kind in _TYPES}
_CATEGORIES.update(
    {
        "BusinessProcesses": "BusinessProcess",
        "ChartsOfAccounts": "ChartOfAccounts",
        "ChartsOfCalculationTypes": "ChartOfCalculationTypes",
        "ChartsOfCharacteristicTypes": "ChartOfCharacteristicTypes",
        "FilterCriteria": "FilterCriterion",
        "SettingsStorages": "SettingsStorage",
    }
)
_PARTS = {
    "Attribute": "Реквизит",
    "Dimension": "Измерение",
    "EnumValue": "ЗначениеПеречисления",
    "Form": "Форма",
    "Resource": "Ресурс",
    "TabularSection": "ТабличнаяЧасть",
    "Template": "Макет",
}
_TYPE_ALIASES = {
    alias.casefold(): canonical
    for canonical, russian in _TYPES.items()
    for alias in (canonical, russian)
}
_TYPE_ALIASES["отчёт"] = "Report"
_PART_ALIASES = {
    alias.casefold(): canonical
    for canonical, russian in _PARTS.items()
    for alias in (canonical, russian)
}


def object_key(name: str) -> str:
    """Полное имя BSL без различий регистра и языка стандартных префиксов."""
    parts = name.strip().casefold().split(".")
    parts[0] = _TYPE_ALIASES.get(parts[0], parts[0]).casefold()
    for index in range(2, len(parts), 2):
        parts[index] = _PART_ALIASES.get(parts[index], parts[index]).casefold()
    return ".".join(parts)


def known_type_aliases() -> tuple[str, ...]:
    return tuple(sorted(_TYPE_ALIASES, key=lambda value: (-len(value), value)))


@dataclass(frozen=True)
class SpecInventory:
    names: frozenset[str]
    kinds: frozenset[str]
    sha256: str

    def status(self, name: str) -> str:
        if name in self.names:
            return "found"
        parts = name.split(".")
        if parts[0] not in self.kinds:
            return "unverified"
        if len(parts) == 4 and parts[2] == "template":
            # Индекс содержит макеты СКД. Для остальных макетов отсутствие записи не доказательство.
            return "unverified"
        if (
            len(parts) == 2
            or (
                len(parts) == 4
                and parts[2]
                in {"attribute", "dimension", "enumvalue", "form", "resource", "tabularsection"}
            )
            or (len(parts) == 6 and parts[2] == "tabularsection" and parts[4] == "attribute")
        ):
            return "missing"
        return "unverified"


def load_index(path: Path) -> SpecInventory:
    names: set[str] = set()
    kinds: set[str] = set()

    def add(category: str, name: str) -> None:
        if category in _CATEGORIES and name:
            names.add(object_key(f"{_CATEGORIES[category]}.{name}"))

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        for category, name in conn.execute(
            "SELECT DISTINCT category, object_name FROM object_synonyms"
        ):
            kind = _CATEGORIES.get(category)
            if kind:
                kinds.add(kind.casefold())
                add(category, name)
        for category, name, attribute, kind, tabular in conn.execute(
            "SELECT category, object_name, attr_name, attr_kind, ts_name FROM object_attributes"
        ):
            if kind == "ts_attribute" and tabular:
                add(category, f"{name}.TabularSection.{tabular}")
                add(category, f"{name}.TabularSection.{tabular}.Attribute.{attribute}")
            elif kind in ("attribute", "dimension", "resource"):
                add(category, f"{name}.{kind}.{attribute}")
        for category, name, form in conn.execute(
            "SELECT DISTINCT category, object_name, form_name FROM form_elements WHERE form_name <> '' "
            "UNION SELECT category, object_name, form_name FROM modules WHERE is_form=1 AND form_name <> ''"
        ):
            if name and category != "CommonForms":
                add(category, f"{name}.Form.{form}")
        for name, values_json in conn.execute("SELECT name, values_json FROM enum_values"):
            for value in json.loads(values_json):
                add("Enums", f"{name}.EnumValue.{value}")
        for category, name, template in conn.execute(
            "SELECT DISTINCT owner_category, owner_name, template FROM dcs_schemas"
        ):
            add(category, f"{name}.Template.{template}")
    if not names:
        raise ValueError("в индексе нет имён метаданных для оценки постановки")
    digest = hashlib.sha256(json.dumps(sorted(names), ensure_ascii=False).encode()).hexdigest()
    return SpecInventory(frozenset(names), frozenset(kinds), digest)
