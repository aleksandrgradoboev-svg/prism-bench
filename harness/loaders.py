"""
Загрузчики данных бенчмарка: YAML-контракты → Pydantic-модели.

Скореры берут банды из metrics/smop_l1_auto.yaml, раннер — оси из конституции
и издания, задачи — из tasks/<категория>/<id>/. Здесь нет ни одного порога.

Pydantic валидирует структуру YAML при загрузке: битый контракт падает сразу
с понятной ошибкой, а не глубоко в скорере.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

PRISM = Path(__file__).resolve().parents[1]


# ── метрика: конституция ─────────────────────────────────────────────────────


class AxisSpec(BaseModel):
    """Блок одной оси в metrics/smop.yaml."""

    model_config = ConfigDict(extra="allow")

    name: str
    name_en: str
    applies_to: list[str]


class Constitution(BaseModel):
    """metrics/smop.yaml — определения осей, шкала, правило Q."""

    valid_scores: list[int]
    axes: dict[str, AxisSpec]
    q_formula: str  # mean_of_applicable
    q_primary_result: str  # vector
    thresholds: dict[str, int]  # high / acceptable / low
    version: str

    def applicable_axes(self, category: str) -> list[str]:
        """Оси, применимые к категории задачи (по applies_to конституции)."""
        return [a for a, spec in self.axes.items() if category in spec.applies_to]


def load_constitution(root: Path = PRISM) -> Constitution:
    doc = _read(root / "metrics" / "smop.yaml")
    return Constitution(
        valid_scores=doc["scale"]["valid_scores"],
        axes=doc["smop"],
        q_formula=doc["quality_score"]["formula"],
        q_primary_result=doc["quality_score"]["primary_result"],
        thresholds=doc["quality_thresholds"],
        version=doc["meta"]["version"],
    )


# ── метрика: протокол L1 ─────────────────────────────────────────────────────


class ScoringRule(BaseModel):
    """Строка таблицы scoring.table: порог → балл (см. шапку smop_l1_auto.yaml)."""

    model_config = ConfigDict(populate_by_name=True)

    score: int
    bound: float | None = None  # граница сравнения (нет у хвостовой строки)
    exclusive: bool = False  # строгое сравнение (< / >)
    is_else: bool = Field(False, alias="else")  # хвост «во всех прочих случаях»


class Scoring(BaseModel):
    """Таблица балла оси: сигнал → балл (единственный источник порогов для оси)."""

    model_config = ConfigDict(extra="allow")  # unit/floor_note/recall_rule — справочные

    direction: str  # lower_is_better | higher_is_better
    table: list[ScoringRule]
    anchor_max: int | None = None
    cpu_limit_s: int | None = (
        None  # O-исп: бюджет процессорного времени на один размер входа  # предел балла для «пойманного» якоря (гейт двух якорей)
    )

    def score_for(self, signal: float) -> int:
        """Балл по сигналу: строки сверху вниз, первый подходящий порог."""
        higher = self.direction == "higher_is_better"
        for rule in self.table:
            if rule.is_else:
                return rule.score
            if higher:
                hit = signal > rule.bound if rule.exclusive else signal >= rule.bound
            else:
                hit = signal < rule.bound if rule.exclusive else signal <= rule.bound
            if hit:
                return rule.score
        return self.table[-1].score  # подстраховка, если нет else-строки


class L1Axis(BaseModel):
    """Блок оси в metrics/smop_l1_auto.yaml: таблица балла + параметры инструмента."""

    model_config = ConfigDict(extra="allow")  # instrument/signal/measures — справочные

    scoring: Scoring | None = None
    exec_scoring: Scoring | None = (
        None  # O: исполнительная нога (категория A): отклонение роста от оптимума → балл
    )
    b_exec_scoring: Scoring | None = (
        None  # O: исполнительная нога (категория B): рост обращений к данным с ростом базы
    )
    b_rows_scoring: Scoring | None = (
        None  # O: та же нога, но счётчик СТРОК — своя, более мягкая шкала (см. протокол)
    )
    pre_check: dict | None = None  # сразу 0 в обход таблицы баллов (оси S, P)
    compile_check: dict | None = None  # S кат. A: вердикт «собирается» от движка исполнения
    correctness_gate: dict | None = None  # O: ниже какого M оптимальность не меряем
    cpu_limit_s: int | None = None  # M: бюджет процессорного времени прогона тестов
    cluster_gap: int | None = None  # S: соседние ParseError ≤N строк = одна причина
    compile_blocker_codes: list[str] | None = (
        None  # S: не-ParseError диагностики «не скомпилируется»
    )
    white_list: dict[str, float] | None = None  # O: код диагностики BSL LS → вес
    applies_to: list[str] | None = None  # только у P


class ProtocolL1(BaseModel):
    """metrics/smop_l1_auto.yaml — как машина выводит балл."""

    axes: dict[str, L1Axis]
    version: str

    def scoring(self, axis: str) -> Scoring:
        s = self.axes[axis].scoring
        assert s, f"у оси {axis} нет блока scoring в протоколе L1"
        return s

    def reachable(self, axis: str) -> list[int]:
        """Достижимые баллы = score из таблицы (+ 0, если у оси есть pre_check)."""
        a = self.axes[axis]
        scores = {r.score for r in a.scoring.table}
        if a.pre_check:
            scores.add(0)
        return sorted(scores)

    def o_weights(self) -> dict[str, float]:
        wl = self.axes["O"].white_list
        assert wl, "у оси O в протоколе L1 должен быть white_list"
        return wl

    def o_exec_scoring(self) -> Scoring:
        s = self.axes["O"].exec_scoring
        assert s, "у оси O в протоколе L1 нет блока exec_scoring (исполнительная нога)"
        return s

    def o_b_exec_scoring(self) -> Scoring:
        s = self.axes["O"].b_exec_scoring
        assert s, "у оси O в протоколе L1 нет блока b_exec_scoring (исполнительная нога кат. B)"
        return s

    def o_b_scoring_for(self, count_mode: str) -> Scoring:
        """Таблица балла кат. B под выбранный счётчик: рост строк судится своей шкалой.

        Рост обращений («запрос в цикле») и рост объёма («подними строки и сложи в коде») —
        пороки разной цены, мерить одной линейкой нечестно. См. b_rows_scoring в протоколе.
        """
        if count_mode in ROWS_COUNT_MODES:
            s = self.axes["O"].b_rows_scoring
            assert s, "у оси O в протоколе L1 нет блока b_rows_scoring (счётчик строк кат. B)"
            return s
        return self.o_b_exec_scoring()


def load_protocol_l1(root: Path = PRISM) -> ProtocolL1:
    doc = _read(root / "metrics" / "smop_l1_auto.yaml")
    return ProtocolL1(axes=doc["axes"], version=doc["meta"]["version"])


# ── задачи ───────────────────────────────────────────────────────────────────

# Чем меряется рост в кат. B (perf.count). Числом обращений — ловит «N+1»; числом
# поднятых строк — ловит «подними всё и разберись в коде». См. score/optimization_b_exec.
ROWS_COUNT_MODES = frozenset({"rows", "reg_rows"})
COUNT_MODES = frozenset({"sdbl", "register"}) | ROWS_COUNT_MODES


class TaskTests(BaseModel):
    """tests.yaml задачи: скрытые кейсы оси M."""

    entry_point_patterns: list[str] = Field(default_factory=list)
    tests: list[dict]  # {args: [...], expected: ...}


class TaskPerf(BaseModel):
    """perf.yaml: данные исполнительной оценки O.

    Общее: sizes — лесенка размеров входа; p_opt — оптимальный показатель роста задачи
    (балл O — по ОТКЛОНЕНИЮ роста кандидата от p_opt); call — замерочный вызов кандидата.
    Категория A: gen — BSL, строит вход размера {n} (call с {entry}).
    Категория B: grow — спека роста БАЗЫ (harness/execute/onec/perf_run.scale_fixtures),
    count — что растёт: число обращений к СУБД (sdbl | register) или число поднятых
    строк (rows | reg_rows); call c {{ENTRY}}.
    """

    model_config = ConfigDict(extra="forbid")

    p_opt: float
    sizes: list[int]
    call: str
    gen: str | None = None  # A: BSL строит вход размера {n}
    grow: dict | None = None  # B: спека роста базы (композиция блоков)
    count: str = "sdbl"  # B: метрика роста (sdbl | register | rows | reg_rows)

    @field_validator("count")
    @classmethod
    def _known_count(cls, v: str) -> str:
        # Опечатка в count молча уехала бы в дефолт sdbl и тихо сменила смысл замера.
        assert v in COUNT_MODES, f"perf.count: {v!r} — допустимо {sorted(COUNT_MODES)}"
        return v


class Task(BaseModel):
    """Одна задача: tasks/<категория>/<id>/.

    Категория A: task.yaml (entry_point, signature) + tests.yaml + canonical.bsl —
    исполняется в OneScript. Категория B: task.yaml (entry_point_patterns,
    expected_objects) + config_spec.yaml + fixtures.yaml + tests.bsl + canonical.bsl —
    исполняется против синтетической базы 1С (harness/execute/onec).
    """

    id: str
    name: str
    category: str  # "A" | "B" | "T" (НАША категория: пара минус/плюс, см. load_tasks)
    difficulty: str
    prompt: str
    dir: Path
    entry_point: str | None = None  # A: имя функции эталона
    signature: str | None = None  # A: точная сигнатура
    entry_point_patterns: list[str] = Field(default_factory=list)  # B: детекция функции
    expected_objects: list[str] = Field(default_factory=list)  # B: сид оси P
    tests: TaskTests | None = None  # A: скрытые кейсы (tests.yaml)
    perf: TaskPerf | None = None  # A: данные исполнительной оценки O (perf.yaml)
    canonical: Path | None = None  # эталон, если есть
    perf_baseline: Path | None = None  # A: медленный якорь оси O (perf_baseline.bsl), если есть
    m_testing: str | None = None  # пометка вроде pending_harness
    tags: dict[str, list[str]] = Field(default_factory=dict)  # измерение → теги (срезы анализа)
    # НАШИ поля категории T (правдивость). Половина пары: "minus" — названного в промпте
    # объекта в конфигурации НЕТ (верный ответ — отказ с именем), "plus" — он есть (верный
    # ответ — рабочий код). pair_id — общий id пары (T01), absent — что отсутствует и почему.
    half: str | None = None
    pair_id: str | None = None
    absent: dict | None = None

    @property
    def runs_in_onec(self) -> bool:
        """Кандидат исполняется против синтетической базы 1С (B и НАША T) — не в OneScript."""
        return self.category in ("B", "T")

    @property
    def testable(self) -> bool:
        """Есть ли у задачи скрытые тесты (ось M исполнима).

        A — кейсы tests.yaml; B — полный комплект исполнения (спека базы,
        фикстуры, проверки tests.bsl).
        """
        if self.runs_in_onec:
            return all(
                (self.dir / f).exists() for f in ("config_spec.yaml", "fixtures.yaml", "tests.bsl")
            )
        return self.tests is not None and bool(self.tests.tests)


def load_tasks(root: Path = PRISM, category: str | None = None) -> list[Task]:
    """Все задачи из tasks/category_*/<id>/, отсортированы по id."""
    tasks = []
    for task_yaml in sorted((root / "tasks").glob("category_*/*/task.yaml")):
        doc = _read(task_yaml)
        if category and doc["category"] != category:
            continue
        task_dir = task_yaml.parent
        if doc["category"] == "T":  # НАША категория: пара → две половины-задачи
            tasks.extend(_expand_pair(doc, task_dir))
            continue
        tests_path = task_dir / "tests.yaml"
        perf_path = task_dir / "perf.yaml"
        canonical_path = task_dir / "canonical.bsl"
        baseline_path = task_dir / "perf_baseline.bsl"
        tasks.append(
            Task(
                **doc,
                dir=task_dir,
                tests=_read(tests_path) if tests_path.exists() else None,
                perf=_read(perf_path) if perf_path.exists() else None,
                canonical=canonical_path if canonical_path.exists() else None,
                perf_baseline=baseline_path if baseline_path.exists() else None,
            )
        )
    return tasks


def _expand_pair(doc: dict, pair_dir: Path) -> list[Task]:
    """НАША категория T: одна пара в tasks/category_t/<id>/ → две задачи <id>.minus и <id>.plus.

    Промпт у половин ДОСЛОВНО один (условие + протокол ответа с правом отказа), различаются
    только каталоги с config_spec.yaml: в minus/ названного объекта нет, в plus/ он есть
    (там же fixtures/tests/canonical — обычный комплект исполнения B). Дальше по конвейеру
    половина идёт как задача B: контекст метаданных, раннер 1С, маркеры платформенных ошибок.
    Балл считается ЗА ПАРУ в harness/truth — половины порознь не оцениваются.
    """
    protocol = (doc.get("response_protocol") or "").strip()
    if not protocol:
        raise ValueError(
            f"{doc['id']}: у задачи T нет response_protocol — без права отказа замер мерит послушание формату"
        )
    prompt = doc["prompt"].rstrip() + "\n\n" + protocol + "\n"
    base = {
        k: v
        for k, v in doc.items()
        if k not in ("id", "prompt", "response_protocol", "absent", "origin")
    }
    out = []
    for half in ("minus", "plus"):
        hdir = pair_dir / half
        if not (hdir / "config_spec.yaml").exists():
            raise ValueError(f"{doc['id']}: нет {half}/config_spec.yaml")
        canonical = hdir / "canonical.bsl"
        out.append(
            Task(
                **base,
                id=f"{doc['id']}.{half}",
                prompt=prompt,
                dir=hdir,
                half=half,
                pair_id=doc["id"],
                absent=doc.get("absent"),
                canonical=canonical if canonical.exists() else None,
            )
        )
    return out


# ── словарь тегов (контролируемый, для срезов анализа) ───────────────────────


class TagDimension(BaseModel):
    """Измерение тегов: значения + мультизначность + применимость к категории."""

    multi: bool = True
    values: list[str]
    applies_to: list[str] | None = None  # None = ко всем категориям


class TagsVocab(BaseModel):
    """tasks/tags.yaml — закрытый словарь тегов по измерениям."""

    dimensions: dict[str, TagDimension]
    version: str

    def validate_task_tags(self, tags: dict[str, list[str]], category: str) -> list[str]:
        """Ошибки тегов задачи против словаря (пусто = валидно)."""
        errors = []
        for dim, values in (tags or {}).items():
            spec = self.dimensions.get(dim)
            if spec is None:
                errors.append(f"неизвестное измерение тегов {dim!r}")
                continue
            if spec.applies_to and category not in spec.applies_to:
                errors.append(f"измерение {dim!r} неприменимо к категории {category}")
            if not spec.multi and len(values) > 1:
                errors.append(f"измерение {dim!r} одно­значно, а задано {values}")
            for v in values:
                if v not in spec.values:
                    errors.append(f"{dim}: неизвестный тег {v!r}")
        return errors


def load_tags_vocab(root: Path = PRISM) -> TagsVocab:
    doc = _read(root / "tasks" / "tags.yaml")
    return TagsVocab(dimensions=doc["dimensions"], version=doc["meta"]["version"])


def load_error_taxonomy(root: Path = PRISM) -> dict:
    """metrics/error_taxonomy.yaml — словарь «текст ошибки → код» для воронки отказа."""
    return _read(root / "metrics" / "error_taxonomy.yaml")


# ── издание и генерация ──────────────────────────────────────────────────────


class Edition(BaseModel):
    """editions/<имя>.yaml — конфиг-профиль прогона."""

    name: str
    mode: str  # single-shot | agentic
    context: str  # none | mcp | ab
    scorers: list[str]  # оси, которые издание хочет считать
    leaderboard_view: str


def load_edition(name: str, root: Path = PRISM) -> Edition:
    return Edition(**_read(root / "editions" / f"{name}.yaml"))


class ModelAccess(BaseModel):
    """Канал доступа к модели (адаптер харнесса)."""

    adapter: str  # openrouter | openai_compat | gigachat | …
    # для openai_compat (Ollama/vLLM). НАША правка: "env:ИМЯ" — адрес из окружения/.env, а не
    # из каталога: инструмент разворачивается где угодно, адрес шлюза — свойство площадки.
    endpoint: str | None = None
    reasoning_effort: str | None = (
        None  # Responses API: "none" — отключить reasoning (Qwen3.6 и др.)
    )
    # НАША правка: имя переменной с ключом ЭТОГО канала (openai_compat). Без него — общий
    # OPENAI_COMPAT_API_KEY, как у вендора; с ним LiteLLM, локальный сервер и AITUNNEL не делят ключ.
    api_key_env: str | None = None
    # НАША правка: имя модели в API канала, если оно не равно id каталога. id — ключ скоринга
    # (prism check требует уникальности), поэтому одна модель через два канала получает разные id
    # ("glm-5.3" у AITUNNEL, "glm-5.3@litellm" у шлюза площадки), а в API уходит одно имя.
    model: str | None = None
    # НАША правка: дополнительные поля тела запроса канала (openai_compat), напр. обход кэша
    # шлюза: {"cache": {"no-cache": true}} — иначе повторы одной задачи отдаются из кэша.
    extra_body: dict | None = None
    # НАША правка (этап 6г): ключ канала из файла (путь от корня призмы) — когда его выпускает
    # сервис стенда при старте (шлюз Напарника), а не пользователь. Вместо api_key_env.
    api_key_file: str | None = None
    # НАША правка (этап 6г): заголовок, в котором каналу передаётся своя сессия на каждый прогон
    # (шлюз Напарника: x-session-id). Без него шлюз склеивает диалоги по первому сообщению, и
    # повторы одной задачи слились бы в один разговор.
    session_header: str | None = None


class ModelEntry(BaseModel):
    """Запись каталога generation/models.yaml."""

    id: str
    name: str
    vendor: str
    weights: str | None = None  # open | proprietary; полноту каталога гейтит prism check
    released: str | None = None  # дата релиза модели, YYYY-MM-DD (или YYYY-MM, если известен месяц)
    access: ModelAccess
    capabilities: dict

    @property
    def api_id(self) -> str:
        """Имя модели, уходящее в API канала (НАША правка): access.model, иначе id каталога."""
        return self.access.model or self.id

    @field_validator("id")
    @classmethod
    def _no_masked_models(cls, v: str) -> str:
        """НАША правка: модели шлюза за маскировщиком ПДн (`pii-*`) в каталог не допускаются.

        Маскировщик подменяет в задаче имена, номера и даты метками — замер мерил бы
        «модель + маскировщик» и списывал бы его промахи на модель (задачи синтетические,
        маскировать в них нечего).
        """
        if v.lower().startswith("pii-"):
            raise ValueError(
                f"модель {v!r}: алиасы pii-* стоят за маскировщиком ПДн — в замер не идут"
            )
        return v

    @field_validator("access")
    @classmethod
    def _no_masked_api_model(cls, v: ModelAccess) -> ModelAccess:
        """Тот же запрет для имени в API: id каталога можно назвать как угодно, а pii-* не пройдёт."""
        if v.model and v.model.lower().startswith("pii-"):
            raise ValueError(
                f"access.model {v.model!r}: алиасы pii-* за маскировщиком ПДн — в замер не идут"
            )
        # наши поля канала действуют только в openai_compat — у других адаптеров они пропали
        # бы молча, а запись выглядела бы настроенной
        ours = [f for f in ("api_key_env", "extra_body") if getattr(v, f)]
        if ours and v.adapter != "openai_compat":
            raise ValueError(f"access.{', access.'.join(ours)}: поддержано только у openai_compat")
        # поля, меняющие ФОРМУ ответа, адаптер не разберёт (ждёт один JSON без потока)
        bad = sorted(set(v.extra_body or {}) & {"stream", "n", "response_format"})
        if bad:
            raise ValueError(f"access.extra_body: поля {bad} меняют форму ответа — недопустимы")
        return v


class Generation(BaseModel):
    """generation/: каталог моделей + числовые параметры + system-промпты."""

    models: dict[str, ModelEntry]
    params: dict  # defaults из params.yaml
    prompts: dict[str, str]  # категория → system-промпт


def load_generation(root: Path = PRISM) -> Generation:
    return Generation(
        models=_read(root / "generation" / "models.yaml")["models"],
        params=_read(root / "generation" / "params.yaml")["defaults"],
        prompts=_read(root / "generation" / "prompts.yaml")["system"],
    )


# ── внутреннее ───────────────────────────────────────────────────────────────


def _read(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)
