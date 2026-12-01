"""run_code: исполнить функцию кандидата на пустой базе задачи (НАША доработка, этап 6б).

Инструмент агента, а не оценка: модель пишет модуль, вызывает свою функцию с аргументами и видит
значение или текст ошибки платформы — как разработчик, запустивший код в пустой базе. Скрытые тесты
и фикстуры задачи здесь НЕ участвуют: база пустая (метаданные задачи + модуль кандидата), иначе
инструмент подсказывал бы ответ проверки.

Путь тот же, что у оценки на локальной платформе (execute/onec/local_runner): синтетическая
конфигурация задачи → CREATEINFOBASE → /LoadConfigFromFiles → /UpdateDBCfg → /CheckModules →
ENTERPRISE /C ПрогонТеста. Вместо модуля «Тесты» оценки — модуль прогона из одной функции: вызвать
КодКандидата.<функция>(<аргументы>) и вернуть значение строкой. Ошибки компиляции возвращаются со
строками модуля кандидата (модуль не сдвигается: к нему ничего не дописывается сверху).

Безопасность — две меры (решение владельца 01.12.2026): (1) предфильтр оценки (_DANGEROUS_RE: процессы,
COM, сеть, файлы) по модулю И аргументам — найден маркер, не исполняем и говорим причину; (2) сервис
run_code живёт в internal-сети compose: выхода наружу у контейнера нет (проверено пробой 01.12.2026).
"""

from __future__ import annotations

import re
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path

import yaml

from harness.execute.onec import local_runner as lr
from harness.execute.onec.assemble import BOM, _add_common_module, strip_form_directives
from harness.execute.onec.runner import _parse_compile_log, _read
from harness.synthconfig import build as build_base_config

ENTERPRISE_TIMEOUT_S = 60
RESULT_LIMIT = 4000
_HEADER_RE = re.compile(
    r"(?im)^([ \t]*(Функция|Процедура|Function|Procedure)[ \t]+([\wа-яё]+)[ \t]*\([^)]*\))"
    r"([ \t]*)(Экспорт\b|Export\b)?"
)

_HANDLER = """Процедура ПриНачалеРаботыСистемы()
\tЕсли СтрНайти(ПараметрЗапуска, "ПрогонТеста") > 0 Тогда
\t\tПодключитьОбработчикОжидания("ПрогонТестаОбработчик", 1, Истина);
\tКонецЕсли;
КонецПроцедуры

Процедура ПрогонТестаОбработчик() Экспорт
\tПопытка
\t\tРезультат = Прогон.ВызватьКандидата();
\tИсключение
\t\tРезультат = "ОШИБКА: " + ОписаниеОшибки();
\tКонецПопытки;
\tТекст = Новый ТекстовыйДокумент;
\tТекст.УстановитьТекст(Результат);
\tТекст.Записать("{result_path}");
\tЗавершитьРаботуСистемы(Ложь);
КонецПроцедуры
"""

# Значение → текст: коллекции раскрываются (таблица — до 20 строк), иначе модель увидела бы
# «ТаблицаЗначений» вместо данных. Глубина ограничена — рекурсивная структура не повесит прогон.
# «Выполнить» — зарезервированное слово встроенного языка (оператор Выполнить), функцией так не назвать:
# модуль не компилировался, а клиент молча ждал до таймаута (живая проба 01.12.2026).
_RUNNER = """Функция ВызватьКандидата() Экспорт
\tПопытка
{call}
\tИсключение
\t\tВозврат "ОШИБКА: " + ОписаниеОшибки();
\tКонецПопытки;
КонецФункции

Функция Представить(З, Глубина)
\tЕсли Глубина > 3 Тогда
\t\tВозврат "…";
\tКонецЕсли;
\tТ = ТипЗнч(З);
\tЕсли З = Неопределено Тогда
\t\tВозврат "Неопределено";
\tИначеЕсли Т = Тип("Строка") Тогда
\t\tВозврат "\""" + З + "\""";
\tИначеЕсли Т = Тип("Число") Тогда
\t\tВозврат Формат(З, "ЧРД=.; ЧГ=0; ЧН=0");
\tИначеЕсли Т = Тип("Дата") Тогда
\t\tВозврат Формат(З, "ДФ='yyyy-MM-dd HH:mm:ss'");
\tИначеЕсли Т = Тип("Массив") Тогда
\t\tЧасти = Новый Массив;
\t\tДля Каждого Э Из З Цикл
\t\t\tЧасти.Добавить(Представить(Э, Глубина + 1));
\t\tКонецЦикла;
\t\tВозврат "[" + СтрСоединить(Части, ", ") + "]";
\tИначеЕсли Т = Тип("Структура") Или Т = Тип("Соответствие") Тогда
\t\tЧасти = Новый Массив;
\t\tДля Каждого КЗ Из З Цикл
\t\t\tЧасти.Добавить(Представить(КЗ.Ключ, Глубина + 1) + ": " + Представить(КЗ.Значение, Глубина + 1));
\t\tКонецЦикла;
\t\tВозврат "{" + СтрСоединить(Части, ", ") + "}";
\tИначеЕсли Т = Тип("ТаблицаЗначений") Тогда
\t\tКолонки = Новый Массив;
\t\tДля Каждого К Из З.Колонки Цикл
\t\t\tКолонки.Добавить(К.Имя);
\t\tКонецЦикла;
\t\tСтроки = Новый Массив;
\t\tДля Каждого С Из З Цикл
\t\t\tЕсли Строки.Количество() >= 20 Тогда
\t\t\t\tСтроки.Добавить("… всего строк " + Формат(З.Количество(), "ЧГ=0; ЧН=0"));
\t\t\t\tПрервать;
\t\t\tКонецЕсли;
\t\t\tПоля = Новый Массив;
\t\t\tДля Каждого К Из З.Колонки Цикл
\t\t\t\tПоля.Добавить(Представить(С[К.Имя], Глубина + 1));
\t\t\tКонецЦикла;
\t\t\tСтроки.Добавить("(" + СтрСоединить(Поля, "; ") + ")");
\t\tКонецЦикла;
\t\tВозврат "Таблица(" + СтрСоединить(Колонки, ", ") + ") строк " + Формат(З.Количество(), "ЧГ=0; ЧН=0") + ": " + СтрСоединить(Строки, " ");
\tКонецЕсли;
\tВозврат Строка(З);
КонецФункции
"""

