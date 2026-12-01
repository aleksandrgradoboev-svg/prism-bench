# escape=`
# Контекст сборки — docker/bismarck/ (связка не попадает в контекст образа харнесса).
# Агент «Бисмарк» (НАШЕ, этап 6в): сервер Бисмарка — сменный слой испытуемого «агент», сервис agent-bismarck.
# Бисмарк приносит пользователь (как дистрибутив 1С): связку собирает docker/bismarck/prepare.ps1 из тега выпуска.
#
#   pwsh docker/bismarck/prepare.ps1 -Repo <клон bismarck> -Tag v0.1.26
#   docker compose build agent-bismarck
#   docker compose up -d navigator agent-bismarck
#
# Проба 01.12.2026: сервер v0.1.26 в Server Core работает целиком — вход, сессии, навигатор по MCP и песочница
# AppContainer (от ContainerUser, без прав администратора). Оболочка Бисмарка рассчитана на PowerShell 7.
FROM mcr.microsoft.com/windows/servercore:ltsc2025

SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue';"]

ARG PWSH_VERSION=7.6.10
# SHA256 ассета PowerShell-<версия>-win-x64.zip из релиза GitHub (поле digest).
ARG PWSH_SHA256=7d871531806eb1646264e4bbabd9f0c30c23355591bc756bb9909448c29ae166
RUN $url = \"https://github.com/PowerShell/PowerShell/releases/download/v$env:PWSH_VERSION/PowerShell-$env:PWSH_VERSION-win-x64.zip\"; `
    Invoke-WebRequest $url -OutFile C:\pwsh.zip -UseBasicParsing; `
    $got = (Get-FileHash C:\pwsh.zip -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $env:PWSH_SHA256) { throw \"pwsh: SHA256 не сошёлся: $got\" }; `
    Expand-Archive C:\pwsh.zip 'C:\Program Files\PowerShell\7'; Remove-Item C:\pwsh.zip; `
    & 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -Command '$PSVersionTable.PSVersion.ToString()'

# Связка: bismarck.exe, skills/, agents/, VERSION, SHA256 — сверяется до первого запуска.
COPY bundle/ C:/bismarck/
COPY bismarck.json.tmpl entry.ps1 C:/bismarck/
RUN $want = (Get-Content C:\bismarck\SHA256 -Raw).Trim(); `
    $got = (Get-FileHash C:\bismarck\bismarck.exe -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $want) { throw \"bismarck.exe: SHA256 $got, а в связке $want\" }; `
    & C:\bismarck\bismarck.exe version

ENV PATH="C:\Program Files\PowerShell\7;C:\Windows\system32;C:\Windows;C:\Windows\System32\WindowsPowerShell\v1.0"
# C:\run — рабочий каталог сервера (конфиг, ключи, проекты); ContainerUser должен в нём писать.
RUN New-Item -ItemType Directory C:\run | Out-Null; icacls C:\run /grant 'BUILTIN\Users:(OI)(CI)M' | Out-Null
USER ContainerUser
EXPOSE 8443
ENTRYPOINT ["C:\\Program Files\\PowerShell\\7\\pwsh.exe", "-NoLogo", "-NoProfile", "-File", "C:\\bismarck\\entry.ps1"]
