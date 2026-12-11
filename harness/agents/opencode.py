"""Адаптер агента на сервере opencode по HTTP (НАША доработка, этап 6д) — DoC&coD и любой opencode.

Сервер — сервис compose (DoC&coD: `agent-docicod`, docker/docicod/): конфиг, плагины и агенты продукта
собраны в нём при старте, харнесс их не трогает. Чистоту прогона даёт СВОЙ КАТАЛОГ на каждый ход:
opencode держит экземпляр на каталог (параметр directory запроса), сессия и файлы хода живут в нём.

Шаги контракта (harness/agents/base.py):
  start     здоровье сервера (GET /global/health)
  submit    каталог хода (создаётся командой оболочки сервера из служебной сессии в корне — opencode сам
            каталог экземпляра не создаёт), сессия в нём (POST /session), вопрос в рамке промпта категории асинхронно
            (POST /session/{id}/prompt_async) агенту-режиму реестра (у DoC&coD — `code`, режим по умолчанию)
            с моделью манифеста; навигатор продукт берёт из своего конфига, ПРОЕКТ задачи называется в тексте
            (project_hint) — так пользователь и называет DoC&coD проект в работе; слой скиллов манифеста
            (этап 7б) копируется в `<ход>/.docicod/skills` той же командой оболочки, и до вопроса GET /skill
            каталога хода подтверждает, что модель видит каждый скилл слоя; в задачах с навигатором (B/T)
            GET /mcp каталога хода обязан показать навигатор продукта подключённым — упавший
            переподключается (POST /mcp/{имя}/connect), не поднялся за mcp_wait_s — сбой стенда
  interact  запросы разрешений — «once» (агент работает в своём контейнере); вопросы агента — ответ политики
            реестра текстом, не отказом (отказ останавливает ход)
  wait      опрос состояния до простоя; вышло время — abort, ход оценивается как есть (budget:wall)
  collect   последняя реплика ассистента (текст без служебных частей); токены и шаги — по step-finish;
            вызовы инструментов с аргументами — в журнал; ошибка провайдера в ответе — сбой стенда (invalid);
            навигатор продукта к концу хода отключён — тоже invalid (модель доделывала без него)
  teardown  удалить сессию, погасить экземпляр каталога и удалить каталог (сбой здесь итог не меняет)

Бюджет со стороны призмы — только время: вызовы инструментов и шаги ограничивает сам продукт (у DoC&coD —
плагин анти-лупа), иначе мерился бы предел призмы, а не поведение продукта.
"""

from __future__ import annotations

import re
import time
import uuid

import requests

from .base import (
    COLLECT_MAX_BYTES,
    COLLECT_MAX_FILES,
    AgentAdapter,
    AgentBudget,
    AgentOutcome,
    AgentTask,
    safe_relpath,
)

POLL_S = 2.0
START_GRACE_S = (
    60.0  # сколько ждать, пока ход хотя бы начнётся (сервер не взял вопрос — сбой стенда)
)
SETUP_TIMEOUT_S = 180.0
MCP_WAIT_S = 60.0  # сколько добиваться подключения навигатора агента в каталоге хода
MCP_OK = "connected"
MCP_SKIP = ("disabled",)  # выключен в конфиге продукта — не наш навигатор, не ждём
ABORTED = "MessageAbortedError"
SHELL_OK = "prism-shell-ok"


class OpencodeError(RuntimeError):
    """Сервер opencode отказал или не ответил — сбой стенда (run_agent пометит ход invalid)."""