# ошибки компиляции модулей СТЕНДА (Прогон, модуль приложения) — в логе /CheckModules
_OWN_MODULE_ERR_RE = re.compile(
    r"\{(?:ОбщийМодуль\.Прогон|МодульУправляемогоПриложения)[^}]*\}\s*:?\s*([^\r\n]*)"
)

_lock = threading.Lock()  # учебная платформа: один сеанс на базу, вызовы идут по одному


@dataclass
class RunCodeResult:
    status: str  # ok | compile_error | refused | bad_call | infra_error | timeout
    text: str

    def as_tool_text(self) -> str:
        return self.text if self.status == "ok" else f"{self.status}: {self.text}"


def export_all(code: str) -> str:
    """Каждой функции и процедуре модуля — «Экспорт»: модуль прогона зовёт их снаружи.

    Правится только строка заголовка, строк в модуле не прибавляется — номера строк в ошибках
    компиляции остаются номерами модуля, который прислала модель.
    """
    return _HEADER_RE.sub(lambda m: m.group(0) if m.group(5) else m.group(1) + " Экспорт", code)


def build_call(code: str, function: str, args: list[str]) -> tuple[str | None, str]:
    """Тело Попытки модуля прогона. (текст | None, причина отказа)."""
    kinds = {m.group(3).lower(): m.group(2).lower() for m in _HEADER_RE.finditer(code)}
    kind = kinds.get(function.lower())
    if kind is None:
        names = ", ".join(m.group(3) for m in _HEADER_RE.finditer(code)) or "нет ни одной"
        return None, f"в модуле нет функции или процедуры {function} (есть: {names})"
    call = f"КодКандидата.{function}({', '.join(args)})"
    if kind in ("процедура", "procedure"):
        return f'\t\t{call};\n\t\tВозврат "выполнено (процедура, значения не возвращает)";', ""
    return (
        f"\t\tЗначение = {call};\n"
        f'\t\tВозврат "[" + Строка(ТипЗнч(Значение)) + "] " + Представить(Значение, 0);'
    ), ""


def refuse(code: str, args: list[str]) -> str:
    """Причина отказа исполнять ('' — можно): тот же предфильтр, что у оценки B."""
    hits = sorted({m.group(0) for m in lr._DANGEROUS_RE.finditer(code + "\n" + "\n".join(args))})
    if not hits:
        return ""
    return f"предфильтр безопасности: {', '.join(hits)[:200]} — не исполняется на стенде"


def runner_module(call_body: str) -> str:
    """Текст модуля прогона. Подстановка replace, а не format: в BSL-шаблоне есть «{» и «}»
    (представление Структуры), str.format принял их за поля и падал KeyError (живая проба 01.12)."""
    return _RUNNER.replace("{call}", call_body)


