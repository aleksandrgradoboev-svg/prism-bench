"""Адаптер агента «Бисмарк» по HTTP API его сервера (НАША доработка, этап 6в).

Сервер Бисмарка — сервис compose `agent-bismarck` (docker/bismarck/): харнесс сам живёт в контейнере и
запускать контейнеры не может, поэтому сервер постоянный, а чистоту прогона даёт ЛОКАЛЬНЫЙ ПРОЕКТ на каждый
ход — своё пустое рабочее пространство, навигатор стенда с индексом задачи. После хода проект уходит в архив
и удаляется администратором (пользователь стенда — администратор своего сервера).

Шаги контракта (harness/agents/base.py):
  start     вход (POST /api/login)
  submit    проект (POST /api/projects, nav = навигатор сервера + индекс задачи), сессия с моделью манифеста,
            поток событий, вопрос в рамке промпта категории (свой системный промпт у Бисмарка — его, рамку
            формата ответа даём текстом вопроса)
  wait      поток SSE до `done`: usage → токены, tool_start → журнал, `error` → сбой стенда (invalid);
            вышло время — abort, ход оценивается как есть (stopped_by=budget:wall)
  collect   итог — последняя реплика ассистента в истории сессии; модель ответа — answered_by
  teardown  архив проекта и удаление (сбой здесь итог не меняет)

Аргументы вызовов инструментов API истории не отдаёт — в журнал идут имена (аргументы — в журнале сервера).
"""

from __future__ import annotations

import json
import os
import time
import uuid

import requests

from .base import AgentAdapter, AgentBudget, AgentOutcome, AgentTask


class BismarckError(RuntimeError):
    """Сервер Бисмарка отказал или не ответил — сбой стенда (run_agent пометит ход invalid)."""


class BismarckAgent(AgentAdapter):
    name = "bismarck"

    @classmethod
    def identity(cls, cfg: dict) -> dict:
        return identity(cfg)

    def prepare(self, setup):
        super().prepare(setup)
        from harness.navigators.registry import resolve_url

        cfg = setup.config
        self.base = resolve_url(cfg["url"]).rstrip("/")
        self.login_name = cfg.get("login", "prism")
        key_env = cfg.get("key_env", "PRISM_BISMARCK_KEY")
        self.key = os.environ.get(key_env, "").strip()
        if not self.key:
            raise BismarckError(f"ключ входа не задан: переменная {key_env} пуста")
        self.timeout = float(cfg.get("timeout_s", 60))
        self.http = requests.Session()
        self.http.trust_env = False  # прокси хоста к сервису стенда не относятся
        self.token = ""
        self.project = ""
        self.sid = ""
        self.out = AgentOutcome()
        self._events = None

    # ── HTTP ────────────────────────────────────────────────────────────────
    def _call(self, method: str, path: str, body: dict | None = None, ok=(200, 201, 202, 204)):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            r = self.http.request(
                method, self.base + path, json=body, headers=headers, timeout=self.timeout
            )
        except requests.RequestException as e:
            raise BismarckError(f"{method} {path}: {e}") from e
        if r.status_code not in ok:
            raise BismarckError(f"{method} {path}: HTTP {r.status_code} {r.text[:300]}")
        return (
            r.json()
            if r.content and r.headers.get("Content-Type", "").startswith("application/json")
            else None
        )

    # ── шаги контракта ──────────────────────────────────────────────────────
    def start(self) -> None:
        self.token = self._call("POST", "/api/login", {"login": self.login_name, "key": self.key})[
            "token"
        ]

    def submit(self, task: AgentTask) -> None:
        self.task = task
        nav = None
        if self.setup.tools is not None:  # B/T: навигатор стенда, индекс = id задачи
            navs = self._call("GET", "/api/projects/navigators") or []
            if not navs:
                raise BismarckError(
                    "у сервера нет навигатора (projects[].nav_url в конфиге сервиса)"
                )
            nav = {"url": navs[0]["url"], "index": task.id}
        title = f"prism {task.id} {uuid.uuid4().hex[:6]}"
        self.project = self._call("POST", "/api/projects", {"title": title, "nav": nav})["id"]
        body = {"project": self.project}
        if self.setup.model_api_id:
            body["model"] = self.setup.model_api_id
        self.sid = self._call("POST", "/api/sessions", body)["id"]
        try:  # поток открываем ДО вопроса — первые события не теряются
            self._events = self.http.get(
                f"{self.base}/api/sessions/{self.sid}/events",
                headers={"Authorization": f"Bearer {self.token}", "Accept": "text/event-stream"},
                stream=True,
                timeout=(self.timeout, 60),  # чтение: сервер шлёт ping каждые 15 с
            )
        except requests.RequestException as e:
            raise BismarckError(f"поток событий: {e}") from e
        if self._events.status_code != 200:
            raise BismarckError(f"поток событий: HTTP {self._events.status_code}")
        # text/event-stream без charset requests декодирует как ISO-8859-1 — кириллица ломалась бы
        # (текст ошибок в записи хода). Поток SSE по спецификации всегда UTF-8.
        self._events.encoding = "utf-8"
        text = f"{task.system}\n\n---\n\n{task.prompt}" if task.system else task.prompt
        self._call("POST", f"/api/sessions/{self.sid}/prompt", {"text": text})

    def wait(self, budget: AgentBudget) -> None:
        out, start = self.out, time.monotonic()
        event = ""
        try:
            for line in self._events.iter_lines(decode_unicode=True):
                if budget.wall_s and time.monotonic() - start > budget.wall_s:
                    self._call("POST", f"/api/sessions/{self.sid}/abort")
                    out.stopped_by = "budget:wall"
                    break
                if not line or line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                data = _json(line[5:])
                if event == "usage":
                    out.turns += 1
                    out.tokens_input += int(data.get("prompt") or 0)
                    out.tokens_output += int(data.get("output") or 0)
                elif event == "tool_start":
                    out.tool_calls += 1
                    out.journal.append([data.get("name", ""), {}])
                elif event == "error":
                    out.invalid, out.error = True, f"Бисмарк: {data.get('error', 'ответ сорвался')}"
                elif event == "done":
                    reason = data.get("stopReason", "")
                    out.finish_reason = reason
                    out.stopped_by = out.stopped_by or ("answer" if reason == "stop" else reason)
                    if reason == "error" and not out.invalid:
                        out.invalid, out.error = True, "Бисмарк: ответ закончился ошибкой"
                    break
            else:  # поток кончился без done — сервер оборвал ответ
                if not out.stopped_by:
                    out.invalid, out.error = True, "Бисмарк: поток событий оборвался без done"
        except requests.RequestException as e:
            out.invalid, out.error = True, f"Бисмарк: поток событий: {e}"
        finally:
            out.elapsed = round(time.monotonic() - start, 3)
            self._events.close()

    def collect(self) -> AgentOutcome:
        hist = self._call("GET", f"/api/sessions/{self.sid}") or {}
        last = next(
            (m for m in reversed(hist.get("messages") or []) if m.get("role") == "assistant"), {}
        )
        self.out.answer = last.get("text", "") or ""
        self.out.answered_by = last.get("model", "") or hist.get("model", "")
        return self.out

    def teardown(self) -> None:
        if not self.project:
            return
        self._call("POST", f"/api/projects/{self.project}/archive")
        self._call(
            "POST",
            f"/api/admin/local-projects/{self.project}/delete",
            {"reason": "prism-bench: проект одного хода, удаляется после хода"},
        )
        self.http.close()