class OpencodeAgent(AgentAdapter):
    name = "opencode"

    @classmethod
    def identity(cls, cfg: dict) -> dict:
        return identity(cfg)

    def prepare(self, setup):
        super().prepare(setup)
        from harness.navigators.registry import resolve_url

        cfg = setup.config
        self.name = cfg.get("name", self.name)
        self.base = resolve_url(cfg["url"]).rstrip("/")
        self.mode = cfg.get("agent", "")  # агент-режим продукта; пусто — режим по умолчанию сервера
        self.provider = cfg.get("provider", "litellm")
        self.ws_root = cfg.get("workspace_root", "C:\\run\\ws").rstrip("\\/")
        self.hint = cfg.get("project_hint", "")
        self.timeout = float(cfg.get("timeout_s", 60))
        # подготовка хода (оболочка сервера, GET /skill, MCP) на свежем экземпляре под нагрузкой бывает
        # дольше минуты (прогон 03.12.2026: 18 сбоев «GET … timeout» при четырёх ходах сразу)
        self.setup_timeout = float(cfg.get("setup_timeout_s", SETUP_TIMEOUT_S))
        self.mcp_wait_s = float(cfg.get("mcp_wait_s", MCP_WAIT_S))
        self.poll_s = float(cfg.get("poll_s", POLL_S))
        self.start_grace_s = float(cfg.get("start_grace_s", START_GRACE_S))
        self.http = requests.Session()
        self.http.trust_env = False  # прокси хоста к сервису стенда не относятся
        self.directory = ""
        self.sid = ""
        self.out = AgentOutcome()
        self.answered: set[str] = set()

    # ── HTTP ────────────────────────────────────────────────────────────────
    def _call(
        self,
        method: str,
        path: str,
        body=None,
        params: dict | None = None,
        ok=(200, 204),
        directory: str | None = None,
        timeout: float | None = None,
    ):
        # API v2 (/api/…) адресует каталог параметром location[directory], прежний — directory
        d = self.directory if directory is None else directory
        q = {"directory": d} if d and not path.startswith("/api/") else {}
        q.update(params or {})
        try:
            r = self.http.request(
                method, self.base + path, json=body, params=q, timeout=timeout or self.timeout
            )
        except requests.RequestException as e:
            raise OpencodeError(f"{method} {path}: {e}") from e
        if r.status_code not in ok:
            raise OpencodeError(f"{method} {path}: HTTP {r.status_code} {r.text[:300]}")
        r.encoding = "utf-8"
        return r.json() if r.content else None

    # ── шаги контракта ──────────────────────────────────────────────────────
    def start(self) -> None:
        self._call("GET", "/global/health")

    def submit(self, task: AgentTask) -> None:
        self.task = task
        name = f"{task.id}-{uuid.uuid4().hex[:8]}"
        # opencode каталог экземпляра не создаёт (ENOENT в FileSystem.access) — создаём его сами, но
        # средствами сервера: служебная сессия в корне и команда оболочки без модели (shell сервера — pwsh)
        self._root_shell(
            f"New-Item -ItemType Directory -Force '{name}' -ErrorAction Stop | Out-Null"
            + self._skills_copy(name)
        )
        self.directory = f"{self.ws_root}\\{name}"
        self._check_skills_seen()
        if self.setup.tools is not None:  # B/T: без навигатора ход не задаётся
            self._ensure_mcp()
        self.sid = self._call(
            "POST", "/session", {"title": f"prism {task.id}"}, timeout=self.setup_timeout
        )["id"]
        text = f"{task.system}\n\n---\n\n{task.prompt}" if task.system else task.prompt
        if (
            self.hint and self.setup.tools is not None
        ):  # навигатор стенда: B/T — id задачи, реалистичный — база
            text = f"{text}\n\n{self.hint.format(project=task.project or task.id)}"
        body: dict = {"parts": [{"type": "text", "text": text}]}
        if self.mode:
            body["agent"] = self.mode
        if self.setup.model_api_id:
            body["model"] = {"providerID": self.provider, "modelID": self.setup.model_api_id}
        self._call("POST", f"/session/{self.sid}/prompt_async", body)

    def wait(self, budget: AgentBudget) -> None:
        out, start = self.out, time.monotonic()
        busy_seen = False
        try:
            while True:
                if budget.wall_s and time.monotonic() - start > budget.wall_s:
                    self._call("POST", f"/session/{self.sid}/abort")
                    out.stopped_by = "budget:wall"
                    break
                self._answer_permissions()
                self._answer_questions()
                st = (self._call("GET", "/session/status") or {}).get(self.sid)
                if st and st.get("type") != "idle":
                    busy_seen = True
                elif busy_seen or self._has_reply():
                    break
                elif time.monotonic() - start > self.start_grace_s:
                    # ни разу не занят и ответа нет: сервер вопрос не взял (режим, модель, конфиг) —
                    # collect пометит ход invalid, а не ждать предел времени (или вечно при wall_s=0)
                    break
                time.sleep(self.poll_s)
        finally:
            out.elapsed = round(time.monotonic() - start, 3)

    def collect(self) -> AgentOutcome:
        out = self.out
        msgs = [m for m in (self._call("GET", f"/session/{self.sid}/message") or [])]
        assistant = [m for m in msgs if (m.get("info") or {}).get("role") == "assistant"]
        if not assistant:
            out.invalid, out.error = True, f"{self.name}: нет ответа ассистента"
            return out
        for m in assistant:
            for p in m.get("parts") or []:
                if p.get("type") == "tool":
                    out.tool_calls += 1
                    out.journal.append(
                        [p.get("tool", ""), (p.get("state") or {}).get("input") or {}]
                    )
                elif p.get("type") == "step-finish":
                    # opencode делит счёт: total = input + output + reasoning + cache (замер 03.12.2026:
                    # input 2085 при cache.read 36288). Приводим к семантике OpenAI, как у встроенного цикла
                    # (adapters/openai_compat.py): кэш — внутри входа, рассуждения — внутри выхода.
                    out.turns += 1
                    tk = p.get("tokens") or {}
                    cache = tk.get("cache") or {}
                    reasoning = int(tk.get("reasoning") or 0)
                    out.tokens_input += (
                        int(tk.get("input") or 0)
                        + int(cache.get("read") or 0)
                        + int(cache.get("write") or 0)
                    )
                    out.tokens_output += int(tk.get("output") or 0) + reasoning
                    out.tokens_reasoning += reasoning
                    out.tokens_cached += int(cache.get("read") or 0)
        last = assistant[-1]
        info = last.get("info") or {}
        out.answer = "\n".join(
            p.get("text", "")
            for p in last.get("parts") or []
            if p.get("type") == "text" and not p.get("synthetic")
        ).strip()
        out.answered_by = info.get("modelID", "")
        out.finish_reason = info.get("finish", "") or ""
        err = next(
            (
                (m.get("info") or {}).get("error")
                for m in assistant
                if (m.get("info") or {}).get("error")
            ),
            None,
        )
        if err and err.get("name") != ABORTED:
            detail = (err.get("data") or {}).get("message") or err.get("name")
            out.invalid, out.error = True, f"{self.name}: {detail}"
        if not out.invalid and self.setup.tools is not None:
            # навигатор отвалился посреди хода — модель доделывала без него: ход не годен
            down = self._mcp_down()
            if down:
                out.invalid = True
                out.error = f"{self.name}: навигатор отключился во время хода ({_fmt_mcp(down)})"
        if not out.invalid and self.task.collect:
            self._collect_files(self.task.collect)
        if not out.stopped_by:
            out.stopped_by = "error" if out.invalid else "answer"
        return out

    # ── реалистичный трек: сдача файлами ────────────────────────────────────
    def _collect_files(self, collect: str) -> None:
        """Дерево `<ход>\\<collect>` → outcome.files через файловый API сервера (GET /file, /file/content;
        проверено по сборке opencode DoC&coD 2.1.44). Каталог хода живёт в контейнере продукта — общего
        тома с харнессом нет и не нужно. Сначала опрашивается корень хода: его отказ — сбой стенда, а
        отсутствие каталога сдачи в нём — ответ агента («не сдал»)."""
        rel = safe_relpath(collect)
        if rel is None:
            raise OpencodeError(f"каталог сдачи вне каталога хода: {collect!r}")
        out = self.out
        parent = ""
        for part in rel.split("/"):  # каждый уровень пути сдачи — в листинге родителя
            nodes = self._call("GET", "/file", params={"path": parent}, timeout=self.setup_timeout)
            if not any(
                isinstance(n, dict) and n.get("type") == "directory" and n.get("name") == part
                for n in nodes or []
            ):
                return
            parent = f"{parent}/{part}" if parent else part
        total, stack = 0, [rel]
        while stack:
            cur = stack.pop()
            nodes = (
                self._call("GET", "/file", params={"path": cur}, timeout=self.setup_timeout) or []
            )
            for n in sorted(nodes, key=lambda n: str(n.get("name", ""))):
                path = f"{cur}/{n.get('name', '')}"
                if n.get("type") == "directory":
                    stack.append(path)
                    continue
                name = path[len(rel) + 1 :]
                if len(out.files) >= COLLECT_MAX_FILES:
                    out.files_skipped.append(f"{name} (предел сдачи)")
                    continue
                body = (
                    self._call(
                        "GET", "/file/content", params={"path": path}, timeout=self.setup_timeout
                    )
                    or {}
                )
                text = body.get("content")
                if body.get("type") != "text" or body.get("encoding") or not isinstance(text, str):
                    out.files_skipped.append(f"{name} (не текст UTF-8)")
                    continue
                total += len(text.encode("utf-8"))
                if total > COLLECT_MAX_BYTES:
                    out.files_skipped.append(f"{name} (предел сдачи)")
                    continue
                out.files[name] = text

    def teardown(self) -> None:
        if not self.directory:
            return
        try:
            if self.sid:
                self._call("DELETE", f"/session/{self.sid}")
        finally:
            try:
                self._call("POST", "/instance/dispose")  # отпустить каталог до удаления
                name = self.directory.rsplit("\\", 1)[-1]
                self._root_shell(f"Remove-Item -Recurse -Force '{name}' -ErrorAction Stop")
            finally:
                self.http.close()

    # ── этап 7б: слой скиллов манифеста ─────────────────────────────────────
    def _skills_copy(self, name: str) -> str:
        """Продолжение команды создания каталога хода: копия дерева слоя в `<ход>\\<target>`.

        Дерево смонтировано в сервис только на чтение (source_root); метка раскладки харнесса
        (.prism-skills.json) скиллом не является и удаляется из копии.
        """
        layer = self.setup.skills
        if layer is None:
            return ""
        conf = self.setup.config.get("skills") or {}
        if not conf.get("source_root") or not conf.get("target"):
            raise OpencodeError(
                "доставка скиллов: в agents/<имя>.yaml нужны skills.source_root и target"
            )
        src = f"{conf['source_root'].rstrip(chr(92) + '/')}\\{layer.dir.name}"
        dst = f"{name}\\{conf['target'].strip(chr(92) + '/')}"
        parent = dst.rsplit("\\", 1)[0]
        cmd = (
            f"; New-Item -ItemType Directory -Force '{parent}' -ErrorAction Stop | Out-Null"
            f"; Copy-Item -Recurse '{src}' '{dst}' -ErrorAction Stop"
            f"; Remove-Item -Force '{dst}\\.prism-skills.json' -ErrorAction SilentlyContinue"
        )
        # реестр проекта cc-1c-skills (v8path учебной платформы) — в корень хода, только вместе со слоем:
        # база без слоя лишнего файла в каталоге не видит
        if conf.get("v8_project"):
            cmd += (
                f"; Copy-Item '{conf['v8_project']}' '{name}\\.v8-project.json' -ErrorAction Stop"
            )
        return cmd

    def _check_skills_seen(self) -> None:
        """Каждый скилл слоя виден модели в каталоге хода (GET /skill) — иначе отпечаток соврал бы."""
        layer = self.setup.skills
        if layer is None:
            return
        skills = self._call("GET", "/skill", timeout=self.setup_timeout) or []
        seen = {s.get("name") for s in skills if isinstance(s, dict)}
        missing = sorted(set(layer.names) - seen)
        if missing:
            raise OpencodeError(
                f"доставка скиллов: сервер не видит {len(missing)} из {len(layer.names)} "
                f"({', '.join(missing[:5])}{'…' if len(missing) > 5 else ''})"
            )

    # ── навигатор агента (MCP продукта) ─────────────────────────────────────
    def _mcp_down(self) -> dict[str, str]:
        """Серверы MCP каталога хода не в строю: {имя: статус}. Пустой список серверов — тоже отказ:
        ход с навигатором без навигатора не задаётся."""
        res = self._call("GET", "/mcp", timeout=self.setup_timeout) or {}
        if not isinstance(res, dict) or not res:
            return {"(нет серверов)": "—"}
        state = {n: str((v or {}).get("status", "?")) for n, v in res.items()}
        return {n: s for n, s in state.items() if s != MCP_OK and s not in MCP_SKIP}

    def _ensure_mcp(self) -> None:
        """Навигатор агента подключён в каталоге хода (GET /mcp), иначе модель работала бы без него,
        а ход засчитался бы годным (прогон 03.12.2026: 14 отказов gyrfalcon под нагрузкой при
        navigator_failures 0 — провайдер харнесса в ходе агента не участвует). Упавший сервер
        переподключается (POST /mcp/{имя}/connect) до mcp_wait_s; не вышло — сбой стенда."""
        deadline = time.monotonic() + self.mcp_wait_s
        last = ""
        while True:
            down = self._mcp_down()
            if not down:
                return
            if time.monotonic() > deadline:
                raise OpencodeError(
                    f"навигатор агента не подключён: {_fmt_mcp(down)}{' — ' + last if last else ''}"
                )
            for name in down:
                if name.startswith("("):
                    continue
                try:
                    self._call("POST", f"/mcp/{name}/connect", timeout=self.setup_timeout)
                except OpencodeError as e:
                    last = str(e)[:200]
            time.sleep(self.poll_s)

    def _root_shell(self, command: str) -> None:
        """Команда оболочки сервера в корне рабочих каталогов — служебной сессией, без обращения к модели.

        Статус вызова оболочки — «completed» и при ошибке команды (проба 03.12.2026), поэтому успех
        подтверждает метка в выводе: команда идёт с -ErrorAction Stop, после ошибки метка не печатается.
        """
        root = self._call(
            "POST",
            "/session",
            {"title": "prism: служебная"},
            directory=self.ws_root,
            timeout=self.setup_timeout,
        )
        try:
            body = {"agent": self.mode or "build", "command": f"{command}; '{SHELL_OK}'"}
            res = self._call(
                "POST",
                f"/session/{root['id']}/shell",
                body,
                directory=self.ws_root,
                timeout=self.setup_timeout,
            )
            tool = next((p for p in (res or {}).get("parts") or [] if p.get("type") == "tool"), {})
            state = tool.get("state") or {}
            if SHELL_OK not in str(state.get("output") or ""):
                detail = state.get("error") or str(state.get("output") or state)[:300]
                raise OpencodeError(f"оболочка сервера: {command}: {detail}")
        finally:
            self._call("DELETE", f"/session/{root['id']}", directory=self.ws_root)

    # ── interact: разрешения и вопросы ──────────────────────────────────────
    def _answer_permissions(self) -> None:
        loc = {"location[directory]": self.directory}
        # API v2 — с opencode 1.19; на старом сервере 404 значит «запросов нет», а не сбой хода
        res = self._call("GET", "/api/permission/request", params=loc, ok=(200, 404))
        data = (res or {}).get("data") or []
        for p in data:
            if p.get("sessionID") != self.sid or p.get("id") in self.answered:
                continue
            self._call(
                "POST", f"/api/session/{self.sid}/permission/{p['id']}/reply", {"reply": "once"}
            )
            self.answered.add(p["id"])

    def _answer_questions(self) -> None:
        loc = {"location[directory]": self.directory}
        res = self._call("GET", "/api/question/request", params=loc, ok=(200, 404))
        data = (res or {}).get("data") or []
        for q in data:
            if q.get("sessionID") != self.sid or q.get("id") in self.answered:
                continue
            qs = [x for x in q.get("questions") or [] if isinstance(x, dict)]
            answer = self.interact(" ".join(str(x.get("question", "")) for x in qs))
            # ответ на каждый вопрос — список «выбранных меток»; свой текст — одной меткой
            self._call(
                "POST",
                f"/api/session/{self.sid}/question/{q['id']}/reply",
                {"answers": [[answer]] * max(1, len(qs))},
            )
            self.answered.add(q["id"])

    def _has_reply(self) -> bool:
        """Сервер уже простаивает, а занятым мы его не застали (короткий ход) — есть ли готовый ответ."""
        msgs = self._call("GET", f"/session/{self.sid}/message") or []
        last = msgs[-1].get("info") if msgs else None
        return bool(
            last and last.get("role") == "assistant" and (last.get("time") or {}).get("completed")
        )


