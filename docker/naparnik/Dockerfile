# escape=`
# Контекст сборки — docker/naparnik/.
# Шлюз к «1С:Напарнику» (НАШЕ, этап 6г): dsdred/1c-naparnik-admin (MIT) — публичный API Напарника
# (code.1c.ai) под OpenAI-протоколом, с клиентскими инструментами в обе стороны. Для призмы Напарник —
# модель канала openai_compat (generation/models.yaml), её гоняет встроенный цикл с инструментами стенда.
#
#   docker compose build naparnik-gw
#   docker compose up -d naparnik-gw          # ключ: NAPARNIK_API_KEY в окружении
FROM mcr.microsoft.com/windows/servercore:ltsc2025

SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue';"]

ARG GW_VERSION=1.11.1
# SHA256 из SHA256SUMS релиза (совпадает с полем digest ассета GitHub).
ARG GW_SHA256=a7d9ed0ab19126929a3360eda26b1940e6b96b541488ca61aeb0dc975ed3eac8
RUN $url = \"https://github.com/dsdred/1c-naparnik-admin/releases/download/v$env:GW_VERSION/naparnik-admin-$env:GW_VERSION-windows-x64.exe\"; `
    New-Item -ItemType Directory C:\gw | Out-Null; `
    Invoke-WebRequest $url -OutFile C:\gw\naparnik-admin.exe -UseBasicParsing; `
    $got = (Get-FileHash C:\gw\naparnik-admin.exe -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $env:GW_SHA256) { throw \"naparnik-admin: SHA256 не сошёлся: $got\" }; `
    & C:\gw\naparnik-admin.exe version

COPY entry.ps1 C:/gw/entry.ps1
# C:\data — база шлюза (SQLite, мастер-ключ); пересоздаётся при каждом старте контейнера.
RUN New-Item -ItemType Directory C:\data | Out-Null; icacls C:\data /grant 'BUILTIN\Users:(OI)(CI)M' | Out-Null
USER ContainerUser
EXPOSE 47831
ENTRYPOINT ["powershell", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "C:\\gw\\entry.ps1"]
