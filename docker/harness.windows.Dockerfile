# escape=`
# Харнесс PRISM в Windows-контейнере (Server Core) — испытуемый работает в среде разработчика 1С, то есть
# в Windows; смешать Windows- и Linux-контейнеры в одном Docker на Windows нельзя, поэтому харнесс тоже Windows.
#
# Сборка:  docker compose build harness
#     или  docker build -t prism-harness:dev -f docker/harness.windows.Dockerfile .
# Запуск:  docker compose run --rm harness <команда prism>      (см. compose.yaml)
#
# Python не ставится установщиком python.org: его ставит uv закреплённой версии (сверка SHA256 ниже),
# а uv сам проверяет хэши Python (python-build-standalone) и пакетов (uv.lock --frozen). Ручной пин — один.
#
# BASE_IMAGE — подложка. По умолчанию чистый Server Core (категория A, тесты харнесса). Для категории B —
# образ учебной платформы (docker/onec-training.windows.Dockerfile): харнесс и 1cv8t.exe в одном контейнере,
# local_runner исполняет кандидата прямо там (сервис harness-onec в compose.yaml).
ARG BASE_IMAGE=mcr.microsoft.com/windows/servercore:ltsc2025
FROM ${BASE_IMAGE}

SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue';"]

ARG UV_VERSION=0.11.32
# SHA256 архива uv-x86_64-pc-windows-msvc.zip из релиза astral-sh/uv (файл .sha256 рядом с архивом).
ARG UV_SHA256=acfde570451cfdb8689fa159a138ee805ba4e241c466432750302c86254b0984
ARG PYTHON_VERSION=3.12.10
# 1 — с dev-группой (pytest, ruff): образ годится для прогона тестов харнесса; 0 — только рантайм.
ARG WITH_DEV=1