def assemble(
    task_dir: Path, code: str, call_body: str, empty_cfg: Path, out_cfg: Path, result: Path
):
    spec = yaml.safe_load((task_dir / "config_spec.yaml").read_text(encoding="utf-8"))
    build_base_config(spec, empty_cfg, out_cfg)
    _add_common_module(out_cfg, "КодКандидата", export_all(strip_form_directives(code)), False)
    _add_common_module(out_cfg, "Прогон", runner_module(call_body), True)
    ext = out_cfg / "Ext"
    ext.mkdir(exist_ok=True)
    (ext / "ManagedApplicationModule.bsl").write_text(
        BOM + _HANDLER.format(result_path=str(result)), encoding="utf-8"
    )
    conf = out_cfg / "Configuration.xml"
    s = conf.read_text(encoding="utf-8-sig")
    anchor = "\t\t\t<Language>Русский</Language>\n"
    if anchor not in s:
        raise RuntimeError("Configuration.xml: не найден якорь <Language>Русский</Language>")
    decl = (
        anchor
        + "\t\t\t<CommonModule>КодКандидата</CommonModule>\n\t\t\t<CommonModule>Прогон</CommonModule>\n"
    )
    conf.write_text(BOM + s.replace(anchor, decl, 1), encoding="utf-8")


def run_code(
    task_dir: Path, code: str, function: str, args: list[str], work_dir: Path
) -> RunCodeResult:
    """Исполнить function(args) из модуля code на пустой базе задачи task_dir."""
    reason = refuse(code, args)
    if reason:
        return RunCodeResult("refused", reason)
    body, why = build_call(code, function, args)
    if body is None:
        return RunCodeResult("bad_call", why)
    exe = lr.find_platform()
    if exe is None:
        return RunCodeResult("infra_error", lr.unavailable_reason())
    with _lock:
        try:
            return _execute(task_dir, code, body, exe, work_dir)
        finally:  # база и выгрузка на вызов — одноразовые: сервис живёт весь прогон, место не копим
            shutil.rmtree(work_dir, ignore_errors=True)


def _execute(task_dir: Path, code: str, body: str, exe: Path, work_dir: Path) -> RunCodeResult:
    """Шаги платформы одного вызова; каталог создаёт и потом удаляет run_code()."""
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True)
    cache = lr._empty_cfg_cache(exe)
    if cache is None:
        return RunCodeResult("infra_error", "не удалось выгрузить пустую конфигурацию")
    result = work_dir / "result.txt"
    assemble(task_dir, code, body, cache, work_dir / "run-cfg", result)
    ib = work_dir / "ib"
    ib.mkdir()
    conn = f"File={ib};"
    ok, detail = lr._step(exe, ["CREATEINFOBASE", f"{conn}Locale=ru_RU;"], work_dir / "create.log")
    if not ok:
        return RunCodeResult("infra_error", f"CREATEINFOBASE: {detail[:300]}")
    ok, detail = lr._step(
        exe,
        [
            "DESIGNER",
            "/IBConnectionString",
            conn,
            "/LoadConfigFromFiles",
            str(work_dir / "run-cfg"),
        ],
        work_dir / "load.log",
    )
    if not ok:  # модуль с грубой ошибкой разбора не грузится — это ответ модели, не сбой
        return RunCodeResult("compile_error", f"конфигурация не загрузилась: {detail[:600]}")
    lr._step(exe, ["DESIGNER", "/IBConnectionString", conn, "/UpdateDBCfg"], work_dir / "upd.log")
    lr._step(
        exe,
        ["DESIGNER", "/IBConnectionString", conn, "/CheckModules", "-Server"],
        work_dir / "check.log",
    )
    check_log = _read(work_dir / "check.log")
    ours = _OWN_MODULE_ERR_RE.findall(check_log)
    if ours:  # не компилируется модуль стенда — дефект призмы, а не ответ модели: сбой стенда
        return RunCodeResult(
            "infra_error", f"модуль прогона не компилируется: {'; '.join(ours)[:400]}"
        )
    lines, errors = _parse_compile_log(check_log)
    if lines:
        listing = "; ".join(f"строка {n}: {e}" for n, e in zip(lines, errors, strict=False))
        return RunCodeResult("compile_error", listing[:RESULT_LIMIT])
    rc, windows = lr._run(
        [
            str(exe),
            "ENTERPRISE",
            "/IBConnectionString",
            conn,
            "/C",
            "ПрогонТеста",
            "/DisableStartupDialogs",
            "/DisableStartupMessages",
        ],
        ENTERPRISE_TIMEOUT_S,
    )
    if result.exists():
        text = result.read_text(encoding="utf-8-sig", errors="replace").strip()
        if text.startswith("ОШИБКА: "):
            return RunCodeResult("runtime_error", text[len("ОШИБКА: ") :][:RESULT_LIMIT])
        return RunCodeResult("ok", text[:RESULT_LIMIT])
    if rc is None:
        return RunCodeResult(
            "timeout",
            f"исполнение дольше {ENTERPRISE_TIMEOUT_S} с"
            + (f"; окна: {windows[:300]}" if windows else ""),
        )
    return RunCodeResult("infra_error", "результат не записан (сеанс 1С завершился без ответа)")
