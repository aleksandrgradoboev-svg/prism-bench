"""Встроенный агентный цикл призмы — контрольная рука издания `agent` (этап 6).

Модель получает задачу и инструменты навигатора (tools/list как есть, через MetadataProvider) и
сама решает, что смотреть и когда отвечать. Ответ — первое сообщение без вызовов инструментов; в нём
код в формате категории, как в издании core, поэтому оценка не меняется.

Отличие от сбора контекста core (generate/context/loader.py): там модель сначала исследует, а код
пишет ОТДЕЛЬНЫМ вызовом по собранной выжимке; здесь исследование и ответ — один разговор, и результаты
инструментов модель видит целиком, а не через правило «что класть в контекст». Именно это и мерится.

Бюджет исчерпан — модель получает последнее обращение с запретом инструментов (tool_choice=none) и
просьбой ответить: оборвать ход молча значило бы мерить предел, а не испытуемого.

Слой скиллов манифеста (этап 7б, решение 03.12.2026 «без оболочки») доставляется так, как скиллы видит
Claude Code: имена и описания — в системном промпте, текст — по запросу инструментом `skill(name[, file])`.
ОБОЛОЧКИ НЕТ: скрипты скиллов здесь не исполняются, `file` читает только файлы внутри каталога скилла. Это
свойство контрольной руки, а не недоделка: оболочка сделала бы её другим агентом. Скиллы с
`disable-model-invocation: true` модели не показываются и инструментом не выдаются (так у Claude Code, для
которого они написаны). Вызов `skill` — обычный вызов инструмента: идёт в журнал и в бюджет вызовов.
"""

from __future__ import annotations

import json
import time

from harness.generate.types import ChatMessage

from .base import AgentAdapter, AgentBudget, AgentOutcome, AgentTask

FINAL_NUDGE = (
    "Бюджет обращений к инструментам исчерпан. Инструменты больше недоступны — дай итоговый ответ "
    "в требуемом формате по тому, что уже известно."
)
TOOL_BUDGET_OUT = "вызов не выполнен: бюджет вызовов инструментов исчерпан"
SKILL_TOOL = "skill"
SKILLS_HEADER = (
    "Доступны скиллы — инструкции для типовых задач. Если скилл подходит к задаче, прочитай его "
    f"инструментом `{SKILL_TOOL}` (name — имя скилла; file — другой файл внутри скилла, по умолчанию "
    "SKILL.md). Выполнять команды и скрипты нельзя: оболочки нет."
)


def skill_tool() -> dict:
    return {
        "type": "function",
        "function": {
            "name": SKILL_TOOL,
            "description": "Прочитать скилл: SKILL.md или другой файл внутри каталога скилла.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "имя скилла из списка"},
                    "file": {
                        "type": "string",
                        "description": "путь внутри скилла; по умолчанию SKILL.md",
                    },
                },
                "required": ["name"],
            },
        },
    }


class BuiltinLoopAgent(AgentAdapter):
    name = "builtin"
    accepts_manifest_tools = True

    def submit(self, task: AgentTask) -> None:
        self.task = task
        self.skills = []
        system = task.system
        if self.setup.skills is not None:
            from harness.skills import catalog

            self.skills = [s for s in catalog(self.setup.skills) if not s["hidden"]]
            lines = [f"- {s['name']}: {s['description']}" for s in self.skills]
            system = "\n\n".join(p for p in (system, SKILLS_HEADER + "\n" + "\n".join(lines)) if p)
        self.messages = [ChatMessage.system(system), ChatMessage.user(task.prompt)]
        self.out = AgentOutcome()

    def _call_skill(self, args: dict) -> str:
        from harness.skills import read_skill_file

        name = str(args.get("name") or "")
        if name not in {s["name"] for s in self.skills}:
            return f"ошибка: скилла {name!r} нет в списке"
        try:
            return read_skill_file(self.setup.skills, name, str(args.get("file") or "SKILL.md"))
        except ValueError as e:
            return f"ошибка: {e}"

    def wait(self, budget: AgentBudget) -> None:
        setup, out = self.setup, self.out
        provider = setup.tools
        tools = provider.tools() if provider is not None else []
        if self.skills:
            if any((t.get("function") or {}).get("name") == SKILL_TOOL for t in tools):
                raise RuntimeError(
                    f"инструмент {SKILL_TOOL!r} уже есть у навигатора — скиллы не доставить"
                )
            tools = [*tools, skill_tool()]
        max_chars = int(setup.config.get("max_tool_result_chars") or 0)
        # провайдер один на пару (все прогоны) — сбои считаем приращением за ЭТОТ ход
        failures0 = getattr(provider, "failures", 0) if provider is not None else 0
        start = time.monotonic()
        stop = ""
        while True:
            elapsed = time.monotonic() - start
            if not stop:
                if budget.max_turns and out.turns + 1 >= budget.max_turns:
                    stop = "budget:turns"
                elif budget.max_tool_calls and out.tool_calls >= budget.max_tool_calls:
                    stop = "budget:tool_calls"
                elif budget.wall_s and elapsed >= budget.wall_s:
                    stop = "budget:wall"
                if stop and tools and out.tool_calls:
                    self.messages.append(ChatMessage.user(FINAL_NUDGE))
            final = bool(stop)
            res = setup.chat(
                self.messages,
                tools=tools or None,
                tool_choice="none" if final else "auto",
                seed=self.task.seed,
                temperature=self.task.temperature,
                max_tokens=budget.max_tokens,
            )
            out.turns += 1
            out.tokens_input += res.tokens_input
            out.tokens_output += res.tokens_output
            out.tokens_reasoning += res.tokens_reasoning
            out.tokens_cached += res.tokens_cached
            out.answered_by = res.model_used or out.answered_by
            out.finish_reason = res.finish_reason
            if not res.success:  # провайдер не ответил и после повторов — сбой стенда
                out.invalid, out.stopped_by, out.error = True, "error", res.error
                break
            if final or not res.tool_calls:
                out.answer = res.content or ""
                out.stopped_by = stop or "answer"
                break
            self.messages.append(
                ChatMessage.assistant(res.content or "", tool_calls=res.tool_calls)
            )
            for tc in res.tool_calls:  # ответ нужен на КАЖДЫЙ вызов, иначе протокол сломан
                args = _parse_args(tc.arguments_raw)
                if budget.max_tool_calls and out.tool_calls >= budget.max_tool_calls:
                    text = TOOL_BUDGET_OUT
                else:
                    out.tool_calls += 1
                    out.journal.append([tc.name, args])
                    if tc.name == SKILL_TOOL and self.skills:
                        text = self._call_skill(args)
                    elif provider is not None:
                        text = provider.call(tc.name, args)
                    else:
                        text = f"ошибка: инструмента {tc.name} нет"
                    if max_chars and len(text) > max_chars:
                        text = text[:max_chars] + f"\n… [обрезано: {len(text)} знаков]"
                self.messages.append(
                    ChatMessage.tool_response(text, tool_call_id=tc.id, name=tc.name)
                )
        out.elapsed = round(time.monotonic() - start, 3)
        failures = (getattr(provider, "failures", 0) if provider is not None else 0) - failures0
        if failures and not out.invalid:  # транспорт навигатора падал — сбой стенда, не ответ
            out.invalid = True
            out.error = f"навигатор: сбоев транспорта {failures}"

    def collect(self) -> AgentOutcome:
        return self.out


def _parse_args(raw: str) -> dict:
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}
