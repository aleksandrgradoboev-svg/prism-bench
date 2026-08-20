"""Адаптер «контур»: вместо HTTP-запроса к модели запускает агентный харнесс Kilo (kilo.exe).

НАША ПРАВКА (не вендорская) — задача my-tasks/task-prism-own-tools.md. Смысл: измерить,
сколько к работоспособности кода добавляет обвязка вокруг модели (правила, скиллы, MCP,
память), а не сама модель. Канал сравнивается с openai_compat на ту же модель: разница и
есть вклад обвязки.

Слои переключаются РАБОЧИМ КАТАЛОГОМ и флагами, а не переписыванием адаптера: Kilo берёт
правила (.kilo/rules), плагины и MCP из каталога запуска. Параметры канала едут в
access.endpoint строкой «ключ=значение;…», чтобы не править вендорские модели данных:

    endpoint: "dir=C:/Skynet;agent=build;pure=0;timeout=600"

    dir     — рабочий каталог (обязателен): пустой = харнесс без наших правил,
              C:/Skynet = контур с правилами/MCP/плагинами
    agent   — --agent (необязательно)
    pure    — 1 → --pure (без внешних плагинов)
    model   — --model provider/model (необязательно; иначе модель из конфига Kilo)
    timeout — потолок ожидания, сек (умолчание 600). Локальная модель зависает намертво,
              без таймаута один затык съедает весь прогон (замер 14.08.2026)
    exe     — путь к kilo.exe (иначе ищется в ~/.vscode/extensions)

Вывод берётся из `--format json` — это JSONL событий, а не текст: служебные строки в
ответ не попадают в принципе, и токены отдаются в событии step_finish.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from ..types import ChatMessage, LLMResult
from .base import Adapter

# Куда писать журнал вызовов (PRISM_KILO_LOG). PRISM неуспешные вызовы молча отбрасывает: прогон
# из 15 задач завершается файлом с пустым task_results и без единого слова о причине (напоролись
# 19.08.2026, два прогона подряд). Журнал — единственное место, где видно, что ответил подпроцесс.
_LOG = os.environ.get("PRISM_KILO_LOG", "")


def parse_endpoint(endpoint: str) -> dict[str, str]:
    """«dir=C:/Skynet;pure=1» → {'dir': 'C:/Skynet', 'pure': '1'}."""
    out: dict[str, str] = {}
    for chunk in (endpoint or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        key, _, val = chunk.partition("=")
        out[key.strip()] = val.strip()
    return out


def find_kilo_exe() -> str | None:
    """Свежайший kilo.exe из расширений VS Code (версии сортируются как строки — берём последнюю)."""
    root = Path(os.path.expanduser("~")) / ".vscode" / "extensions"
    if not root.is_dir():
        return None
    cands = sorted(root.glob("kilocode.kilo-code-*/bin/kilo.exe"), key=lambda p: p.parts[-3])
    return str(cands[-1]) if cands else None


def _tool_event(part: dict) -> list:
    """НАША T: [имя, аргументы] из события tool_use — форма part снимается защитно.

    Имя: part.tool / part.name; вход: part.state.input / part.input. Чего не нашли —
    пустая строка / {}, плюс ключи part в «_keys», чтобы по журналу было видно, что
    именно пришло, а не гадать."""
    name = part.get("tool") or part.get("name") or ""
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    args = state.get("input") or part.get("input") or {}
    if not isinstance(args, dict):
        args = {"_raw": str(args)[:500]}
    if not name:
        args = {**args, "_keys": sorted(part.keys())}
    return [name, args]


def parse_events(stdout: str) -> tuple[str, dict[str, int], int, list[list]]:
    """JSONL событий kilo → (текст ответа, токены, число вызовов инструментов).

    Ответом считается ПОСЛЕДНЕЕ событие type=text: у агента промежуточные реплики идут
    раньше финальной, а extract_code берёт первый ```-блок из content — склеив всё подряд,
    мы отдали бы на оценку черновик вместо ответа.
    """
    texts: list[str] = []
    tokens = {"input": 0, "output": 0, "total": 0}
    tools = 0
    journal: list[list] = []  # НАША T: [имя, аргументы] по каждому tool_use
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue  # баннер/логи харнесса — не события
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = ev.get("type")
        part = ev.get("part") or {}
        if kind == "text" and part.get("text"):
            texts.append(part["text"])
        elif kind == "tool_use":
            # верхний уровень события — snake_case («tool_use»), kebab («tool») лежит
            # во вложенном part.type; матч по «tool» давал вечный ноль (смоук 20.08.2026)
            tools += 1
            journal.append(_tool_event(part))
        elif kind == "step_finish":
            tk = part.get("tokens") or {}
            tokens["input"] += int(tk.get("input") or 0)
            tokens["output"] += int(tk.get("output") or 0)
            tokens["total"] += int(tk.get("total") or 0)
    # Последний НЕПУСТОЙ текст: после tool-вызовов модель нередко закрывает ход репликой
    # из одних переводов строки, и буквальное texts[-1] отдаёт на оценку два символа
    # вместо ответа (смоук B12 20.08.2026: tools=3, answer_len=2).
    final = next((t for t in reversed(texts) if t.strip()), "")
    return final, tokens, tools, journal


def _log(record: dict) -> None:
    """Строка журнала на вызов. Молча ничего не делаем, если журнал не включён."""
    if not _LOG:
        return
    try:
        with open(_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + chr(10))
    except OSError:
        pass  # журнал не должен ронять прогон


class KiloCliAdapter(Adapter):
    """Один вызов = один запуск `kilo run` в заданном каталоге (новая сессия каждый раз)."""

    name = "kilo_cli"
    supports_seed = False   # Kilo seed не пробрасывает
    supports_tools = False  # инструменты даёт САМ Kilo (MCP), а не PRISM через tools=[...]

    def __init__(self, endpoint: str, *, timeout: int = 600):
        super().__init__(timeout=timeout)
        self.opts = parse_endpoint(endpoint)
        self.workdir = self.opts.get("dir") or ""
        self.exe = self.opts.get("exe") or find_kilo_exe()
        if self.opts.get("timeout", "").isdigit():
            self.timeout = int(self.opts["timeout"])

    def _argv(self, prompt: str) -> list[str]:
        argv = [self.exe, "run", "--format", "json", "--dir", self.workdir]
        if self.opts.get("pure") == "1":
            argv.append("--pure")
        if self.opts.get("agent"):
            argv += ["--agent", self.opts["agent"]]
        if self.opts.get("model"):
            argv += ["--model", self.opts["model"]]
        return argv + [prompt]

    def chat(
        self,
        model_id: str,
        messages: list[ChatMessage],
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        seed: int | None = None,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
    ) -> LLMResult:
        if not self.exe or not Path(self.exe).exists():
            return LLMResult.failure(f"kilo_cli: не найден kilo.exe ({self.exe!r})")
        if not self.workdir or not Path(self.workdir).is_dir():
            return LLMResult.failure(f"kilo_cli: рабочий каталог не найден ({self.workdir!r})")

        # у CLI один вход — склеиваем system и user (роли теряются, это свойство канала)
        parts = [m.content for m in messages if m.content]
        prompt = "\n\n".join(parts)

        start = time.time()
        try:
            proc = subprocess.run(
                self._argv(prompt),
                cwd=self.workdir,       # Kilo берёт правила из каталога запуска — и cwd, и --dir
                capture_output=True,
                timeout=self.timeout,
                env={**os.environ, "PYTHONUTF8": "1"},
            )
        except subprocess.TimeoutExpired:
            _log({"ok": False, "why": "timeout", "sec": self.timeout, "dir": self.workdir,
                  "prompt_head": prompt[:120]})
            return LLMResult.failure(f"kilo_cli: таймаут {self.timeout} с", time.time() - start)
        except Exception as e:  # noqa: BLE001 — запуск процесса: ошибка, а не падение прогона
            _log({"ok": False, "why": "spawn", "error": str(e), "dir": self.workdir})
            return LLMResult.failure(f"kilo_cli: {e}", time.time() - start)
        elapsed = time.time() - start

        stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
        content, tokens, tool_calls, journal = parse_events(stdout)
        if not content:
            tail = (stderr or stdout)[-300:]
            _log({"ok": False, "why": "empty", "rc": proc.returncode, "sec": round(elapsed, 1),
                  "events": stdout.count(chr(10)), "stderr_tail": stderr[-400:],
                  "stdout_tail": stdout[-400:], "prompt_head": prompt[:120]})
            return LLMResult.failure(f"kilo_cli: пустой ответ (rc={proc.returncode}) {tail}", elapsed)

        _log({"ok": True, "sec": round(elapsed, 1), "rc": proc.returncode, "tools": tool_calls,
              "tokens_in": tokens["input"], "tokens_out": tokens["output"],
              "answer_len": len(content), "prompt_head": prompt[:120]})
        return LLMResult(
            success=True,
            content=content,
            tokens_input=tokens["input"],
            tokens_output=tokens["output"],
            tokens_total=tokens["total"] or (tokens["input"] + tokens["output"]),
            elapsed=elapsed,
            model_used=model_id,
            raw={"workdir": self.workdir, "tool_calls": tool_calls, "returncode": proc.returncode,
                 "tool_journal": journal},
        )