def identity(cfg: dict) -> dict:
    """Версия сервера (GET /api/health) и свои скиллы для отпечатка. Не ответил — сбой стенда до прогона.

    Скиллы — GET /api/admin/settings под входом стенда: локальный проект видит все скиллы сервера
    (AllSkills), это и есть набор у модели. Сервер отдаёт имя, описание и путь — содержимого нет, поэтому
    в хэш идут имя и описание; правка тела скилла без смены описания видна только по версии сервера.
    """
    from harness.navigators.registry import resolve_url
    from harness.skills import own_skills

    base = resolve_url(cfg["url"]).rstrip("/")
    key_env = cfg.get("key_env", "PRISM_BISMARCK_KEY")
    key = os.environ.get(key_env, "").strip()
    if not key:
        raise BismarckError(f"ключ входа не задан: переменная {key_env} пуста")
    timeout = float(cfg.get("timeout_s", 60))
    s = requests.Session()
    s.trust_env = False
    try:
        r = s.get(base + "/api/health", timeout=timeout)
        r.raise_for_status()
        version = r.json().get("version", "?")
        t = s.post(
            base + "/api/login",
            json={"login": cfg.get("login", "prism"), "key": key},
            timeout=timeout,
        )
        t.raise_for_status()
        st = s.get(
            base + "/api/admin/settings",
            headers={"Authorization": f"Bearer {t.json()['token']}"},
            timeout=timeout,
        )
        st.raise_for_status()
        st.encoding = "utf-8"
        skills = st.json().get("skills") or []
    except (requests.RequestException, ValueError, KeyError, AttributeError) as e:
        raise BismarckError(f"сервер Бисмарка не отвечает ({base}): {e}") from e
    finally:
        s.close()
    return {"server": f"bismarck@{version}", "skills": own_skills(skills, ("description",))}


def _json(raw: str) -> dict:
    try:
        v = json.loads(raw.strip() or "{}")
        return v if isinstance(v, dict) else {}
    except json.JSONDecodeError:
        return {}
