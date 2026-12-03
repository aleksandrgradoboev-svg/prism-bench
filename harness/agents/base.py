"""Контракт адаптера агента (НАША доработка, этап 6 — издание `agent`).

Испытуемый «агент» — то, что получает задачу и само решает, когда звать инструменты и когда отвечать.
Харнесс не знает, как агент устроен внутри (свой цикл призмы, CLI-подпроцесс, HTTP-сервер): он ведёт
его по семи шагам, и только по ним. Шаги взяты из бенчмарка Мосметро, где этим же способом гонялись
два несхожих продукта:

  prepare   собрать родной конфиг агента из манифеста (модель, навигатор, правила)
  start     поднять изолированное окружение (свои HOME/APPDATA/TEMP, если агент — процесс)
  submit    отдать задачу в рамке промпта
  interact  ответить на вопрос агента по политике — НЕ отказом: отказ останавливает ход
  wait      ждать завершения в пределах бюджета (ходы, вызовы инструментов, время)
  collect   итог: текст ответа, изменённые файлы, журнал вызовов, токены
  teardown  погасить и вычистить следы — всегда, даже после сбоя

Порядок исполняет run_agent(), а не адаптер: так «забыл teardown» или «collect до wait» в адаптере
невозможны по построению.

Поле invalid — сбой СТЕНДА или ПРОВАЙДЕРА (429 после повторов, обрыв, отказ навигатора, исключение
адаптера), а не плохой ответ агента. Такой прогон в баллы не идёт и ставится на перезапуск — правило,
исполняемое механически, а не на глаз (бенчмарк Мосметро). Исчерпанный бюджет — НЕ invalid: это
поведение испытуемого, и оно оценивается как есть.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# политики ответа на вопрос агента (interact)
NO_ANSWER = (
    "Ответа на вопрос нет: уточнить условие не у кого. Реши задачу сам по условию и метаданным "
    "конфигурации."
)


class AgentBudget(BaseModel):
    """Пределы одного хода агента. Ноль — предела нет."""

    max_turns: int = 12  # обращений к модели (включая финальное)
    max_tool_calls: int = 24
    wall_s: float = 600.0
    max_tokens: int = 4096  # потолок ВЫХОДА одного обращения (из params.yaml)


class AgentTask(BaseModel):
    """Задача в рамке промпта: что агент получает на submit."""

    id: str
    category: str
    prompt: str  # условие задачи (tasks/<id>/task.yaml)
    system: str = ""  # рамка: системный промпт категории + надстройка агента
    seed: int | None = None
    temperature: float = 0.0


class AgentSetup(BaseModel):
    """Что харнесс даёт агенту на prepare: модель, инструменты, конфиг агента из реестра."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    config: dict = Field(default_factory=dict)  # agents/<имя>.yaml целиком
    model_key: str = ""
    model_api_id: str = ""
    # Обращение к модели харнесса (адаптер канала + повторы при транзиентных сбоях). Нужен агентам,
    # которые ходят в модель через призму (встроенный цикл); CLI/HTTP-агенты ходят сами — по entry.
    chat: Callable[..., Any] | None = None
    model_entry: Any = None  # loaders.ModelEntry — адрес канала для агентов со своим клиентом
    # Инструменты навигатора (MetadataProvider) — для агентов, исполняющих их через призму;
    # агент со своим MCP-клиентом берёт адрес из navigator.
    tools: Any = None
    navigator: dict | None = None
    work_dir: str = ""
    # Этап 7б: слой скиллов манифеста (harness.skills.Materialized) — доставляет адаптер родным механизмом
    # агента; None — слоя нет (свои скиллы агента при этом остаются: они часть агента)
    skills: Any = None


class AgentOutcome(BaseModel):
    """Итог хода агента — то, что возвращает collect."""

    answer: str = ""
    files: dict[str, str] = Field(default_factory=dict)  # изменённые файлы: путь → содержимое
    journal: list[list] = Field(default_factory=list)  # [имя инструмента, аргументы]
    turns: int = 0
    tool_calls: int = 0
    tokens_input: int = 0
    tokens_output: int = 0
    tokens_reasoning: int = 0
    tokens_cached: int = 0
    elapsed: float = 0.0
    answered_by: str = ""
    finish_reason: str = ""
    stopped_by: str = ""  # answer | budget:turns | budget:tool_calls | budget:wall | error
    invalid: bool = False
    error: str | None = None


class AgentAdapter(ABC):
    """Адаптер агента: семь шагов контракта. Ведёт их run_agent()."""

    name: str = "agent"
    # Этап 8а: что харнесс спрашивает у адаптера вместо проверки его вида по имени.
    # Дополнительные MCP-сервисы манифеста (tools) харнесс подаёт только агенту, который исполняет
    # инструменты через призму; агент со своим MCP-клиентом берёт их из СВОЕГО конфига, и молча
    # прогнать его без заказанного сервиса значило бы мерить не того испытуемого.
    accepts_manifest_tools: bool = False

    @classmethod
    def identity(cls, cfg: dict) -> dict:
        """Что агент сообщает о себе для отпечатка (версия сервера, свои скиллы). Опрос идёт до прогона:
        неподнятый сервер роняет эксперимент сразу, а не тихо на каждой паре. Агенту в процессе
        харнесса сообщать нечего."""
        return {}

    def __init__(self) -> None:
        self.setup: AgentSetup | None = None
        self.interact_policy = NO_ANSWER

    def prepare(self, setup: AgentSetup) -> None:
        self.setup = setup
        policy = (setup.config.get("interact") or {}).get("answer")
        if policy:
            self.interact_policy = policy

    def start(self) -> None:  # noqa: B027 — у агента без процесса окружения нет
        """Поднять окружение. Агенту в процессе харнесса поднимать нечего."""

    @abstractmethod
    def submit(self, task: AgentTask) -> None: ...

    def interact(self, question: str) -> str:
        """Ответ на вопрос агента — по политике реестра (по умолчанию «ответа нет, решай сам»)."""
        return self.interact_policy

    @abstractmethod
    def wait(self, budget: AgentBudget) -> None: ...

    @abstractmethod
    def collect(self) -> AgentOutcome: ...

    def teardown(self) -> None:  # noqa: B027
        """Погасить и вычистить следы. Агенту в процессе харнесса вычищать нечего."""


def run_agent(
    agent: AgentAdapter, setup: AgentSetup, task: AgentTask, budget: AgentBudget
) -> AgentOutcome:
    """Провести агента по контракту. Исключение адаптера — сбой стенда (invalid), не падение прогона."""
    try:
        agent.prepare(setup)
        agent.start()
        agent.submit(task)
        agent.wait(budget)
        return agent.collect()
    except Exception as e:  # noqa: BLE001 — сбой адаптера: прогон в баллы не идёт, resume повторит
        return AgentOutcome(invalid=True, stopped_by="error", error=f"{agent.name}: {e}")
    finally:
        try:
            agent.teardown()
        except Exception:  # noqa: BLE001,S110 — следы teardown не должны перекрыть итог
            pass
