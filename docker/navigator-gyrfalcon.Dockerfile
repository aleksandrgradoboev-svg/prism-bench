# escape=`
# Навигатор gyrfalcon (MCP по Streamable HTTP) — сменный слой испытуемого «модель + MCP».
# Призма собирает образ из РЕЛИЗНОГО бинаря закреплённой версии со сверкой хэша; репозиторий gyrfalcon не
# меняется. Любой другой MCP-навигатор подключается так же: свой Dockerfile здесь + файл в navigators/.
#
#   docker compose build navigator
#   docker compose run --rm harness-onec nav-src       # выгрузки задач → work/nav/src (нужна платформа)
#   docker compose run --rm navigator-index            # gyrfalcon build по каждой → work/nav/idx
#   docker compose up -d navigator                     # serve --index-dir, http://navigator:8788/mcp
#
# Бинарь — самодостаточный Rust, Server Core для него с запасом; база та же, что у остальных образов
# стенда (уже в кэше, отдельной загрузки нет).
FROM mcr.microsoft.com/windows/servercore:ltsc2025

SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue';"]

ARG GYRFALCON_VERSION=0.1.27
# SHA256 ассета gyrfalcon-v<версия>-windows-x64.exe из релиза (поле digest GitHub).
ARG GYRFALCON_SHA256=5fea58c217fc7233d3e8ac05c5d5fb2c78a171506d58752ed647ebafd490ba3c

# С 0.1.27 CRT вшит статически — VC++ Redistributable не нужен (до 0.1.26 exe падал 0xC0000135 без
# VCRUNTIME140.dll). Самодостаточность проверяет --version ниже: на чистом Server Core он и есть проба.
# Индекс схемы 8 (вид регистра накопления): индексы прежних версий пересобрать — navigator-index.

RUN $url = \"https://github.com/aleksandrgradoboev-svg/gyrfalcon/releases/download/v$env:GYRFALCON_VERSION/gyrfalcon-v$env:GYRFALCON_VERSION-windows-x64.exe\"; `
    New-Item -ItemType Directory -Force C:\gyrfalcon | Out-Null; `
    Invoke-WebRequest $url -OutFile C:\gyrfalcon\gyrfalcon.exe -UseBasicParsing; `
    $got = (Get-FileHash C:\gyrfalcon\gyrfalcon.exe -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $env:GYRFALCON_SHA256) { throw \"gyrfalcon: SHA256 не сошёлся: $got\" }; `
    $v = & C:\gyrfalcon\gyrfalcon.exe --version; `
    if ($LASTEXITCODE -ne 0) { throw \"gyrfalcon --version: код $LASTEXITCODE\" }; `
    $v

# Индексатор: по выгрузке на задачу (C:\nav\src\<задача>) — индекс C:\nav\idx\<задача>.db; имя файла и есть
# имя проекта для инструментов (параметр project, его подставляет провайдер призмы, модели он не виден).
COPY docker/navigator-index.ps1 C:/gyrfalcon/navigator-index.ps1

ENV PATH="C:\gyrfalcon;C:\Windows\system32;C:\Windows;C:\Windows\System32\WindowsPowerShell\v1.0"
USER ContainerUser
EXPOSE 8788

# Профиль analysis — «как есть», каким его получает разработчик (решение 01.12.2026); узкие наборы —
# отдельные испытуемые этапа 6. Только чтение: --auto-update и --allow-rebuild не включаются.
ENTRYPOINT ["C:\\gyrfalcon\\gyrfalcon.exe"]
CMD ["serve", "--index-dir", "C:\\nav\\idx", "--http", "--bind", "0.0.0.0", "--port", "8788", "--profile", "analysis"]
