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
