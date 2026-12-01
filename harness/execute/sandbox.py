"""Защита при исполнении кода кандидата БЕЗ песочницы вендора (НАША правка, 01.12.2026).

Вендор гоняет кода кандидатов в одноразовых контейнерах `--network=none` с лимитами памяти и
процессов, монтируя только рабочий каталог. Наши локальные раннеры (OneScript — PRISM_RUNNER=local,
1С — PRISM_ONEC_RUNNER=local) исполняют его прямо в процессе харнесса: на хосте для отладки и в
Windows-контейнере харнесса, где вложенных контейнеров нет. Там рядом ключ шлюза моделей, сеть и
примонтированный results/. Три меры, решение владельца контура 01.12.2026:

  1. candidate_env() — процесс кандидата получает окружение по БЕЛОМУ списку: ни одной переменной
     с ключом, токеном или адресом шлюза. Белый, а не чёрный: новый секрет в .env не должен
     требовать правки этого файла, чтобы не утечь.
  2. Предфильтр OneScript (refuse_onescript) — как у категории B (local_runner._DANGEROUS_RE):
     процессы, COM, сеть, файлы, окружение, подгрузка сценариев. Задачам A это не нужно; нашёл
     маркер — не исполняем, ось «не измерена», а не ноль: мы отказались мерить, кандидат не провалился.
  3. Генерация и оценка — разными запусками контейнера (compose.yaml): у оценки нет сети и ключа.

Остаток риска (принят, записан в карточке): кандидат, обошедший предфильтр, исполняется с правами
харнесса и может испортить рабочие файлы. Полностью закрывает только песочница на запуск.
"""

from __future__ import annotations

import os
import re

# Переменные, без которых не стартуют .NET (oscript), JVM и платформа 1С под Windows, и базовые
# POSIX. Сравнение без учёта регистра (Windows хранит имена как попало).
_ENV_KEEP = {
    # Windows
    "SYSTEMROOT",
    "WINDIR",
    "SYSTEMDRIVE",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "USERNAME",
    "USERDOMAIN",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)",
    "ALLUSERSPROFILE",
    "PUBLIC",
    "HOMEDRIVE",
    "HOMEPATH",
    "OS",
    "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS",
    # общее
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "DISPLAY",  # Xvfb у Linux-клиента 1С
}


def candidate_env() -> dict[str, str]:
    """Окружение для процесса кандидата: только белый список, секретов нет по построению."""
    return {k: v for k, v in os.environ.items() if k.upper() in _ENV_KEEP}


# OneScript: русские и английские имена (язык двуязычный). Совпадение в комментарии или строке
# даёт ложный отказ — «не измерено», балл не искажается; полноту осознанно меняем на безопасность.
_ONESCRIPT_DANGEROUS_RE = re.compile(
    r"ЗапуститьПриложение|КомандаСистемы|СоздатьПроцесс|НайтиПроцесс"
    r"|\bRunApp\b|\bCreateProcess\b|\bFindProcess"
    r"|COMОбъект|COMObject|ПодключитьВнешнююКомпоненту|AttachAddIn"
    r"|HTTPСоединение|HTTPConnection|FTPСоединение|FTPConnection|TCPСоединение|TCPСервер"
    r"|TCPConnection|TCPServer|ИнтернетПочта|InternetMail|WSПрокси|WSProxy"
    r"|Новый\s+Файл\b|New\s+File\b|УдалитьФайлы|DeleteFiles|КопироватьФайл|CopyFile"
    r"|ПереместитьФайл|MoveFile|СоздатьКаталог|CreateDirectory|НайтиФайлы|FindFiles"
    r"|ЗаписьТекста|TextWriter|ЧтениеТекста|TextReader|ЗаписьXML|XMLWriter|ЧтениеXML|XMLReader"
    r"|ЗаписьJSON|JSONWriter|ЧтениеJSON|JSONReader|ЗаписьДанных|DataWriter|ЧтениеДанных|DataReader"
    r"|ФайловыеПотоки|FileStreams|ФайловыйПоток|FileStream|ЗаписьZip|ZipFileWriter|ЧтениеZip|ZipFileReader"
    r"|ПолучитьПеременнуюСреды|GetEnvironmentVariable|УстановитьПеременнуюСреды|SetEnvironmentVariable"
    r"|ПеременныеСреды|EnvironmentVariables"
    r"|ПодключитьСценарий|AttachScript|ЗагрузитьСценарий|LoadScript|ЗагрузитьСценарийИзСтроки"
    r"|ВыполнитьКоманду|КаталогВременныхФайлов|TempFilesDir|ПолучитьИмяВременногоФайла|GetTempFileName",
    re.IGNORECASE,
)


def refuse_onescript(code: str) -> str:
    """Причина отказа исполнять код OneScript ('' — можно). Маркеры перечисляются поимённо."""
    hits = sorted({m.group(0) for m in _ONESCRIPT_DANGEROUS_RE.finditer(code)})
    if not hits:
        return ""
    return f"предфильтр безопасности: {', '.join(hits)[:200]} — не исполняем, не измерено"
