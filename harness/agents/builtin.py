"""Встроенный агентный цикл призмы — контрольная рука издания `agent` (этап 6).

Модель получает задачу и инструменты навигатора (tools/list как есть, через MetadataProvider) и
сама решает, что смотреть и когда отвечать. Ответ — первое сообщение без вызовов инструментов; в нём
код в формате категории, как в издании core, поэтому оценка не меняется.

Отличие от сбора контекста core (generate/context/loader.py): там модель сначала исследует, а код
пишет ОТДЕЛЬНЫМ вызовом по собранной выжимке; здесь исследование и ответ — один разговор, и результаты
инструментов модель видит целиком, а не через правило «что класть в контекст». Именно это и мерится.

Бюджет исчерпан — модель получает последнее обращение с запретом инструментов (tool_choice=none) и
просьбой ответить: оборвать ход молча значило бы мерить предел, а не испытуемого.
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


class BuiltinLoopAgent(AgentAdapter):
    name = "builtin"

    def submit(self, task: AgentTask) -> None:
        self.task = task
        self.messages = [ChatMessage.system(task.system), ChatMessage.user(task.prompt)]
        self.out = AgentOutcome()

    def wait(self, budget: AgentBudget) -> None:
        setup, out = self.setup, self.out
        provider = setup.tools
        tools = provider.tools() if provider is not None else []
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
                    text = (
                        provider.call(tc.name, args)
                        if provider is not None
                        else (f"ошибка: инструмента {tc.name} нет")
                    )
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
