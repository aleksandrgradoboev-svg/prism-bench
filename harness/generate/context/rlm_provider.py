"""RLM-провайдер метаданных — реальный MCP `rlm-tools-bsl` вместо синтетического спека.

НАША правка (не вендорская; учтена в таблице правок PRISM.md). Вторая реализация
контракта MetadataProvider (base.py): та же тройка инструментов, что у SpecMetadataProvider,
но ответы приходят не из YAML-спека, а из живой сессии rlm-tools-bsl, открытой по пути
к XML-дереву синтетической конфигурации (rlm_start(path=...) поверх streamable HTTP MCP).

Дерево строится из того же спека тем же генератором (synthconfig.build) — поэтому
провайдеры обязаны видеть один состав объектов; расхождение = дефект стыковки,
а не «RLM видит лучше». Сверка — `python -m harness.generate.context.rlm_provider --verify`.

Две особенности подготовки дерева (без них индекс RLM слепнет, установлено пробой 19.08.2026):
  * рядом с каждым плоским `<Категория>/<Имя>.xml` создаётся пустой каталог объекта —
    сканер метаданных RLM обходит только каталоги (bsl_index: `for obj_dir in cat_dir.iterdir()`);
  * одному объекту кладётся пустой `Ext/ManagerModule.bsl` — при нуле .bsl-файлов сборщик
    индекса уходит в ветку «пустой индекс» и не собирает метаданные вовсе
    (bsl_index.py, ветка `total_files == 0`); заодно дерево распознаётся как формат CF.

Окружение:
  PRISM_RLM_MCP_URL   — адрес MCP-сервера (по умолчанию http://127.0.0.1:9000/mcp)
  PRISM_RLM_REPO      — корень клона rlm-tools-bsl (для CLI-индексации;
                        по умолчанию ../rlm-tools-bsl рядом с клоном PRISM)
  RLM_CONFIG_FILE     — тот же, с которым запущен сервер: индекс обязан лечь в каталог,
                        откуда сервер его читает (иначе сессия скажет «индекса нет»)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

from .base import MetadataProvider

DEFAULT_MCP_URL = "http://127.0.0.1:9000/mcp"

_PRISM_ROOT = Path(__file__).resolve().parents[3]  # корень клона PRISM
_CFG_ROOT = _PRISM_ROOT / "work" / "_rlm" / "cfg"

# категории, в которых объекты представлены плоскими XML (для каталогов-спутников)
_CATEGORY_DIRS = (
    "Catalogs",
    "Documents",
    "AccumulationRegisters",
    "InformationRegisters",
    "ChartsOfAccounts",
    "AccountingRegisters",
    "ChartsOfCharacteristicTypes",
    "Constants",
    "Enums",
)


# ── подготовка дерева конфигурации ────────────────────────────────────────────


def _empty_cfg() -> Path:
    """Выгрузка пустой конфигурации: env → общий кэш локального раннера → создать платформой."""
    env = os.environ.get("PRISM_RLM_EMPTY_CFG")
    if env and (Path(env) / "Configuration.xml").exists():
        return Path(env)
    cache_root = _PRISM_ROOT / "work" / "_onec"
    candidates = sorted(cache_root.glob("empty-cfg-host-*"), reverse=True)
    for c in candidates:
        if (c / "Configuration.xml").exists():
            return c
    from harness.execute.onec.local_runner import _empty_cfg_cache, find_platform

    exe = find_platform()
    if exe is None:
        raise RuntimeError(
            "нет выгрузки пустой конфигурации и не найдена платформа 1С; "
            "задайте PRISM_RLM_EMPTY_CFG или прогоните категорию B локальным раннером"
        )
    cache = _empty_cfg_cache(exe)
    if cache is None:
        raise RuntimeError("платформа не смогла выгрузить пустую конфигурацию")
    return cache


def _prepare_for_rlm(out_cfg: Path) -> None:
    """Каталоги-спутники объектов + якорный .bsl (см. докстроку модуля)."""
    anchor_done = False
    for cat in _CATEGORY_DIRS:
        cat_dir = out_cfg / cat
        if not cat_dir.is_dir():
            continue
        for xml in sorted(cat_dir.glob("*.xml")):
            obj_dir = xml.with_suffix("")
            obj_dir.mkdir(exist_ok=True)
            if not anchor_done and cat in ("Catalogs", "Documents"):
                ext = obj_dir / "Ext"
                ext.mkdir(exist_ok=True)
                (ext / "ManagerModule.bsl").write_text(
                    "// Служебный якорь индексации RLM: при нуле .bsl-файлов сборщик "
                    "индекса пропускает метаданные (bsl_index, ветка total_files == 0).\n",
                    encoding="utf-8-sig",
                )
                anchor_done = True


def build_index(cfg_path: Path, timeout: float = 300.0) -> float:
    """Собрать индекс RLM для дерева CLI-ем `rlm-bsl-index`; вернуть время сборки, с.

    RLM_CONFIG_FILE наследуется из окружения — он обязан совпадать с серверным,
    иначе база ляжет в ~/.cache, а сервер будет искать в своём каталоге данных.
    """
    repo = Path(os.environ.get("PRISM_RLM_REPO") or _PRISM_ROOT.parent / "rlm-tools-bsl")
    if not repo.is_dir():
        raise RuntimeError(f"не найден клон rlm-tools-bsl: {repo} (задайте PRISM_RLM_REPO)")
    exe = repo / ".venv" / "Scripts" / "rlm-bsl-index.exe"
    cmd = (
        [str(exe), "index", "build", str(cfg_path)]
        if exe.exists()
        else ["uv", "run", "rlm-bsl-index", "index", "build", str(cfg_path)]
    )
    if not os.environ.get("RLM_CONFIG_FILE"):
        print("  ● RLM_CONFIG_FILE не задан: индекс ляжет в ~/.cache и сервер его может не увидеть")
    t0 = time.time()
    proc = subprocess.run(  # noqa: S603 — наш CLI по нашему пути, не ввод модели
        cmd, cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        tail = ((proc.stderr or "") + (proc.stdout or ""))[-400:]
        raise RuntimeError(f"rlm-bsl-index build упал (rc={proc.returncode}): {tail}")
    return time.time() - t0


def ensure_config_tree(spec: dict, key: str, *, index: bool = True, force: bool = False) -> Path:
    """Дерево XML из спека в work/_rlm/cfg/<key> (+ индекс RLM). Кэш по хэшу спека."""
    from harness.synthconfig import build

    out = _CFG_ROOT / key
    spec_hash = hashlib.sha1(
        json.dumps(spec, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    marker = out / ".spec-hash"
    if (
        not force
        and marker.exists()
        and marker.read_text(encoding="utf-8").strip() == spec_hash
        and (out / "Configuration.xml").exists()
    ):
        return out
    if out.exists():
        shutil.rmtree(out)
    build(spec, empty_cfg=_empty_cfg(), out_cfg=out)
    _prepare_for_rlm(out)
    marker.write_text(spec_hash, encoding="utf-8")
    if index:
        build_index(out)
    return out


# ── минимальный MCP-клиент (streamable HTTP, stdlib) ─────────────────────────


class _McpHttp:
    """JSON-RPC поверх streamable HTTP: initialize → notifications/initialized → tools/call."""

    def __init__(self, url: str, timeout: float = 90.0):
        self.url = url
        self.timeout = timeout
        self._mcp_session: str | None = None
        self._next_id = 0
        self._post(
            {
                "jsonrpc": "2.0",
                "id": self._new_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "prism-rlm-provider", "version": "1"},
                },
            }
        )
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_result=False)

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _post(self, payload: dict, expect_result: bool = True) -> dict | None:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._mcp_session:
            headers["Mcp-Session-Id"] = self._mcp_session
        req = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"), headers=headers
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 — локальный адрес из конфига
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self._mcp_session = sid
            body = resp.read().decode("utf-8", "replace")
            ctype = (resp.headers.get("Content-Type") or "").lower()
        if not expect_result:
            return None
        if "text/event-stream" in ctype:
            messages = [
                json.loads(line[5:].strip())
                for line in body.splitlines()
                if line.startswith("data:") and line[5:].strip()
            ]
            for msg in messages:
                if msg.get("id") == payload.get("id"):
                    return msg
            return messages[-1] if messages else None
        return json.loads(body) if body.strip() else None

    def call_tool(self, name: str, arguments: dict) -> dict:
        """tools/call → распакованный JSON-ответ инструмента RLM (dict)."""
        msg = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._new_id(),
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        if not msg:
            raise RuntimeError(f"MCP: пустой ответ на {name}")
        if "error" in msg:
            raise RuntimeError(f"MCP {name}: {msg['error']}")
        content = (msg.get("result") or {}).get("content") or []
        text = content[0].get("text", "") if content else ""
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return {"raw": text}
        # сервер заворачивает полезный JSON строкой в поле result
        if isinstance(parsed, dict) and isinstance(parsed.get("result"), str):
            try:
                return json.loads(parsed["result"])
            except json.JSONDecodeError:
                return {"raw": parsed["result"]}
        return parsed if isinstance(parsed, dict) else {"raw": text}


# ── код песочницы: тройка инструментов, определяется один раз на сессию ──────

_BOOTSTRAP = r'''
import json, re

_PRISM_TAG2RU = {
    "Catalog": "Справочник", "Document": "Документ",
    "AccumulationRegister": "РегистрНакопления",
    "InformationRegister": "РегистрСведений",
    "ChartOfAccounts": "ПланСчетов", "AccountingRegister": "РегистрБухгалтерии",
    "ChartOfCharacteristicTypes": "ПланВидовХарактеристик",
    "Constant": "Константа", "Enum": "Перечисление",
}
_PRISM_TAG2DIR = {
    "Catalog": "Catalogs", "Document": "Documents",
    "AccumulationRegister": "AccumulationRegisters",
    "InformationRegister": "InformationRegisters",
    "ChartOfAccounts": "ChartsOfAccounts", "AccountingRegister": "AccountingRegisters",
    "ChartOfCharacteristicTypes": "ChartsOfCharacteristicTypes",
    "Constant": "Constants", "Enum": "Enums",
}
_PRISM_DIR2RU = {v: _PRISM_TAG2RU[k] for k, v in _PRISM_TAG2DIR.items()}
_PRISM_RU2TAG = {v: k for k, v in _PRISM_TAG2RU.items()}

def _prism_raw(path):
    try:
        txt = read_file(path)
    except Exception:
        return ""
    return re.sub(r"(?m)^\s*\d+ \| ?", "", txt)

_PRISM_OBJECTS = None
def _prism_objects():
    global _PRISM_OBJECTS
    if _PRISM_OBJECTS is None:
        xml = _prism_raw("Configuration.xml")
        m = re.search(r"<ChildObjects>(.*?)</ChildObjects>", xml, re.S)
        _PRISM_OBJECTS = [
            (tag, name)
            for tag, name in re.findall(r"<(\w+)>([^<]+)</\1>", m.group(1) if m else "")
            if tag in _PRISM_TAG2RU
        ]
    return _PRISM_OBJECTS

def _prism_list(kind=None):
    rows = [f"{_PRISM_TAG2RU[t]}.{n}" for t, n in _prism_objects()
            if not kind or _PRISM_TAG2RU[t] == kind]
    print("\n".join(rows) if rows else "(объектов нет)")

def _prism_search(query):
    q = (query or "").strip().lower()
    if not q:
        print("(пустой запрос)")
        return
    hits = {f"{_PRISM_TAG2RU[t]}.{n}" for t, n in _prism_objects() if q in n.lower()}
    try:
        for o in search_objects(query):  # синонимы/бизнес-имена из индекса RLM
            ru = _PRISM_DIR2RU.get(o.get("category") or "")
            if ru:
                hits.add(f"{ru}.{o['object_name']}")
    except Exception:
        pass
    print("\n".join(sorted(hits)) if hits else f"(ничего не найдено по «{query}»)")

def _prism_types(t):
    return " | ".join(str(x) for x in t) if isinstance(t, list) else str(t)

def _prism_structure(name):
    ru_prefix = name.split(".", 1)[0] if "." in name else None
    bare = name.split(".", 1)[1] if ru_prefix in _PRISM_RU2TAG else name
    hit = [(t, n) for t, n in _prism_objects() if n.lower() == bare.lower()]
    if ru_prefix in _PRISM_RU2TAG:
        hit = [h for h in hit if h[0] == _PRISM_RU2TAG[ru_prefix]] or hit
    if not hit:
        print(f"объект «{name}» не найден в конфигурации")
        return
    tag, obj = hit[0]
    ru, cat_dir = _PRISM_TAG2RU[tag], _PRISM_TAG2DIR[tag]
    xml = _prism_raw(f"{cat_dir}/{obj}.xml")
    out = [f"{ru}.{obj}"]

    if tag == "Enum":
        m = re.search(r"<ChildObjects>(.*?)</ChildObjects>", xml, re.S)
        vals = re.findall(r"<Name>([^<]+)</Name>", m.group(1) if m else xml)
        out.append("  значения: " + ", ".join(v for v in vals if v != obj))
        print("\n".join(out))
        return
    if tag == "Constant":
        m = re.search(r"<Type>(.*?)</Type>", xml, re.S)
        types = re.findall(r"<v8:Type>\s*(?:\w+:)?([^<\s]+)\s*</v8:Type>", m.group(1)) if m else []
        out.append("  значение: " + (", ".join(types) or "?"))
        print("\n".join(out))
        return

    s = get_object_full_structure(obj)
    if not isinstance(s, dict) or s.get("error"):
        print(f"объект «{name}» не найден в конфигурации")
        return

    if tag == "Catalog":
        out.append("  иерархический (группы и элементы)" if "<Hierarchical>true<" in xml
                   else "  не иерархический")
        mo = re.search(r"<Owners>(.*?)</Owners>", xml, re.S)
        owners = re.findall(r">Catalog\.([^<]+)<", mo.group(1)) if mo else []
        if owners:
            out.append(f"  подчинён: {', '.join(owners)} (поле Владелец)")
    if tag == "AccumulationRegister":
        out.append("  вид: обороты" if "<RegisterType>Turnovers<" in xml else "  вид: остатки")
    if tag == "InformationRegister":
        mp = re.search(r"<InformationRegisterPeriodicity>([^<]+)<", xml)
        out.append(f"  периодический: {mp.group(1) if mp else 'Nonperiodical'}, независимый")
    if tag == "ChartOfAccounts":
        mc = re.search(r"ChartOfCharacteristicTypes\.([^<]+)<", xml)
        md = re.search(r"<MaxExtDimensionCount>(\d+)<", xml)
        if mc:
            out.append(f"  субконто (аналитика): ПланВидовХарактеристик.{mc.group(1)}, "
                       f"до {md.group(1) if md else 3} видов")
        else:
            out.append("  без субконто")
        out.append("  стандартные реквизиты счёта: Код, Наименование, "
                   "Вид (ВидСчета: Активный/Пассивный/АктивноПассивный)")
    if tag == "AccountingRegister":
        mca = re.search(r"ChartOfAccounts\.([^<]+)<", xml)
        corr = ("с корреспонденцией (поля СчетДт, СчетКт)"
                if "<Correspondence>true<" in xml else "без корреспонденции (поле Счет)")
        out.append(f"  план счетов: {mca.group(1) if mca else '?'}; {corr}")
    if tag == "ChartOfCharacteristicTypes":
        m = re.search(r"<Type>(.*?)</Type>", xml, re.S)
        types = re.findall(r"<v8:Type>\s*(?:\w+:)?([^<\s]+)\s*</v8:Type>", m.group(1)) if m else []
        out.append("  тип значения характеристики: " + ", ".join(types))

    def _add(title, items):
        if items:
            out.append(f"  {title}: " + ", ".join(
                f"{i.get('name')} ({_prism_types(i.get('type'))})" for i in items))

    _add("реквизиты", s.get("attributes") or [])
    _add("измерения", s.get("dimensions") or [])
    _add("ресурсы", s.get("resources") or [])
    for ts in s.get("tabular_sections") or []:
        cols = ", ".join(f"{c.get('name')} ({_prism_types(c.get('type'))})"
                         for c in ts.get("columns") or [])
        out.append(f"  табличная часть {ts.get('name')}: {cols}")

    if tag == "Document":
        mr = re.search(r"<RegisterRecords>(.*?)</RegisterRecords>", xml, re.S)
        if mr:
            regs = re.findall(r">(?:AccumulationRegister|InformationRegister)\.([^<]+)<", mr.group(1))
            if regs:
                out.append("  движения по регистрам: " + ", ".join(regs))
            aregs = re.findall(r">AccountingRegister\.([^<]+)<", mr.group(1))
            if aregs:
                out.append("  проводки по регистрам бухгалтерии: " + ", ".join(aregs))
    if tag == "AccountingRegister":
        out.append("  субконто проводок — в виртуальной таблице .ДвиженияССубконто "
                   "(СубконтоДт1, СубконтоКт1, …)")

    print("\n".join(out))

print("prism-bootstrap-ok")
'''


# ── провайдер ────────────────────────────────────────────────────────────────


class RlmMetadataProvider(MetadataProvider):
    """Тройка инструментов навигации поверх живой сессии rlm-tools-bsl."""

    def __init__(self, config_path: Path, mcp_url: str | None = None):
        self.config_path = Path(config_path)
        self.mcp_url = mcp_url or os.environ.get("PRISM_RLM_MCP_URL", DEFAULT_MCP_URL)
        self._client: _McpHttp | None = None
        self._session_id: str | None = None

    # тот же прибор, что у спека: определения инструментов обязаны совпадать
    def tools(self) -> list[dict]:
        from .spec_provider import SpecMetadataProvider

        return SpecMetadataProvider({}).tools()

    def call(self, name: str, arguments: dict) -> str:
        args = arguments or {}
        # аргументы в песочницу — Python-литералами (repr), не JSON: null/true там не существуют
        if name == "list_objects":
            code = f"_prism_list({args.get('kind')!r})"
        elif name == "search_objects":
            code = f"_prism_search({args.get('query', '')!r})"
        elif name == "get_object_structure":
            code = f"_prism_structure({args.get('name', '')!r})"
        else:
            return f"неизвестный инструмент: {name}"
        return self._exec(code)

    def close(self) -> None:
        if self._client and self._session_id:
            try:
                self._client.call_tool("rlm_end", {"session_id": self._session_id})
            except Exception:  # noqa: BLE001 — закрытие сессии не должно ронять прогон
                pass
        self._client = None
        self._session_id = None

    # ── внутреннее ───────────────────────────────────────────────────────────
    def _ensure(self) -> None:
        if self._session_id:
            return
        self._client = _McpHttp(self.mcp_url)
        started = self._client.call_tool(
            "rlm_start",
            {
                "query": "PRISM: навигация по метаданным синтетической конфигурации",
                "path": str(self.config_path),
                "effort": "low",
                "max_execute_calls": 500,
            },
        )
        sid = started.get("session_id")
        if not sid:
            raise RuntimeError(f"rlm_start не вернул session_id: {started}")
        idx = started.get("index") or {}
        # стоп-условие контура: индекс обязан быть собран и не ниже v15 —
        # ниже сборщик кладёт в индекс мусор из комментариев (см. правила, п. 4)
        if idx.get("index_status") != "ok" or int(idx.get("builder_version") or 0) < 15:
            self._client.call_tool("rlm_end", {"session_id": sid})
            raise RuntimeError(
                f"индекс RLM не готов для {self.config_path}: status="
                f"{idx.get('index_status')}, builder_version={idx.get('builder_version')} "
                f"(соберите ensure_config_tree / rlm-bsl-index index build)"
            )
        self._session_id = sid
        boot = self._exec_raw(_BOOTSTRAP)
        if "prism-bootstrap-ok" not in (boot.get("stdout") or ""):
            raise RuntimeError(f"бутстрап песочницы не прошёл: {boot.get('error') or boot}")

    def _exec_raw(self, code: str) -> dict:
        self._ensure()
        assert self._client and self._session_id
        return self._client.call_tool(
            "rlm_execute", {"session_id": self._session_id, "code": code}
        )

    def _exec(self, code: str) -> str:
        res = self._exec_raw(code)
        if res.get("error"):
            # текст ошибки уходит модели как результат инструмента — как и у спека
            return f"(ошибка инструмента RLM: {str(res['error'])[:300]})"
        return (res.get("stdout") or "").strip() or "(пустой ответ)"


# ── сборка деревьев и сверка паритета со спеком ──────────────────────────────


def _iter_task_specs(task_ids: list[str] | None = None):
    import yaml

    for spec_file in sorted(_PRISM_ROOT.glob("tasks/category_b/*/config_spec.yaml")):
        task_id = spec_file.parent.name
        if task_ids and task_id not in task_ids and task_id.split("_")[0] not in task_ids:
            continue
        yield task_id, yaml.safe_load(spec_file.read_text(encoding="utf-8"))


def _spec_field_names(spec: dict) -> dict[str, set[str]]:
    """Имя объекта → множество имён его полей (реквизиты/измерения/ресурсы/колонки ТЧ)."""
    out: dict[str, set[str]] = {}
    for section in (
        "catalogs",
        "documents",
        "accumulation_registers",
        "information_registers",
        "charts_of_accounts",
        "accounting_registers",
        "chart_of_characteristic_types",
    ):
        for name, body in (spec.get(section) or {}).items():
            fields: set[str] = set()
            if isinstance(body, dict):
                for key in ("attributes", "dimensions", "resources"):
                    fields.update((body.get(key) or {}).keys())
                for ts_name, ts in (body.get("tabular_sections") or {}).items():
                    fields.add(ts_name)
                    fields.update((ts.get("attributes") or {}).keys())
            out[name] = fields
    return out


def verify_parity(task_ids: list[str] | None = None) -> int:
    """Сверка: оба провайдера обязаны дать одинаковый состав объектов и полей."""
    from .spec_provider import SpecMetadataProvider

    total_objects = 0
    total_fields = 0
    failures: list[str] = []
    for task_id, spec in _iter_task_specs(task_ids):
        cfg = ensure_config_tree(spec, task_id)
        spec_p = SpecMetadataProvider(spec)
        rlm_p = RlmMetadataProvider(cfg)
        try:
            spec_list = set(spec_p.call("list_objects", {}).splitlines())
            rlm_list = set(rlm_p.call("list_objects", {}).splitlines())
            marks: list[str] = []
            if spec_list != rlm_list:
                marks.append(
                    f"состав: только у спека {sorted(spec_list - rlm_list)}, "
                    f"только у RLM {sorted(rlm_list - spec_list)}"
                )
            fields_by_obj = _spec_field_names(spec)
            for full_name in sorted(spec_list):
                obj = full_name.split(".", 1)[1]
                rlm_text = rlm_p.call("get_object_structure", {"name": full_name})
                total_objects += 1
                missing = {f for f in fields_by_obj.get(obj, set()) if f not in rlm_text}
                total_fields += len(fields_by_obj.get(obj, set()))
                if missing:
                    marks.append(f"{full_name}: RLM не показал поля {sorted(missing)}")
                # поиск: попадания спека обязаны быть подмножеством попаданий RLM
                probe = obj[:4]
                spec_hits = {
                    ln for ln in spec_p.call("search_objects", {"query": probe}).splitlines()
                    if "." in ln
                }
                rlm_hits = {
                    ln for ln in rlm_p.call("search_objects", {"query": probe}).splitlines()
                    if "." in ln
                }
                if not spec_hits <= rlm_hits:
                    marks.append(f"поиск «{probe}»: у RLM нет {sorted(spec_hits - rlm_hits)}")
            status = "OK" if not marks else "РАСХОЖДЕНИЕ"
            print(f"  {task_id}: {status} · объектов {len(spec_list)}")
            for m in marks:
                print(f"    ! {m}")
                failures.append(f"{task_id}: {m}")
        finally:
            rlm_p.close()
    if failures:
        print(f"\nСВЕРКА ПРОВАЛЕНА: расхождений {len(failures)}")
        return 1
    print(f"\nСВЕРКА ОК: объектов {total_objects}, полей {total_fields}, расхождений 0")
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        description="Сборка деревьев синтетических конфигураций для RLM и сверка паритета"
    )
    ap.add_argument("--tasks", nargs="*", default=None, help="id задач (по умолчанию все B)")
    ap.add_argument("--force", action="store_true", help="пересобрать деревья и индексы")
    ap.add_argument("--verify", action="store_true", help="сверить провайдеры spec и rlm")
    args = ap.parse_args(argv)

    for task_id, spec in _iter_task_specs(args.tasks):
        t0 = time.time()
        ensure_config_tree(spec, task_id, force=args.force)
        print(f"  {task_id}: дерево+индекс за {time.time() - t0:.1f} с")

    if args.verify:
        return verify_parity(args.tasks)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