def identity(cfg: dict) -> dict:
    """Версии для отпечатка: opencode (GET /global/health) и продукт — по каталогу плагинов в конфиге
    сервера (`…/<издатель>.<имя>-<версия>/plugin/…`), плюс свои скиллы (GET /skill: имя, описание,
    содержимое). Не ответил — сбой стенда до прогона."""
    from harness.navigators.registry import resolve_url

    base = resolve_url(cfg["url"]).rstrip("/")
    s = requests.Session()
    s.trust_env = False
    timeout = float(cfg.get("timeout_s", 60))
    try:
        h = s.get(base + "/global/health", timeout=timeout)
        h.raise_for_status()
        c = s.get(base + "/config", timeout=timeout)
        c.raise_for_status()
        c.encoding = "utf-8"
        plugins = (c.json() or {}).get("plugin") or []
        version = (h.json() or {}).get("version", "?")
        # GET /skill поднимает экземпляр каталога — на холодном сервере дольше минуты (03.12.2026)
        k = s.get(base + "/skill", timeout=float(cfg.get("setup_timeout_s", SETUP_TIMEOUT_S)))
        k.raise_for_status()
        k.encoding = "utf-8"
        skills = k.json() or []
        if not isinstance(skills, list):
            raise ValueError(f"GET /skill: ожидался список, пришло {type(skills).__name__}")
    except (requests.RequestException, ValueError, AttributeError) as e:
        raise OpencodeError(f"сервер opencode не отвечает ({base}): {e}") from e
    from harness.skills import own_skills

    ident: dict = {"server": f"opencode@{version}"}
    product = _product_from_plugins(plugins)
    if product:
        ident["product"] = product
    # свои скиллы продукта (DoC&coD — из расширения, плюс встроенные opencode); location — путь, не в хэш
    ident["skills"] = own_skills(skills, ("description", "content"))
    return ident


def _fmt_mcp(down: dict[str, str]) -> str:
    return ", ".join(f"{n}={s}" for n, s in sorted(down.items()))


def _product_from_plugins(plugins: list) -> str:
    for p in plugins:
        m = re.search(r"/([\w.-]+?)-(\d+(?:\.\d+)+)/plugin/", str(p))
        if m:
            return f"{m.group(1)}@{m.group(2)}"
    return ""