ENV UV_PYTHON_INSTALL_DIR=C:\uv\python `
    UV_CACHE_DIR=C:\uv\cache `
    UV_PROJECT_ENVIRONMENT=C:\venv `
    UV_LINK_MODE=copy `
    UV_PYTHON_PREFERENCE=only-managed `
    PYTHONUTF8=1 `
    PYTHONIOENCODING=utf-8 `
    PATH="C:\venv\Scripts;C:\uv\bin;C:\Windows\system32;C:\Windows;C:\Windows\System32\Wbem;C:\Windows\System32\WindowsPowerShell\v1.0"

RUN $url = \"https://github.com/astral-sh/uv/releases/download/$env:UV_VERSION/uv-x86_64-pc-windows-msvc.zip\"; `
    Invoke-WebRequest $url -OutFile C:\uv.zip -UseBasicParsing; `
    $got = (Get-FileHash C:\uv.zip -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $env:UV_SHA256) { throw \"uv: SHA256 не сошёлся: $got\" }; `
    Expand-Archive C:\uv.zip -DestinationPath C:\uv\bin; `
    Remove-Item C:\uv.zip; `
    uv --version; `
    uv python install $env:PYTHON_VERSION

# Инструменты осей — те же версии, что у вендорских Linux-образов (docker/onescript.Dockerfile,
# docker/bsl-ls.Dockerfile), но Windows-сборки: в Windows-контейнере их Linux-образы не запустить.
# Харнесс зовёт их в локальном режиме (PRISM_RUNNER=local, PRISM_BSL=local) по путям tools/ — как
# на машине разработчика. Хэши — из релизов на GitHub (поле digest), JRE сверен ещё с API Adoptium.
#   OneScript win-x64 — самодостаточный (.NET внутри), ставить .NET не нужно;
#   BSL LS — exec-jar под Java 21; JRE — Eclipse Temurin.
ARG ONESCRIPT_VERSION=2.0.1
ARG ONESCRIPT_SHA256=e3888ed237f91e91949057d5c72913bcd264e1cc3e3a108ca7b32f8db41d2e54
ARG BSL_LS_VERSION=0.29.0
ARG BSL_LS_SHA256=d6fa9ad638ba51855e260b88ad1f8ce4e602385845a4ee43600d148f779bcf0b
ARG JRE_TAG=jdk-21.0.13.1%2B2
ARG JRE_FILE=OpenJDK21U-jre_x64_windows_hotspot_21.0.13.1_2.zip
ARG JRE_SHA256=e15ee1e54a5a3b38027a09cedfa87bc3348d7dd3ce50866dd3d9671d7fffc6c1

ENV PRISM_JAVA=C:\jre\bin\java.exe

# git (MinGit) — слой скиллов испытуемого (этап 7) задаётся «репозиторий + коммит»: харнесс берёт
# репозиторий ровно на этом коммите (harness/skills.py). MinGit — переносимая сборка Git for Windows
# без установщика; хэш — поле digest релиза.
ARG MINGIT_TAG=v2.56.1.windows.2
ARG MINGIT_FILE=MinGit-2.56.1.2-64-bit.zip
ARG MINGIT_SHA256=e9a9cad9be796c049d2bf709aadb728d85615011675b8e0c67548bda66f30d28
# Не в PATH: блок «стенд» (subject.stand_info) зовёт git по PATH для коммита харнесса — в образе .git нет,
# и поведение там прежнее. Скиллам git указывается явно.
ENV PRISM_GIT=C:\mingit\cmd\git.exe

# Коммит харнесса для блока «стенд» результата (harness/subject.py): .git в контекст сборки не идёт,
# поэтому коммит приходит аргументом — compose берёт его из PRISM_HARNESS_COMMIT (см. compose.yaml).
ARG HARNESS_COMMIT=""
ENV PRISM_HARNESS_COMMIT=${HARNESS_COMMIT}

RUN function Get-Pinned($url, $sha, $out) { `
        Invoke-WebRequest $url -OutFile $out -UseBasicParsing; `
        $got = (Get-FileHash $out -Algorithm SHA256).Hash.ToLower(); `
        if ($got -ne $sha) { throw \"SHA256 не сошёлся для ${url}: $got\" } }; `
    New-Item -ItemType Directory -Force C:\prism\tools | Out-Null; `
    Get-Pinned \"https://github.com/EvilBeaver/OneScript/releases/download/v$env:ONESCRIPT_VERSION/OneScript-$env:ONESCRIPT_VERSION-win-x64.zip\" $env:ONESCRIPT_SHA256 C:\os.zip; `
    Expand-Archive C:\os.zip -DestinationPath C:\prism\tools\onescript; Remove-Item C:\os.zip; `
    if (-not (Test-Path C:\prism\tools\onescript\bin\oscript.exe)) { throw 'oscript.exe не на месте (tools\onescript\bin)' }; `
    Get-Pinned \"https://github.com/1c-syntax/bsl-language-server/releases/download/v$env:BSL_LS_VERSION/bsl-language-server-$env:BSL_LS_VERSION-exec.jar\" $env:BSL_LS_SHA256 \"C:\prism\tools\bsl-language-server-$env:BSL_LS_VERSION-exec.jar\"; `
    Get-Pinned \"https://github.com/adoptium/temurin21-binaries/releases/download/$env:JRE_TAG/$env:JRE_FILE\" $env:JRE_SHA256 C:\jre.zip; `
    Expand-Archive C:\jre.zip -DestinationPath C:\jre-x; Remove-Item C:\jre.zip; `
    Move-Item (Get-ChildItem C:\jre-x -Directory | Select-Object -First 1).FullName C:\jre; Remove-Item C:\jre-x; `
    Get-Pinned \"https://github.com/git-for-windows/git/releases/download/$env:MINGIT_TAG/$env:MINGIT_FILE\" $env:MINGIT_SHA256 C:\mingit.zip; `
    Expand-Archive C:\mingit.zip -DestinationPath C:\mingit; Remove-Item C:\mingit.zip; `
    & C:\mingit\cmd\git.exe --version; `
    & C:\prism\tools\onescript\bin\oscript.exe -version; `
    & $env:PRISM_JAVA -version

WORKDIR C:\prism

# Сначала только описание зависимостей — слой с пакетами переживает правки кода.
COPY pyproject.toml uv.lock README.md ./
RUN $dev = @(); if ($env:WITH_DEV -ne '1') { $dev = @('--no-dev') }; `
    uv sync --frozen --no-install-project --python $env:PYTHON_VERSION @dev

COPY . .
RUN $dev = @(); if ($env:WITH_DEV -ne '1') { $dev = @('--no-dev') }; `
    uv sync --frozen --python $env:PYTHON_VERSION @dev; `
    Remove-Item -Recurse -Force C:\uv\cache; `
    prism --help | Out-Null

# Непривилегированный пользователь контейнера: код кандидата не должен бегать под администратором.
USER ContainerUser

ENTRYPOINT ["C:\\venv\\Scripts\\prism.exe"]
CMD ["--help"]
