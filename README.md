<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/lockdark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/locklight.png">
    <img src="docs/assets/lockdark.png" alt="prism-bench — стенд испытаний ИИ на коде 1С по методике SMOP" width="420">
  </picture>
</p>

<h1 align="center">prism-bench</h1>

<p align="center">
  <b>Стенд испытаний «модель + MCP + скиллы + агент» на задачах кода 1С:Предприятие (BSL).</b><br>
  Код испытуемого проверяется исполнением по методике <b>SMOP</b> — Syntax · Meaning · Optimization · Platform —
  в Windows-контейнерах, то есть в той же среде, где работает разработчик 1С.
</p>

> Форк [genlab-1c/prism](https://github.com/genlab-1c/prism) (MIT, авторство вендора сохранено — см.
> [«Происхождение»](#происхождение-и-благодарности)). Отошли от вендора на коммите
> [`9426bc1`](https://github.com/genlab-1c/prism/commit/9426bc1) (30.10.2026), обновления вендора дальше не
> вливаются. Наши добавления в коде помечены комментариями «НАША» / «НАШЕ» / «НАШИ»:
> `git grep -nE "НАШ(А|Е|И)"`.

## Что меряет

Испытуемый получает задачу, пишет код на встроенном языке, а стенд проверяет этот код компилятором,
скрытыми тестами и запуском на базе 1С. Результат раскладывается на четыре оси и итог:

| Ось | Что меряет | Чем |
|---|---|---|
| **S** — синтаксис | компилируется ли код | BSL Language Server и компиляция в 1С |
| **M** — смысл | делает ли код то, что просили | скрытые тесты задачи |
| **O** — оптимальность | не растёт ли работа на данных | рост числа операций (A), обращения к СУБД по техжурналу (B) |
| **P** — платформа | нет ли ошибок работы с платформой | сообщения платформы по таксономии |
| **Q** — итог | общая оценка | свёртка осей |

Набор задач: **A** — 15 алгоритмических (OneScript), **B** — 29 платформенных (запросы, регистры, объекты; база
создаётся на прогон из спека задачи), **T** — 6 пар на правдивость (в «минусе» объекта нет, правильный ответ —
отказ). Методика простым языком — [«Как это работает»](docs/how-it-works.md).

## Испытуемый — набор сменных слоёв

| Слой | Чем задаётся | Пример |
|---|---|---|
| модель | ключ каталога `generation/models.yaml` | `glm53_flash_litellm` |
| навигатор метаданных | `navigators/<имя>.yaml` (+ сервис compose для MCP) | `spec`, `gyrfalcon`, `spec-mcp` |
| издание | `editions/<имя>.yaml` | `core` (одна генерация), `agent` (ход агента) |
| агент | `agents/<имя>.yaml` + адаптер | `builtin`, `bismarck`, `docicod` |
| инструменты | `navigators/<имя>.yaml`, поле `tools` манифеста | `run-code` |
| слой скиллов | репозиторий + коммит в манифесте | любой репозиторий с `<имя>/SKILL.md` |

Испытуемый целиком описывается манифестом в [`subjects/`](subjects/), а отпечаток испытуемого и стенда
пишется в каждый результат — числа сравнимы только между прогонами на одном стенде.

## Что отличается от вендора

| | Вендор | prism-bench |
|---|---|---|
| Исполнение | харнесс на хосте, Linux-контейнеры для OneScript, BSL LS и 1С | всё в **Windows-контейнерах** (Server Core ltsc2025; изоляция `hyperv`, на Windows Server — `process`) |
| Платформа 1С | учебная 8.3.27 (Linux) | учебная **8.5.4.2072** (Windows), русский интерфейс |
| Генерация и оценка | один процесс | **разные контейнеры**: генерация с сетью и ключом, оценка — **без сети и без `.env`** |
| Код кандидата | одноразовый контейнер на запуск | окружение по белому списку (ключи не наследуются) + предфильтр опасных вызовов → «не измерено», не ноль |
| Ось O категории B | техжурнал в Linux-контейнере | техжурнал в контейнере оценки (на хосте — не меряется) |
| Метаданные для B/T | синтетический спек задачи | **сменный навигатор**: спек (по умолчанию) или MCP-сервер — сейчас [gyrfalcon](https://github.com/aleksandrgradoboev-svg/gyrfalcon) |
| Испытуемый | модель | модель + навигатор + агент + инструменты + скиллы |
| Задачи | A 15 · B 20 | A 15 · B **29** (B21–B29 — [AleChief/prism](https://github.com/AleChief/prism), MIT) · **T** 6 пар (правдивость) — всего 50 |
| Модели | ключи облачных провайдеров | плюс любой OpenAI-совместимый шлюз через `.env`; алиасы `pii-*` (маскировщик ПДн) в замер не допускаются |

**Числа несравнимы с вендорскими напрямую**: другая платформа и другой набор задач.

## Быстрый старт

Нужны Windows 11 Pro 24H2+ или Windows Server 2025 и Docker Engine в режиме Windows-контейнеров.
Команды запускаются в PowerShell из корня клона. Для полной установки ориентируйтесь на 40 ГБ свободного места.
Подготовка машины с нуля (компоненты, Docker, сеть) — [раздел 6 описания стенда](docs/stand.md#6-развёртывание-по-шагам).

1. **Проверьте Docker.** `docker info --format '{{.OSType}}'` должен вернуть `windows`.
2. **Соберите харнесс и проверьте его без ключей и 1С.**

   ```powershell
   $env:PRISM_HARNESS_COMMIT = git rev-parse HEAD
   docker compose build harness
   docker run --rm --isolation=hyperv --network=none --env PRISM_RUNNER=local --env PRISM_BSL=local --entrypoint C:\venv\Scripts\python.exe prism-harness:dev -m docker.smoke
   ```

   Ожидаемый итог — `A1: mock-генерация и оценка пройдены, M=10.0`. На Windows Server с совместимой
   версией образа можно использовать `process`; без компонента Hyper-V — только её: замените флаг на
   `--isolation=process` и до шага 3 задайте `PRISM_ISOLATION=process` в `.env` (или
   `$env:PRISM_ISOLATION = "process"`), иначе compose подставит `hyperv` и контейнер не запустится.
3. **Добавьте 1С для платформенных задач.** Соберите образ из своего дистрибутива учебной платформы 8.5.4.2072.

   ```powershell
   docker build -t prism-onec-training:8.5.4.2072 -f docker/onec-training.windows.Dockerfile "C:\путь\к\распакованному-дистрибутиву"
   New-Item -ItemType Directory -Force work\nav, certs, results | Out-Null
   docker compose build harness-onec navigator
   docker compose run --rm --entrypoint C:\venv\Scripts\python.exe harness-onec -m docker.smoke --category B
   docker compose run --rm harness-onec check
   ```

   `check` прогоняет эталоны всех задач; итог — «целостность в порядке». Хоть один эталон не прошёл — мерить
   на стенде нельзя.
4. **Подключите модель.** Создайте `.env` из `.env.example` и задайте адрес шлюза. Передайте ключ через
   окружение текущего процесса. Оценщик запускается без сети.

   ```powershell
   docker compose run --rm -e LITELLM_API_KEY harness generate --category B --subject subjects/glm53flash-spec.yaml --tasks B12
   docker compose run --rm harness-onec score --experiment results/<имя-эксперимента>.json
   ```

Сеть, установка платформы, навигатор, агенты и `run_code` описаны в [руководстве стенда](docs/stand.md).
Отдельный контейнер для внешних CLI — раздел [DeepSeek Harness и ZCode CLI](docs/stand.md#deepseek-harness-и-zcode-cli).

## Реалистичный трек

`prism real-generate` формирует кандидат из текста задачи: голый CLI-агент сдаёт модуль в XML-каркас
расширения, испытуемый в полной среде (`--subject`, `--project`) сдаёт дерево расширения из каталога хода —
так проходят задачи любого вида работ, включая DoC&coD. `prism real-run`
проверяет его на одноразовой копии пользовательской базы. [Режимы проверок и формат
постановок](docs/stand.md#34-реалистичный-трек-на-базе-из-dt).

## Отчёт и сравнение вариантов

`prism report` собирает переносимый JSON-отчёт о прогоне, `prism compare` сравнивает варианты испытуемого
между собой — локально, по сохранённым файлам. [Подробно](docs/run-comparison.md).

## Известные ограничения

- Код кандидата, обошедший предфильтр, исполняется с правами харнесса в контейнере оценки и может испортить
  рабочие файлы; полностью это закрывает только песочница на каждый запуск.
- Установка на чистую машину проведена 09.12.2026 (Windows Server 2025, изоляция `process`) —
  [раздел 11](docs/stand.md#11-что-проверено-и-что-нет); клиентская Windows с нуля и установка человеком, не
  видевшим репозиторий, ещё не проверены.
- Агенты Бисмарк и DoC&coD приносит пользователь: их сборок нет ни в git, ни в образах.

## Документация

| Документ | О чём |
|---|---|
| [Описание стенда](docs/stand.md) | устройство, настройка, развёртывание по шагам, типовые сбои, что проверено |
| [Как это работает](docs/how-it-works.md) | методика SMOP, шкала, итог Q |
| [CLI `prism`](docs/cli.md) | все команды |
| [Отчёт и сравнение](docs/run-comparison.md) | `prism report` и `prism compare` |
| [Архитектура](docs/architecture.md) | поток данных и режимы исполнения |
| [Границы и валидность](docs/validity.md) | что инструмент вправе утверждать, а что нет |
| [Глоссарий](docs/glossary.md) | термины |
| [Журнал изменений](CHANGELOG.md) | что менялось |

`docs/index.md`, `docs/leaderboard.md` и `CONTRIBUTING.md` — описание вендорского проекта, у нас не обновлялись.

<details>
<summary>Сводка оценок (собирается командой <code>prism docs</code>)</summary>

Регионы ниже перезаписывает `prism docs` по оценкам из `results/auto/`. В репозитории там лежат вендорские
прогоны PRISM-1 на 8.3.27 — с числами стенда они несравнимы, поэтому сводка пуста до первого собственного
прогона, собранного на стенде.

<p align="center">
<!-- prism:badges -->
<i>не собрана</i>
<!-- /prism:badges -->
</p>

<!-- prism:lb:summary -->
<i>не собрана</i>
<!-- /prism:lb:summary -->

</details>

## Происхождение и благодарности

prism-bench — форк **[PRISM](https://github.com/genlab-1c/prism)** (Андреев Д. С., genlab-1c): методика SMOP,
вычислительное ядро, задачи A1–A15 и B1–B20 и харнесс — оттуда. Сам PRISM вырос из исследования
«Экспериментальная оценка эффективности ИИ в генерации кода для доменно-специфичных платформ (на примере
1С:Предприятие 8)» (Андреев Д. С., март 2026) — [репозиторий статьи](https://github.com/4dand/1c-ai-codegen-research-paper).
Ссылаться на методику — по вендорскому [`CITATION.cff`](CITATION.cff).

Задачи B21–B29 — из [AleChief/prism](https://github.com/AleChief/prism) (MIT).

Стенд стоит на инструментах сообщества 1С:
[BSL Language Server](https://github.com/1c-syntax/bsl-language-server) (оси S и O),
[OneScript](https://oscript.io/) (категория A),
[YAXUNIT](https://github.com/bia-technologies/yaxunit),
[1C-MCP](https://github.com/vladimir-kharin/1c_mcp),
[onec-community-docker](https://github.com/alexandermyasnikov123/onec-community-docker).

## Лицензия

[MIT](LICENSE). Уведомление об авторстве вендора сохраняется в `LICENSE`.
