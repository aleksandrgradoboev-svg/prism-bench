"""Одноразовые CLI-агенты с изолированными профилями и каналом из манифеста."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit

import yaml

from harness.agents.base import (
    AgentAdapter,
    AgentBudget,
    AgentOutcome,
    AgentSetup,
    AgentTask,
    read_tree,
    safe_relpath,
)
from harness.settings import credentials_env

_OS_ENV = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL"}


def _env(root: Path) -> dict[str, str]:
    home = root / "home"
    temp = root / "temp"
    home.mkdir()
    temp.mkdir()
    env = {key: value for key, value in os.environ.items() if key.upper() in _OS_ENV}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        APPDATA=str(home),
        LOCALAPPDATA=str(home),
        XDG_CONFIG_HOME=str(home),
        XDG_DATA_HOME=str(home),
        XDG_CACHE_HOME=str(home),
        TEMP=str(temp),
        TMP=str(temp),
        TMPDIR=str(temp),
        NO_COLOR="1",
    )
    return env


class HeadlessAgent(AgentAdapter):
    entry_env = ""
    enforced_limits = ("wall_s",)

    # свои скиллы продукта: по поставке, для сверки совпадения имён со слоем (каталог сессии не опрашивается)
    builtin_skills: tuple[str, ...] = ()

    @classmethod
    def _full_env(cls, cfg: dict) -> bool:
        """Профиль «полная среда» (НАШЕ, 11.12.2026): навигатор, оболочка, файлы и слой скиллов — как у
        агента со своим сервером. Без него CLI сдаёт голый текст модуля (профиль этапа 10)."""
        return cfg.get("environment") == "full"

    @classmethod
    def _command(cls) -> list[str]:
        raw = os.environ.get(cls.entry_env)
        if not raw or not Path(raw).is_absolute() or not Path(raw).is_file():
            raise ValueError(f"задайте {cls.entry_env} как абсолютный путь к CLI или Node-бандлу")
        if Path(raw).suffix.lower() in {".js", ".mjs", ".cjs"}:
            node = os.getenv("PRISM_AGENT_NODE") or shutil.which("node")
            if not node or not Path(node).is_absolute() or not Path(node).is_file():
                raise ValueError("укажите Node.js в PRISM_AGENT_NODE или добавьте его в PATH")
            return [node, raw]
        if Path(raw).suffix.lower() in {".bat", ".cmd", ".ps1"}:
            raise ValueError("укажите исполняемый файл или Node-бандл вместо оболочки")
        return [raw]

    @classmethod
    def identity(cls, cfg: dict) -> dict:
        command = cls._command()
        with TemporaryDirectory(prefix="prism-cli-version-") as directory:
            root = Path(directory)
            version = subprocess.run(  # noqa: S603
                [*command, "--version"],
                cwd=root,
                env=_env(root),
                capture_output=True,
                check=True,
                timeout=20,
                encoding="utf-8",
                errors="replace",
            ).stdout.strip()
        if not version:
            raise ValueError(f"{cls.name}: CLI не сообщил версию")
        return {
            "version": version,
            "entry_sha256": hashlib.sha256(Path(command[-1]).read_bytes()).hexdigest(),
            "navigator": "none",
            "skills": "none",
            "limits_enforced": list(cls.enforced_limits),
        } | (cls._full_identity(cfg) if cls._full_env(cfg) else {})

    @classmethod
    def _full_identity(cls, cfg: dict) -> dict:
        from harness.navigators.registry import resolve_url

        return {
            "navigator": f"mcp:{cfg.get('navigator_name', 'gyrfalcon')}",
            "navigator_url": resolve_url(cfg["navigator_url"]),
            "skills": {
                "names": list(cls.builtin_skills),
                "count": None,
                "source": f"поставка {cls.name}, каталог сессии не опрошен",
            },
        }

    def prepare(self, setup: AgentSetup) -> None:
        super().prepare(setup)
        if not self._full_env(setup.config) and (
            setup.tools is not None or setup.navigator or setup.skills is not None
        ):
            raise ValueError("этот профиль CLI не поддерживает навигатор или внешний слой скиллов")
        access = setup.model_entry.access if setup.model_entry is not None else None
        if access is None or access.adapter != "openai_compat" or not access.endpoint:
            raise ValueError("нужна модель с OpenAI-совместимым endpoint")
        known = credentials_env()
        key_name = access.api_key_env or "OPENAI_COMPAT_API_KEY"
        self.secret = os.getenv(key_name) or known.get(key_name, "")
        if not self.secret and access.api_key_env:
            raise ValueError(f"нет ключа {key_name}")
        endpoint = access.endpoint
        if endpoint.startswith("env:"):
            name = endpoint[4:]
            endpoint = os.getenv(name) or known.get(name, "")
        address = urlsplit(endpoint)
        if (
            address.scheme not in {"http", "https"}
            or not address.hostname
            or address.username
            or address.password
            or address.query
            or address.fragment
        ):
            raise ValueError("endpoint должен быть HTTP(S)-адресом без встроенных ключей")
        self.endpoint = endpoint.rstrip("/")
        self.model = setup.model_api_id
        self.effort = setup.config.get("reasoning_effort") or access.reasoning_effort
        self.ca = os.getenv("PRISM_CA_BUNDLE") or known.get("PRISM_CA_BUNDLE")
        self.command = self._command()
        cfg = setup.config
        self.full = self._full_env(cfg)
        if self.full:
            from harness.navigators.registry import resolve_url

            if not cfg.get("navigator_url"):
                raise ValueError(
                    f"{self.name}: полной среде нужен navigator_url в agents/<имя>.yaml"
                )
            self.navigator_url = resolve_url(cfg["navigator_url"])
            self.hint = cfg.get("project_hint", "")
            if setup.skills is not None and not (cfg.get("skills") or {}).get("target"):
                raise ValueError("доставка скиллов: в agents/<имя>.yaml нужен skills.target")

    def start(self) -> None:
        self.temporary = TemporaryDirectory(prefix=f"prism-{self.name}-")
        self.root = Path(self.temporary.name)
        self.env = _env(self.root)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        if self.full and self.setup.skills is not None:
            self._skills_copy()

    def _skills_copy(self) -> None:
        """Слой скиллов — в родной корень скиллов проекта у продукта (skills.target относительно хода);
        реестр проекта cc-1c-skills (v8path учебной платформы) — в корень хода, как у DoC&coD."""
        layer = self.setup.skills
        conf = self.setup.config.get("skills") or {}
        dst = self.workspace / Path(*conf["target"].replace("\\", "/").strip("/").split("/"))
        shutil.copytree(layer.dir, dst)
        (dst / ".prism-skills.json").unlink(missing_ok=True)
        seen = sorted(p.parent.name for p in dst.glob("*/SKILL.md"))
        missing = sorted(set(layer.names) - set(seen))
        if missing:
            raise ValueError(
                f"доставка скиллов: в каталоге хода нет {len(missing)} из {len(layer.names)} "
                f"({', '.join(missing[:5])})"
            )
        if conf.get("v8_project"):
            shutil.copyfile(conf["v8_project"], self.workspace / ".v8-project.json")

    def submit(self, task: AgentTask) -> None:
        if task.collect and not self.full:
            raise ValueError("сдача файлами требует полной среды (environment: full)")
        self.task = task
        self.prompt = "\n\n".join(part for part in (task.system, task.prompt) if part)
        # B/T: проект навигатора называет пользователь — той же строкой, что у DoC&coD;
        # реалистичный трек: проект — база задачи (task.project), а не id задачи
        if self.full and self.hint and self.setup.tools is not None:
            self.prompt = f"{self.prompt}\n\n{self.hint.format(project=task.project or task.id)}"

    def _launch(self, budget: AgentBudget) -> tuple[list[str], str | None]:
        raise NotImplementedError

    def _result(self, stdout: str) -> AgentOutcome:
        raise NotImplementedError

    def _partial(self, stdout: str) -> AgentOutcome:
        """Ход оборван по времени: что агент успел вывести (журнал, шаги, токены). По умолчанию — ничего."""
        return AgentOutcome()

    def wait(self, budget: AgentBudget) -> None:
        args, stdin = self._launch(budget)
        started = monotonic()
        with subprocess.Popen(  # noqa: S603
            [*self.command, *args],
            cwd=self.workspace,
            env=self.env,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            start_new_session=os.name != "nt",
        ) as proc:
            try:
                stdout, stderr = proc.communicate(input=stdin, timeout=budget.wall_s or None)
                if proc.returncode:
                    detail = stderr.strip() or stdout.strip()
                    if self.secret:
                        detail = detail.replace(self.secret, "[скрыто]")
                    self.outcome = AgentOutcome(
                        invalid=True,
                        stopped_by="error",
                        error=f"{self.name}: код {proc.returncode}: {detail[-500:]}",
                    )
                else:
                    self.outcome = self._result(stdout)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    system = Path(
                        self.env.get("SystemRoot") or self.env.get("SYSTEMROOT") or r"C:\Windows"
                    )
                    try:
                        subprocess.run(  # noqa: S603
                            [
                                str(system / "System32/taskkill.exe"),
                                "/PID",
                                str(proc.pid),
                                "/T",
                                "/F",
                            ],
                            capture_output=True,
                            timeout=10,
                            check=False,
                        )
                    except (OSError, subprocess.TimeoutExpired):
                        proc.kill()
                    if proc.poll() is None:
                        proc.kill()
                else:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                # дочитать уже выведенное: без этого обрыв по времени стирал журнал хода целиком (12.12.2026 —
                # DSH на реалистичной задаче: 1200 с, «0 шагов, 0 токенов», причина неизвестна)
                try:
                    tail, _ = proc.communicate(timeout=30)
                except (subprocess.TimeoutExpired, ValueError, OSError):
                    tail = ""
                try:
                    self.outcome = self._partial(tail or "")
                except (ValueError, KeyError, TypeError):
                    self.outcome = AgentOutcome()
                self.outcome.stopped_by = "budget:wall"
        self.outcome.elapsed = monotonic() - started

    def collect(self) -> AgentOutcome:
        task = getattr(self, "task", None)
        if task is not None and task.collect and not self.outcome.invalid:
            rel = safe_relpath(task.collect)
            if rel is None:
                raise ValueError(f"каталог сдачи вне каталога хода: {task.collect!r}")
            read_tree(self.workspace / rel, self.outcome)
        return self.outcome

    def teardown(self) -> None:
        if hasattr(self, "temporary"):
            self.temporary.cleanup()


class DeepSeekHarnessAgent(HeadlessAgent):
    name = "dsh"
    entry_env = "PRISM_DSH_ENTRY"
    enforced_limits = ("wall_s", "max_tokens")
    disabled_plugins = (
        "session-log-deepseek",
        "session-telemetry-otel",
        "web-deepseek-api",
        "tool-bash",
        "tool-pwsh",
        "tool-jobs",
        "tool-fs",
        "tool-fs-search",
        "tool-working-directory",
        "tool-skill",
        "tool-agent-team",
        "tool-subagent-control",
        "tool-subagent",
        "tool-subagent-fork",
        "tool-workflow",
        "tool-todo",
        "tool-goal",
        "tool-web",
    )

    # Полная среда: отключено только то, что уводит данные наружу (телеметрия, журнал сессий у вендора,
    # веб). Оболочка, файлы, скиллы, подагенты — сам продукт, как у DoC&coD.
    full_disabled_plugins = (
        "session-log-deepseek",
        "session-telemetry-otel",
        "web-deepseek-api",
        "tool-web",
    )

    builtin_skills = ("dsh-doc", "office", "office-docx", "office-pptx", "office-xlsx")

    @classmethod
    def _full_identity(cls, cfg: dict) -> dict:
        return super()._full_identity(cfg) | {
            "disabled_plugins": list(cls._disabled(cfg)),
            "permission_mode": cfg.get("permission_mode", "workspace-write"),
        }

    @classmethod
    def _disabled(cls, cfg: dict) -> tuple[str, ...]:
        if not cls._full_env(cfg):
            return cls.disabled_plugins
        return tuple(cfg.get("disabled_plugins") or cls.full_disabled_plugins)

    def _launch(self, budget: AgentBudget) -> tuple[list[str], str]:
        self.env["DSH_HOME"] = str(self.root / "home")
        self.env["DSH_TELEMETRY_DISABLED"] = "true"
        self.env["PRISM_AGENT_API_KEY"] = self.secret
        if self.ca:
            self.env["NODE_EXTRA_CA_CERTS"] = self.ca
        model = {"id": self.model, "maxTokens": budget.max_tokens}
        selection = {"provider": "prism", "model": self.model}
        if self.effort:
            model["reasoningEfforts"] = {self.effort: self.effort}
            selection["reasoningEffort"] = self.effort
        extra = []
        if self.full:
            # навигатор стенда — MCP-клиентом самого DSH; не поднялся — ход падает (сбой стенда), а не
            # идёт молча без инструментов
            extra.append(
                {
                    "insert": [
                        {
                            "id": "mcp-navigator",
                            "name": "@deepseek-ai/dsh-mcp-client",
                            "config": {
                                "serverName": self.setup.config.get("navigator_name", "gyrfalcon"),
                                "transport": "streamable-http",
                                "url": self.navigator_url,
                                "failOnStartupError": True,
                                "startupTimeoutMs": 60000,
                            },
                        }
                    ]
                }
            )
        patch = [
            *extra,
            *({"id": plugin, "disabled": True} for plugin in self._disabled(self.setup.config)),
            {"id": "agent-default-model", "config": selection},
            {
                "id": "llm-pi-ai",
                "config": {
                    "providers": {
                        "prism": {
                            "api": "openai-completions",
                            "baseURL": self.endpoint,
                            "apiKeyEnv": "PRISM_AGENT_API_KEY",
                            "compat": {"maxTokensField": "max_tokens"},
                            "models": [model],
                        }
                    }
                },
            },
        ]
        path = self.root / "prism.patch.yml"
        path.write_text(yaml.safe_dump(patch), encoding="utf-8")
        return [
            "--profile",
            "headless",
            "--patch",
            str(path),
            "--permission-mode",
            self.setup.config.get("permission_mode", "workspace-write")
            if self.full
            else "read-only",
            "--approval-policy",
            "never",
            "--json",
            "-",
        ], self.prompt

    def _result(self, stdout: str) -> AgentOutcome:
        events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
        finals = [event for event in events if event.get("type") == "final"]
        if len(finals) != 1 or not finals[0].get("text"):
            raise ValueError("в потоке событий отсутствует финальный ответ")
        return self._from_events(events, finals[0])

    def _partial(self, stdout: str) -> AgentOutcome:
        """Обрыв по времени: события до обрыва; последняя строка может быть оборвана — её пропускаем."""
        events = []
        for line in stdout.splitlines():
            if line.strip():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return self._from_events(events, None)

    @staticmethod
    def _from_events(events: list[dict], final: dict | None) -> AgentOutcome:
        journal = [
            [event["tool"], event.get("input")]
            for event in events
            if event.get("type") == "tool_call"
        ]
        steps = [
            event
            for event in events
            if event.get("type") == "status" and event.get("phase") == "step_end"
        ]
        usage = [event.get("usage") or {} for event in steps]
        reason = (final or {}).get("reason")
        if isinstance(reason, dict):
            reason = reason.get("kind")
        cached = sum(item.get("cacheReadTokens", 0) for item in usage)
        return AgentOutcome(
            answer=final["text"] if final else "",
            stopped_by="answer" if final else "",
            finish_reason=reason or "",
            turns=len(steps),
            journal=journal,
            tool_calls=len(journal),
            tokens_input=sum(
                item.get("inputTokens", 0) + item.get("cacheWriteTokens", 0) for item in usage
            )
            + cached,
            tokens_output=sum(item.get("outputTokens", 0) for item in usage),
            tokens_cached=cached,
        )


class ZCodeAgent(HeadlessAgent):
    name = "zcode"
    entry_env = "PRISM_ZCODE_ENTRY"
    denied_tools = (
        "Bash Read Glob Grep Edit Write Agent Task AskUserQuestion EnterPlanMode ExitPlanMode WebSearch WebFetch "
        "TaskOutput TaskStop TodoRead TodoWrite ReadSessionContext CreateWorkflow AmendWorkflow SaveWorkflow "
        "EvalWorkflowSnippet ListWorkflowRuns GetWorkflowRun ResumeWorkflowRun ResolveWorkflowQuestion "
        "ListSavedWorkflows ListModels"
    )
    prompt_prefix = "Рабочий каталог пуст. Сразу верните готовый модуль текстом по условию ниже."
    # Полная среда: запрещено только уводящее наружу и то, что ждёт человека (headless — ответить некому).
    full_denied_tools = "WebSearch WebFetch AskUserQuestion EnterPlanMode ExitPlanMode"

    def _launch(self, budget: AgentBudget) -> tuple[list[str], None]:
        home = self.root / "home"
        self.env["ZCODE_DATA_BASE_DIR"] = str(home)
        self.env["ZCODE_STORAGE_DIR"] = str(home / "storage")
        self.env["ZCODE_MODEL_TELEMETRY_ENABLED"] = "false"
        builtin = os.getenv("PRISM_ZCODE_BUILTIN_CONFIG")
        if builtin:
            path = Path(builtin)
            if not path.is_absolute() or not path.is_file():
                raise ValueError("PRISM_ZCODE_BUILTIN_CONFIG должен указывать на файл настроек CLI")
            self.env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = builtin
        if self.ca:
            self.env["ZCODE_AGENT_CA_CERT"] = self.ca
            self.env["NODE_EXTRA_CA_CERTS"] = self.ca
        provider = {
            "providerId": "prism",
            "providerName": "PRISM",
            "config": {
                "group": "standard-personal",
                "access": {"type": "api-key", "apiKey": self.secret},
                "api": {"type": "openai-chat-completions", "baseUrl": self.endpoint},
                "personalModelIds": [self.model],
            },
        }
        path = home / "provider.json"
        path.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "config": {
                        "providerConfigRules": {"providerRules": [provider]},
                        "modelConfigRules": {
                            "providerModelRules": [],
                            "manualProviderModelRules": [],
                        },
                        "defaultModelSelection": {"providerId": "prism", "modelId": self.model},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"] = str(path)
        config = home / ".zcode/cli/config.json"
        config.parent.mkdir(parents=True)
        if self.full:
            # навигатор стенда — MCP-клиентом самого ZCode; скиллы — из <ход>/.zcode/skills (skills.target)
            settings = {
                "features": dict(mcp=True, subagent=True, memory=False, skill=True),
                "memory": {"use": False},
                "plugins": {"enabled": False},
                "hooks": {"enabled": False},
                "mcp": {
                    "servers": {
                        self.setup.config.get("navigator_name", "gyrfalcon"): {
                            "type": "http",
                            "url": self.navigator_url,
                        }
                    }
                },
            }
        else:
            settings = {
                "features": dict(mcp=False, subagent=False, memory=False, skill=False),
                "memory": {"use": False},
                "plugins": {"enabled": False},
                "skills": {"enabled": False},
                "hooks": {"enabled": False},
            }
        config.write_text(json.dumps(settings), encoding="utf-8")
        return [
            "--prompt",
            self.prompt if self.full else f"{self.prompt_prefix}\n\n{self.prompt}",
            "--cwd",
            str(self.workspace),
            "--mode",
            # headless без клиента разрешений: build отказывает во всём, что требует одобрения (MCP, оболочка);
            # yolo одобряет, а --disallowed-tools проверяется раньше режима и остаётся в силе
            self.setup.config.get("mode", "yolo") if self.full else "build",
            "--output-format",
            "stream-json" if self.full else "json",
            "--disallowed-tools",
            self.full_denied_tools if self.full else self.denied_tools,
            *(["--no-browser"] if self.full else []),
        ], None

    def _result(self, stdout: str) -> AgentOutcome:
        if getattr(self, "full", False):
            return self._stream_result(stdout)
        return self._summary(json.loads(stdout))

    def _stream_result(self, stdout: str) -> AgentOutcome:
        events = []
        for line in stdout.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        dump = os.getenv("PRISM_ZCODE_EVENTS_DUMP")
        if dump:
            Path(dump).mkdir(parents=True, exist_ok=True)
            (Path(dump) / f"{self.workspace.parent.name}.jsonl").write_text(
                stdout, encoding="utf-8"
            )
        summary = [e for e in events if isinstance(e, dict) and "response" in e and "usage" in e]
        if not summary:
            raise ValueError("в потоке событий нет итоговой сводки ответа")
        outcome = self._summary(summary[-1])
        outcome.journal = [
            [call["name"], call.get("input")]
            for call in (self._tool_call(e) for e in events)
            if call
        ]
        outcome.tool_calls = len(outcome.journal)
        return outcome

    @staticmethod
    def _tool_call(event: dict) -> dict | None:
        """Один вызов — одно событие tool.updated с kind=scheduled (уникальный toolCallId); отказ в разрешении
        пишется в журнал отдельной строкой, чтобы ход без инструментов не выглядел рабочим."""
        payload = event.get("payload") or {}
        if event.get("type") == "tool.updated" and payload.get("kind") == "scheduled":
            return {"name": payload.get("toolName", "?"), "input": payload.get("input")}
        if event.get("type") == "permission.resolved" and payload.get("decision") == "deny":
            return {"name": "permission.denied", "input": payload.get("reason")}
        return None

    def _summary(self, result: dict) -> AgentOutcome:
        if not result.get("response"):
            raise ValueError("в результате CLI отсутствует текст ответа")
        usage = result.get("usage") or {}
        cached = usage.get("cacheReadTokens", 0)
        return AgentOutcome(
            answer=result["response"],
            stopped_by="answer",
            turns=usage.get("modelRequestCount", 0),
            tokens_input=usage.get("inputTokens", 0),
            tokens_output=usage.get("outputTokens", 0),
            tokens_reasoning=usage.get("reasoningTokens", 0),
            tokens_cached=cached,
        )
