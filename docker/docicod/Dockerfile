# escape=`
# Контекст сборки — docker/docicod/ (связка не попадает в контекст образа харнесса).
# Агент «DoC&coD» (НАШЕ, этап 6д): сервер opencode с конфигом, плагинами и агентами расширения DoC&coD —
# сменный слой испытуемого «агент», сервис agent-docicod. Расширение приносит пользователь:
#
#   pwsh docker/docicod/prepare.ps1 -ExtDir <каталог расширения VS Code>   (или -Vsix <файл>)
#   docker compose build agent-docicod
#   docker compose up -d navigator agent-docicod
#
# Проба 03.12.2026: DoC&coD 2.1.44 (opencode 1.19.4) в Server Core работает от ContainerUser — агенты, плагины,
# навигатор по MCP. VS Code не нужен: расширение только запускает `opencode serve` и пишет конфиг (entry.ps1).
FROM mcr.microsoft.com/windows/servercore:ltsc2025

SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue';"]

ARG PWSH_VERSION=7.6.10
# SHA256 ассета PowerShell-<версия>-win-x64.zip из релиза GitHub (поле digest) — тот же, что у agent-bismarck.
ARG PWSH_SHA256=7d871531806eb1646264e4bbabd9f0c30c23355591bc756bb9909448c29ae166
RUN $url = \"https://github.com/PowerShell/PowerShell/releases/download/v$env:PWSH_VERSION/PowerShell-$env:PWSH_VERSION-win-x64.zip\"; `
    Invoke-WebRequest $url -OutFile C:\pwsh.zip -UseBasicParsing; `
    $got = (Get-FileHash C:\pwsh.zip -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $env:PWSH_SHA256) { throw \"pwsh: SHA256 не сошёлся: $got\" }; `
    Expand-Archive C:\pwsh.zip 'C:\Program Files\PowerShell\7'; Remove-Item C:\pwsh.zip

# Связка: ext/<каталог расширения>/, VERSION, SHA256 — сверяется до первого запуска.
COPY bundle/ C:/docicod/
COPY gen-config.js entry.ps1 C:/docicod/
RUN $exe = (Get-ChildItem C:\docicod\ext -Directory | Select-Object -First 1).FullName + '\bin\opencode.exe'; `
    $want = (Get-Content C:\docicod\SHA256 -Raw).Trim(); `
    $got = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $want) { throw \"opencode.exe: SHA256 $got, а в связке $want\" }; `
    & $exe --version

ENV PATH="C:\Program Files\PowerShell\7;C:\Windows\system32;C:\Windows;C:\Windows\System32\WindowsPowerShell\v1.0"
# C:\run — HOME сервера и рабочие каталоги ходов; ContainerUser должен в нём писать.
RUN New-Item -ItemType Directory C:\run | Out-Null; icacls C:\run /grant 'BUILTIN\Users:(OI)(CI)M' | Out-Null
USER ContainerUser
EXPOSE 4096
ENTRYPOINT ["C:\\Program Files\\PowerShell\\7\\pwsh.exe", "-NoLogo", "-NoProfile", "-File", "C:\\docicod\\entry.ps1"]
