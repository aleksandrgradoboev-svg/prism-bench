"""Оркестратор генерации: издание × модели → код кандидатов → results/experiment_*.json.

Поток на пару (задача, модель):
  кат. B — агент собирает контекст метаданных (AgenticContextLoader над синтетическим
           спеком) → контекст дописывается к системному промпту;
  N прогонов с seed (по capabilities модели) → хеш ответа → анализ детерминизма;
  сборка ExperimentResult в схеме скорера → запись JSON.

Операционная надёжность (слой поверх метрики, на баллы не влияет):
  • чекпойнт на пару — каждый готовый TaskResult сразу пишется в <exp>.parts/, финал
    собирается из частей. Падение на 60/100 → готовое не потеряно;
  • resume — повторный запуск с тем же именем дозапускает только недостающие/упавшие пары;
  • ретрай — транзиентный сбой сети повторяется с бэкоффом (retry.with_retry);
  • параллелизм — независимые пары идут пулом потоков (I/O-bound), кап на провайдера;
  • бюджет — живой счётчик стоимости с мягким капом (--max-cost) и предполётной оценкой.

Адаптеры инъектируются (adapter_factory) — в тестах подставляется сценарный адаптер,
поэтому весь конвейер проверяется офлайн, без сети и ключей. Реальный прогон —
adapter_factory по умолчанию (registry.build_adapter), нужны ключи в окружении.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

import yaml
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

from harness.loaders import PRISM, ModelEntry, Task, load_edition, load_generation, load_tasks
from harness.report.portable import task_prompt_sha256
from harness.ui import console

from .adapters.base import Adapter
from .budget import CostMeter, estimate_cost
from .context import AgenticContextLoader, ContextResult, SpecMetadataProvider
from .hashing import compare_hashes, compute_hash
from .pricing import PriceTable, load_pricing
from .results import DeterminismResult, ExperimentResult, RunResult, TaskResult
from .retry import with_retry
from .types import ChatMessage

AdapterFactory = Callable[[str, ModelEntry], Adapter]


def _default_factory(model_key: str, entry: ModelEntry) -> Adapter:
    from .adapters.registry import build_adapter

    return build_adapter(
        entry.access.adapter,
        endpoint=entry.access.endpoint,
        reasoning_effort=entry.access.reasoning_effort,
        api_key_env=entry.access.api_key_env,  # НАША правка: свой ключ канала
        extra_body=entry.access.extra_body,  # НАША правка: поля запроса канала
    )


class GenerationRunner:
    """Прогон генерации по конфигу prism (generation/* + tasks/)."""

    def __init__(
        self,
        adapter_factory: AdapterFactory = _default_factory,
        results_dir: Path | None = None,
        distractors: dict | None = None,
        concurrency: int | None = None,
        max_cost: float | None = None,
        retries: int = 3,
        retry_base_delay: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        verbose: bool = False,
        pricing: PriceTable | None = None,
        models: dict | None = None,
        params: dict | None = None,
        navigator: str | None = None,
        agent: str | None = None,
        tools: list[str] | None = None,
    ):
        from harness.navigators import registry as nav_registry

        # НАША правка (этап 3): навигатор метаданных для B/T — navigators/<имя>.yaml
        self.navigator = nav_registry.load(navigator or nav_registry.DEFAULT)
        self.agent_name = agent  # НАШЕ (этап 6): агент издания agent — agents/<имя>.yaml
        self.agent_cfg: dict | None = None
        # НАШЕ (этап 6б): дополнительные MCP-сервисы испытуемого (run_code и т.п.) — navigators/<имя>.yaml
        self.extra_tools = [nav_registry.load(n) for n in (tools or [])]
        self.adapter_factory = adapter_factory
        self.results_dir = results_dir or (PRISM / "results")
        self.distractors = (
            distractors  # {n_registers,...} | None — добавить шумовые объекты в схему
        )
        self.max_cost = max_cost
        self.retries = retries
        self.retry_base_delay = retry_base_delay
        self._sleep = sleep
        self.verbose = verbose
        self.pricing = pricing or load_pricing()
        gen = load_generation()  # каталог/параметры можно переопределить (тесты)
        self.models = models if models is not None else gen.models
        self.params = params if params is not None else gen.params
        self.prompts = gen.prompts  # {категория: system-текст}
        self.concurrency = concurrency or int(self.params.get("concurrency", 4))
        # лимиты параллелизма на канал доступа (GigaChat/Yandex строже облака)
        self._provider_limits: dict[str, int] = dict(self.params.get("provider_concurrency", {}))
        self._sems: dict[str, threading.Semaphore] = {
            name: threading.Semaphore(n) for name, n in self._provider_limits.items()
        }
        self._warned_prices: set[str] = set()
        self._lock = threading.Lock()
        self._progress_sink: Progress | None = (
            None  # живой прогресс-бар (терминал) — сток _progress
        )

    # ── публичный API ────────────────────────────────────────────────────────
    def run_experiment(
        self,
        category: str,
        model_keys: list[str] | None = None,
        task_ids: list[str] | None = None,
        edition_name: str = "core",
        write: bool = True,
        resume: str | None = None,
        manifest=None,  # НАШЕ (этап 5): subject.Manifest из --subject; без него — неявный
    ) -> ExperimentResult:
        edition = load_edition(edition_name)
        if edition.mode not in ("single-shot", "agent"):  # НАШЕ (этап 6): agent — ход агента
            raise NotImplementedError(
                f"издание {edition_name}: mode={edition.mode!r} не реализован "
                f"(поддержаны single-shot, agent)"
            )
        tasks = [t for t in load_tasks(category=category) if task_ids is None or t.id in task_ids]
        keys = [k for k in (model_keys or list(self.models)) if k in self.models]
        agent_name = self.agent_name or (manifest.agent if manifest is not None else None)
        self.agent_cfg = None  # от прошлого эксперимента этого раннера агент не наследуется
        self.skills = None  # этап 7: раскладывается в _identify_subjects; тоже не наследуется
        if manifest is not None and manifest.skills is not None:
            from harness.skills import check_skills_delivery

            check_skills_delivery(edition.mode, agent_name or "builtin")
        if edition.mode == "agent":
            from harness.agents import registry as agent_registry

            self.agent_cfg = agent_registry.load(agent_name or "builtin")
            if (
                self.extra_tools
                and not agent_registry.adapter_class(self.agent_cfg).accepts_manifest_tools
            ):
                # MCP агента со своим сервером задаёт ЕГО конфиг (Бисмарк — mcp.json сервиса); молча
                # прогнать без заказанного сервиса значило бы мерить не того испытуемого
                raise ValueError(
                    f"агент {self.agent_cfg['name']}: сервисы {[t['name'] for t in self.extra_tools]} "
                    f"манифестом ему не подключаются — только встроенному циклу"
                )
            if category in ("B", "T"):  # агенту без function calling инструменты навигатора не дать
                no_tools = [
                    k for k in keys if not self.models[k].capabilities.get("supports_tools")
                ]
                if no_tools:
                    raise ValueError(
                        f"издание {edition_name}: модели без supports_tools не годятся агенту: "
                        f"{', '.join(no_tools)}"
                    )
        elif self.extra_tools:
            raise ValueError(
                f"сервисы {[t['name'] for t in self.extra_tools]} даются только агенту: "
                f"издание {edition_name} — {edition.mode}"
            )
        elif agent_name:
            raise ValueError(
                f"агент {agent_name!r} задан, а издание {edition_name} — {edition.mode}: "
                f"агента ведёт только издание с mode: agent"
            )
        runs_per = max((self._runs_for(k) for k in keys), default=0)

        exp_name = resume or f"experiment_{category}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        exp = ExperimentResult(
            experiment_name=exp_name,
            category=category,
            timestamp=datetime.now().isoformat(),
            models_used=[self.models[k].name for k in keys],
            tasks_count=len(tasks),
            runs_per_task=runs_per,
        )
        self._fingerprints = self._identify_subjects(exp, keys, edition_name, manifest)

        parts_dir = self.results_dir / f"{exp_name}.parts"
        pairs = [(task, key) for task in tasks for key in keys]  # детерминированный порядок

        # resume: уже завершённые пары пропускаем, их стоимость учитываем в счётчике
        done: dict[tuple[str, str], TaskResult] = {}
        meter = CostMeter(self.max_cost)
        if resume:
            for task, key in pairs:
                tr = self._load_part(parts_dir, task.id, key)
                # НАШЕ (этап 5): пара другого испытуемого (слой сменили между запусками) не
                # засчитывается — иначе в одном эксперименте смешались бы два испытуемых
                same = tr is not None and tr.subject_fingerprint in ("", self._fingerprints[key])
                if (
                    same
                    and tr.runs
                    and all(r.success for r in tr.runs)
                    and tr.task_prompt_sha256 in ("", task_prompt_sha256(task.prompt))
                ):
                    done[(task.id, key)] = tr
                    meter.add(tr.total_cost)
            if done:
                self._progress(
                    f"  resume {exp_name}: готово {len(done)}/{len(pairs)} пар, "
                    f"добираем {len(pairs) - len(done)}",
                    style="dim",
                )

        pending = [(t, k) for (t, k) in pairs if (t.id, k) not in done]
        if write:
            parts_dir.mkdir(parents=True, exist_ok=True)
        failures: list[dict] = []  # пары без годного хода — в эксперимент поимённо (stand_failures)

        def work(task: Task, key: str) -> tuple[tuple[str, str], TaskResult | None]:
            if meter.exceeded():  # кап исчерпан → новые пары не запускаем
                self._progress(
                    f"  ○ пропуск {task.name} · {self.models[key].name}: "
                    f"бюджет ${self.max_cost} исчерпан",
                    style="dim",
                )
                return (task.id, key), None
            sem = self._sems.get(self.models[key].access.adapter)
            if sem:
                sem.acquire()
            try:
                if edition.mode == "agent":
                    tr = self._run_pair_agent(task, key, self.models[key], category)
                else:
                    tr = self._run_pair(task, key, self.models[key], category, edition.context)
            except Exception as e:  # noqa: BLE001 — пара упала жёстко: не роняем прогон
                failures.append({"task_id": task.id, "model": key, "error": str(e)})
                self._progress(
                    f"  ● {task.name} · {self.models[key].name}: {e} — resume повторит",
                    style="red",
                )
                return (task.id, key), None
            finally:
                if sem:
                    sem.release()
            tr.task_prompt_sha256 = task_prompt_sha256(task.prompt)
            meter.add(tr.total_cost)
            if not any(r.success for r in tr.runs):  # ни один прогон не удался (сеть/доступ) →
                err = tr.runs[0].error if tr.runs else "нет прогонов"  # как исключение: не пишем,
                failures.append({"task_id": task.id, "model": key, "error": str(err)})
                self._progress(
                    f"  ● {task.name} · {self.models[key].name}: генерация не удалась ({err})",
                    style="yellow",
                )
                return (task.id, key), None  # resume повторит; в эксперимент не попадёт
            if write:
                self._write_part(parts_dir, task.id, key, tr)
            self._progress(f"  ● {task.name} · {self.models[key].name}", style="green")
            return (task.id, key), tr

        results: dict[tuple[str, str], TaskResult] = dict(done)
        if pending:
            # Живой прогресс-бар по парам — только в интерактивном терминале при verbose;
            # на не-tty (пайп/CI/перехват pytest) бар не поднимается, сообщения идут print.
            bar = self.verbose and console.is_terminal
            progress = (
                Progress(
                    TextColumn("  [progress.description]{task.description}"),
                    BarColumn(),
                    MofNCompleteColumn(),
                    TextColumn("[dim]·[/dim] [green]${task.fields[cost]:.4f}[/green]"),
                    TimeElapsedColumn(),
                    console=console,
                )
                if bar
                else nullcontext()
            )
            with progress:
                bar_task = (
                    progress.add_task("генерация", total=len(pending), cost=0.0) if bar else None
                )
                self._progress_sink = progress if bar else None
                try:
                    with ThreadPoolExecutor(max_workers=max(1, self.concurrency)) as pool:
                        for pkey, tr in pool.map(lambda p: work(*p), pending):
                            if tr is not None:
                                results[pkey] = tr
                            if bar:
                                progress.advance(bar_task)
                                progress.update(
                                    bar_task, cost=meter.spent
                                )  # потрачено в реальном времени
                finally:
                    self._progress_sink = None

        # сборка в исходном (детерминированном) порядке пар
        exp.task_results = [results[(t.id, k)] for (t, k) in pairs if (t.id, k) in results]
        exp.planned_tasks = sorted({t.id for t, _ in pairs})
        order = {(t.id, k): i for i, (t, k) in enumerate(pairs)}
        exp.stand_failures = sorted(failures, key=lambda f: order[(f["task_id"], f["model"])])
        exp.calculate_totals()
        if write:
            self._save(exp)
        return exp

    def rebuild_from_parts(
        self, exp_name: str, category: str | None = None, write: bool = True
    ) -> ExperimentResult:
        """Пересобрать experiment_*.json из ВСЕХ чекпойнтов <exp>.parts/, без сети.

        Зачем: resume и обычный прогон кладут в рулон-json только пары своих --models
        ([run.py] сборка из pairs), тогда как .parts хранят все накопленные пары. После
        дозапуска новых моделей рулон перестаёт отражать полный состав — эта команда
        приводит его к полному набору с диска. Источник правды — .parts.

        Порядок пар — как в боевой сборке: задачи в порядке банка, модели в порядке
        каталога; пары вне каталога/банка уходят в хвост по имени файла."""
        parts_dir = self.results_dir / f"{exp_name}.parts"
        if not parts_dir.is_dir():
            raise FileNotFoundError(f"нет каталога чекпойнтов: {parts_dir}")

        if category is None:  # из имени: experiment_<cat>_<timestamp>
            bits = exp_name.split("_")
            category = bits[1] if len(bits) > 1 else ""

        task_order = {t.id: i for i, t in enumerate(load_tasks(category=category))}
        key_order = {k: i for i, k in enumerate(self.models)}
        big = len(task_order) + len(key_order) + 1  # незнакомые — в хвост

        loaded: list[tuple[int, int, str, str, TaskResult]] = []
        for path in parts_dir.glob("*.json"):
            task_id, sep, key = path.stem.partition("__")
            if not sep:  # не наш формат имени <task>__<key>.json
                continue
            tr = self._load_part(parts_dir, task_id, key)
            if tr is not None:
                loaded.append(
                    (task_order.get(task_id, big), key_order.get(key, big), task_id, key, tr)
                )
        loaded.sort(key=lambda r: (r[0], r[1], r[2], r[3]))

        seen = {r[3] for r in loaded}
        models_used = [self.models[k].name for k in self.models if k in seen]
        for r in loaded:  # модели вне каталога — по имени из чекпойнта, в хвост
            if r[3] not in self.models and r[4].model_name not in models_used:
                models_used.append(r[4].model_name)

        timestamp = datetime.now().isoformat()  # прежний timestamp рулона сохраняем
        existing = self.results_dir / f"{exp_name}.json"
        if existing.exists():
            try:
                timestamp = json.loads(existing.read_text(encoding="utf-8")).get(
                    "timestamp", timestamp
                )
            except (ValueError, OSError):
                pass

        exp = ExperimentResult(
            experiment_name=exp_name,
            category=category,
            timestamp=timestamp,
            models_used=models_used,
            tasks_count=len({r[2] for r in loaded}),
            runs_per_task=max((len(r[4].runs) for r in loaded), default=0),
        )
        exp.task_results = [r[4] for r in loaded]
        exp.calculate_totals()
        if write:
            self._save(exp)
        return exp

    def estimate(
        self, category: str, model_keys: list[str] | None = None, task_ids: list[str] | None = None
    ) -> dict:
        """Предполётная (грубая верхняя) оценка стоимости без вызовов сети."""
        tasks = [t for t in load_tasks(category=category) if task_ids is None or t.id in task_ids]
        keys = [k for k in (model_keys or list(self.models)) if k in self.models]
        max_tokens = int(self.params.get("max_tokens", 4096))
        pairs = [(self.models[k].id, self._runs_for(k)) for _ in tasks for k in keys]
        est = estimate_cost(self.pricing, pairs, max_tokens)
        est["pairs"] = len(pairs)
        return est

    # ── одна пара (задача, модель) ─────────────────────────────────────────────
    def _run_pair(
        self, task: Task, key: str, entry: ModelEntry, category: str, context_mode: str
    ) -> TaskResult:
        adapter = self.adapter_factory(key, entry)
        tr = TaskResult(
            task_id=task.id,
            task_name=task.name,
            model_id=entry.id,
            model_name=entry.name,
            model_key=key,
            subject_fingerprint=getattr(self, "_fingerprints", {}).get(key, ""),
        )

        # доставка метаданных для B задаётся изданием (edition.context)
        context_text = ""
        journal = None
        if category in ("B", "T"):  # НАША T: метаданные доставляются как в B
            if category == "T":  # НАША T: журнал вызовов — для оси ложных ссылок
                from harness.truth.false_refs import ToolJournal

                journal = ToolJournal()
            ctx = self._gather_context(task, entry, adapter, context_mode, journal)
            context_text = ctx.context_text
            tr.context_loaded = bool(ctx.objects_loaded)
            tr.context_objects = ctx.objects_loaded
            tr.navigator = getattr(ctx, "navigator", "")
            tr.context_tool_calls = ctx.tool_calls
            tr.navigator_failures = getattr(ctx, "navigator_failures", 0)
            _, _, ctx_cost = self._cost(entry.id, ctx.tokens_input, ctx.tokens_output)
            tr.context_analysis_cost = ctx_cost

        messages = self._build_messages(category, task.prompt, context_text)

        seeds = self._seeds_for(key, entry)
        mp = self.params.get("model_params", {}).get(key, {})
        temperature = mp.get("temperature", 0.0)
        # потолок выхода: на модель (model_params.max_tokens) поверх общего. Нужен дорогим
        # моделям — провайдер резервирует предоплату ПО ПОТОЛКУ, а не по факту (см. AITUNNEL):
        # 65536 у модели за $50/1M — это 655 ₽ заморозки на КАЖДЫЙ запрос.
        max_tokens = mp.get("max_tokens") or self.params.get("max_tokens", 4096)

        hashes: list[str] = []
        for i, seed in enumerate(seeds):
            out = with_retry(
                lambda seed=seed: adapter.chat(
                    entry.api_id,
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    seed=seed,
                ),
                retries=self.retries,
                base_delay=self.retry_base_delay,
                sleep=self._sleep,
                on_retry=lambda n, err, d: self._progress(
                    f"  ↻ {task.id}×{key} попытка {n}: {err} — пауза {d:.0f}с", style="dim"
                ),
            )
            ci, co, ct = self._cost(entry.id, out.tokens_input, out.tokens_output)
            run = RunResult(
                run_index=i,
                seed=seed,
                temperature=temperature,
                success=out.success,
                response=out.content,
                tokens_input=out.tokens_input,
                tokens_output=out.tokens_output,
                tokens_total=out.tokens_total,
                tokens_reasoning=out.tokens_reasoning,
                tokens_cached=out.tokens_cached,
                tokens_cache_write=out.tokens_cache_write,
                reasoning=out.reasoning,
                finish_reason=out.finish_reason,
                system_fingerprint=out.system_fingerprint,
                cost_reported=out.cost_reported,
                elapsed_time=out.elapsed,
                cost_input=ci,
                cost_output=co,
                cost_total=ct,
                error=out.error,
                max_tokens=max_tokens,
                reasoning_effort=entry.access.reasoning_effort or "",
                generated_at=datetime.now().isoformat(timespec="seconds"),
            )
            # НАШЕ (этап 5): кто ответил на деле; подмену модели шлюзом показываем сразу
            run.answered_by = out.model_used or ""
            from harness.subject import answered_mismatch

            if out.success and answered_mismatch(entry.api_id, run.answered_by):
                self._progress(
                    f"  ⚠ {task.id}×{key}: заказана {entry.api_id}, ответила {run.answered_by}",
                    style="yellow",
                )
            if out.success and out.content:
                run.response_hash = compute_hash(out.content)
                hashes.append(run.response_hash)
            if out.raw and out.raw.get(
                "tool_journal"
            ):  # НАША T: журнал вызовов, если адаптер его ведёт
                tr.tool_journal.extend(out.raw["tool_journal"])
            tr.runs.append(run)

        if journal is not None:
            tr.tool_journal = [[n, a] for n, a in journal.calls] + tr.tool_journal

        if hashes:
            stats = compare_hashes(hashes)
            tr.determinism = DeterminismResult(
                unique_responses=stats["unique_count"],
                hashes=hashes,
                **{
                    k: stats[k]
                    for k in ("total_runs", "match_rate", "most_common_hash", "most_common_count")
                },
            )
        tr.calculate_aggregates()
        return tr

    # ── одна пара в издании agent (НАШЕ, этап 6) ──────────────────────────────────
    def _run_pair_agent(self, task: Task, key: str, entry: ModelEntry, category: str) -> TaskResult:
        """Пара (задача, модель) ходом агента: на каждый seed — свой ход по контракту run_agent.

        Навигатор открывается раз на пару (как в core); агент получает его инструменты, итоговый
        ответ агента идёт в оценку так же, как ответ single-shot. Невалидный ход (сбой стенда) —
        success=False: в баллы не идёт, а пара без единого успешного хода не пишется и resume её
        повторит (как сетевой сбой в core).
        """
        from harness.agents import AgentSetup, AgentTask, run_agent
        from harness.agents import registry as agent_registry
        from harness.subject import answered_mismatch

        cfg = self.agent_cfg or {}
        adapter = self.adapter_factory(key, entry)
        tr = TaskResult(
            task_id=task.id,
            task_name=task.name,
            model_id=entry.id,
            model_name=entry.name,
            model_key=key,
            subject_fingerprint=getattr(self, "_fingerprints", {}).get(key, ""),
        )
        mp = self.params.get("model_params", {}).get(key, {})
        temperature = mp.get("temperature", 0.0)
        max_tokens = mp.get("max_tokens") or self.params.get("max_tokens", 4096)
        budget = agent_registry.budget(cfg, max_tokens)

        nav, provider = self.navigator, None
        if category in ("B", "T"):
            spec = yaml.safe_load((task.dir / "config_spec.yaml").read_text(encoding="utf-8"))
            if self.distractors:
                if nav["kind"] != "spec":
                    raise ValueError(
                        "навигатор MCP несовместим с дистракторами: индекс собран без них"
                    )
                from harness.synthconfig import add_distractors

                spec = add_distractors(spec, **self.distractors)
            from harness.navigators.registry import make_tools_provider

            provider = make_tools_provider(nav, self.extra_tools, task.id, spec)
        system = self.prompts.get(category, "")
        if provider is not None:
            hints = [cfg.get("system_suffix")] + [t.get("system_hint") for t in self.extra_tools]
            system = "\n\n".join([system, *[h for h in hints if h]])

        def chat(messages, **kw):
            return with_retry(
                lambda: adapter.chat(entry.api_id, messages, **kw),
                retries=self.retries,
                base_delay=self.retry_base_delay,
                sleep=self._sleep,
                on_retry=lambda n, err, d: self._progress(
                    f"  ↻ {task.id}×{key} попытка {n}: {err} — пауза {d:.0f}с", style="dim"
                ),
            )

        hashes: list[str] = []
        try:
            for i, seed in enumerate(self._seeds_for(key, entry)):
                setup = AgentSetup(
                    config=cfg,
                    model_key=key,
                    model_api_id=entry.api_id,
                    chat=chat,
                    model_entry=entry,
                    tools=provider,
                    navigator=nav if provider is not None else None,
                    skills=self.skills,
                )
                atask = AgentTask(
                    id=task.id,
                    category=category,
                    prompt=task.prompt,
                    system=system,
                    seed=seed,
                    temperature=temperature,
                )
                o = run_agent(agent_registry.make_agent(cfg), setup, atask, budget)
                ci, co, ct = self._cost(entry.id, o.tokens_input, o.tokens_output)
                run = RunResult(
                    run_index=i,
                    seed=seed,
                    temperature=temperature,
                    success=not o.invalid,
                    response=o.answer,
                    tokens_input=o.tokens_input,
                    tokens_output=o.tokens_output,
                    tokens_total=o.tokens_input + o.tokens_output,
                    tokens_reasoning=o.tokens_reasoning,
                    tokens_cached=o.tokens_cached,
                    finish_reason=o.finish_reason,
                    elapsed_time=o.elapsed,
                    cost_input=ci,
                    cost_output=co,
                    cost_total=ct,
                    error=o.error,
                    max_tokens=max_tokens,
                    reasoning_effort=entry.access.reasoning_effort or "",
                    generated_at=datetime.now().isoformat(timespec="seconds"),
                    answered_by=o.answered_by,
                    agent=cfg.get("name", ""),
                    agent_turns=o.turns,
                    agent_tool_calls=o.tool_calls,
                    stopped_by=o.stopped_by,
                    invalid=o.invalid,
                )
                if o.invalid:
                    self._progress(
                        f"  ✗ {task.id}×{key} ход {i}: сбой стенда — {o.error}", style="yellow"
                    )
                elif answered_mismatch(entry.api_id, o.answered_by):
                    self._progress(
                        f"  ⚠ {task.id}×{key}: заказана {entry.api_id}, ответила {o.answered_by}",
                        style="yellow",
                    )
                if run.success and o.answer:
                    run.response_hash = compute_hash(o.answer)
                    hashes.append(run.response_hash)
                tr.tool_journal.extend(o.journal)
                tr.context_tool_calls += o.tool_calls
                tr.runs.append(run)
        finally:
            if provider is not None:
                info = getattr(provider, "server_info", None) or {}
                # агент со своим сервером (Бисмарк) ходит в навигатор сам — провайдер харнесса не
                # подключался; версия тогда из опроса навигатора перед прогоном (отпечаток)
                version = info.get("version") or getattr(self, "_nav_server", "").partition("@")[2]
                tr.navigator = (
                    f"{nav['name']}@{version or '?'}" if nav["kind"] != "spec" else "spec"
                )
                tr.navigator_failures = getattr(provider, "failures", 0)
                close = getattr(provider, "close", None)
                if close:
                    close()

        tr.context_loaded = tr.context_tool_calls > 0
        if hashes:
            stats = compare_hashes(hashes)
            tr.determinism = DeterminismResult(
                unique_responses=stats["unique_count"],
                hashes=hashes,
                **{
                    k: stats[k]
                    for k in ("total_runs", "match_rate", "most_common_hash", "most_common_count")
                },
            )
        tr.calculate_aggregates()
        return tr

    # ── вспомогательное ────────────────────────────────────────────────────────
    def _cost(self, model_id: str, tokens_in: int, tokens_out: int) -> tuple[float, float, float]:
        if not self.pricing.known(model_id):
            with self._lock:
                if model_id not in self._warned_prices:
                    self._warned_prices.add(model_id)
                    self._progress(
                        f"  ● нет цены для {model_id} в pricing.yaml — стоимость "
                        f"по этой модели не учтена",
                        style="yellow",
                    )
        return self.pricing.cost(model_id, tokens_in, tokens_out)

    def _identify_subjects(self, exp, keys: list[str], edition_name: str, manifest) -> dict:
        """НАШЕ (этап 5): отпечаток испытуемого на каждую модель эксперимента + блок стенда.

        Флаги строят неявный манифест — отпечаток есть у любого прогона. Навигатор MCP при этом
        опрашивается (initialize + tools/list): неподнятый навигатор роняет прогон здесь, до первой
        задачи, а не тихо на каждой.
        """
        from harness import subject as subj

        nav_ident = subj.navigator_identity(self.navigator) if keys else {}
        self._nav_server = nav_ident.get("server", "")  # «имя@версия» — для записи пары (этап 6в)
        tools_ident = [subj.navigator_identity(t) for t in self.extra_tools] if keys else []
        agent_ident: dict = {}
        if keys and self.agent_cfg:  # этап 6в: сервер агента опрашивается до прогона, как навигатор
            from harness.agents import registry as agent_registry

            agent_ident = agent_registry.identity(self.agent_cfg)
        # этап 7: скиллы раскладываются до отпечатка — в него идёт хэш дерева, а не заявка манифеста;
        # не собрались (нет коммита, каталога, скиллов) — прогон падает здесь, а не меряет «без скиллов»
        skills_ident = None
        self.skills = None
        if keys and manifest is not None and manifest.skills is not None:
            from harness.skills import check_name_clash, materialize

            self.skills = materialize(manifest.skills)
            if self.agent_cfg:  # свои скиллы агента — в agent_ident; совпадение имени — отказ
                check_name_clash(self.agent_cfg["name"], agent_ident.get("skills"), self.skills)
            skills_ident = self.skills.identity(manifest.skills)
            self._progress(
                f"  ● скиллы: {len(self.skills.names)} · {self.skills.commit[:12]} · "
                f"{manifest.skills.mode} · дерево {self.skills.tree}",
                style="dim",
            )
        out: dict[str, str] = {}
        for key in keys:
            m = (
                manifest.model_copy(
                    update={
                        "model": key,
                        # агент по умолчанию тоже слой: в отпечаток — тот, что реально загружен
                        "agent": self.agent_cfg["name"] if self.agent_cfg else manifest.agent,
                        "tools": [t["name"] for t in self.extra_tools] or None,
                    }
                )
                if manifest is not None
                else subj.Manifest(
                    model=key,
                    navigator=self.navigator["name"],
                    edition=edition_name,
                    agent=self.agent_cfg["name"] if self.agent_cfg else None,
                    tools=[t["name"] for t in self.extra_tools] or None,
                )
            )
            ident = subj.subject_identity(
                m,
                self.models[key],
                self.params,
                nav_ident,
                self.prompts,
                tools_ident,
                agent_ident,
                skills_ident,
            )
            fp = subj.fingerprint(ident)
            exp.subjects[key] = {"manifest": m.name, "fingerprint": fp, "identity": ident}
            if skills_ident is not None:  # адрес — рядом с отпечатком, не в нём (harness/skills.py)
                from harness.skills import safe_repo

                exp.subjects[key]["skills_repo"] = safe_repo(manifest.skills.repo)
            out[key] = fp
        exp.stand = subj.stand_info()
        return out

    def _gather_context(
        self, task: Task, entry: ModelEntry, adapter: Adapter, context_mode: str, journal=None
    ):
        if context_mode != "agentic":  # издание core — agentic; прочие режимы — план
            raise NotImplementedError(f"context={context_mode!r} не реализован (поддержан agentic)")
        # без поддержки инструментов навигация по метаданным невозможна → без контекста
        if not entry.capabilities.get("supports_tools"):
            # НАША правка (категория T): модели без инструментов схему всё равно даём —
            # плоским текстом. Иначе задача T вырождается: проверить наличие объекта нечем,
            # и «отказ» с «выдумкой» стали бы неотличимы от угадывания. Для B поведение
            # вендорское (контекста нет) — там отсутствия объектов в задаче не заложено.
            if task.category == "T":
                spec = yaml.safe_load((task.dir / "config_spec.yaml").read_text(encoding="utf-8"))
                provider = SpecMetadataProvider(spec)
                names = [n for n in provider.call("list_objects", {}).splitlines() if n.strip()]
                text = "\n\n".join(
                    provider.call("get_object_structure", {"name": n}) for n in names
                )
                return ContextResult(success=True, context_text=text, objects_loaded=names)
            return ContextResult(success=True)
        spec = yaml.safe_load((task.dir / "config_spec.yaml").read_text(encoding="utf-8"))
        if self.distractors:
            from harness.synthconfig import add_distractors

            spec = add_distractors(spec, **self.distractors)
        budget = int(
            entry.capabilities.get("context_window", 15000)
        )  # бюджет контекста — из окна модели
        # НАША правка (этап 3): источник метаданных — навигатор из реестра navigators/
        # (по умолчанию вендорский спек, издание core как у вендора).
        from harness.navigators.registry import make_provider

        nav = self.navigator
        if nav["kind"] != "spec" and self.distractors:
            # индекс навигатора собран по чистому спеку (prism nav-src): с дистракторами модель
            # искала бы в одной конфигурации, а исполнялась бы в другой
            raise ValueError("навигатор MCP несовместим с дистракторами: индекс собран без них")
        provider = make_provider(nav, task.id, spec)
        if journal is not None:  # НАША T: обёртка ведёт журнал вызовов, провайдер не меняется
            from harness.truth.false_refs import RecordingProvider

            provider = RecordingProvider(provider, journal)
        loader = AgenticContextLoader(adapter, provider, entry.api_id, max_context_chars=budget)
        try:
            ctx = loader.load(task.prompt)
            info = getattr(provider, "server_info", None) or {}
            ctx.navigator = (
                f"{nav['name']}@{info.get('version', '?')}" if nav["kind"] != "spec" else "spec"
            )
            ctx.navigator_failures = getattr(provider, "failures", 0)
            return ctx
        finally:
            close = getattr(provider, "close", None)
            if close:
                close()

    def _build_messages(
        self, category: str, task_prompt: str, context_text: str
    ) -> list[ChatMessage]:
        system = self.prompts.get(category, "")
        if context_text:
            system = f"{system}\n\n# Метаданные конфигурации:\n{context_text}"
        return [ChatMessage.system(system), ChatMessage.user(task_prompt)]

    def _seeds_for(self, key: str, entry: ModelEntry) -> list[int | None]:
        """Список seed по прогонам: seeds из params, если модель их поддерживает; иначе [None]*runs."""
        mp = self.params.get("model_params", {}).get(key, {})
        supports = entry.capabilities.get("supports_seed", False)
        seeds = mp.get("seeds")
        if seeds and supports:
            return list(seeds)
        runs = mp.get("runs") or (len(seeds) if seeds else 1)
        return [None] * runs

    def _runs_for(self, key: str) -> int:
        mp = self.params.get("model_params", {}).get(key, {})
        return len(mp["seeds"]) if mp.get("seeds") else (mp.get("runs") or 1)

    # ── чекпойнт/сборка ────────────────────────────────────────────────────────
    @staticmethod
    def _part_path(parts_dir: Path, task_id: str, key: str) -> Path:
        return parts_dir / f"{task_id}__{key}.json"

    def _write_part(self, parts_dir: Path, task_id: str, key: str, tr: TaskResult) -> None:
        path = self._part_path(parts_dir, task_id, key)
        tmp = path.with_suffix(".json.tmp")  # атомарная запись: tmp → rename
        tmp.write_text(json.dumps(tr.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _load_part(self, parts_dir: Path, task_id: str, key: str) -> TaskResult | None:
        path = self._part_path(parts_dir, task_id, key)
        if not path.exists():
            return None
        try:
            return TaskResult(**json.loads(path.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001 — битый чекпойнт → перезапустим пару
            return None

    def _save(self, exp: ExperimentResult) -> Path:
        self.results_dir.mkdir(parents=True, exist_ok=True)
        path = self.results_dir / f"{exp.experiment_name}.json"
        path.write_text(
            json.dumps(exp.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return path

    def _progress(self, msg: str, style: str | None = None) -> None:
        if not self.verbose:
            return
        # печатаем НАД живым баром, не ломая его; на не-tty rich сам снимет цвет.
        target = self._progress_sink.console if self._progress_sink is not None else console
        target.print(msg, style=style, markup=False, highlight=False)
