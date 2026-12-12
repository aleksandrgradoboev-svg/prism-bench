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
# Этап 7б: база — образ учебной платформы стенда (Server Core ltsc2025 + 1cv8t + русские ресурсы + oledlg.dll),
# тот же, что у оценки и навигатора: скрипты скиллов исполняют платформу так же, как у пользователя (проба 7-0).
# Без образа платформы agent-docicod не собирается — он уже предпосылка стенда (docs/stand.md, раздел 6.3).
ARG ONEC_IMAGE=prism-onec-training:8.5.4.2072
FROM ${ONEC_IMAGE}

SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue';"]

ARG PWSH_VERSION=7.6.10
# SHA256 ассета PowerShell-<версия>-win-x64.zip из релиза GitHub (поле digest) — тот же, что у agent-bismarck.
ARG PWSH_SHA256=7d871531806eb1646264e4bbabd9f0c30c23355591bc756bb9909448c29ae166
RUN $url = \"https://github.com/PowerShell/PowerShell/releases/download/v$env:PWSH_VERSION/PowerShell-$env:PWSH_VERSION-win-x64.zip\"; `
    Invoke-WebRequest $url -OutFile C:\pwsh.zip -UseBasicParsing; `
    $got = (Get-FileHash C:\pwsh.zip -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $env:PWSH_SHA256) { throw \"pwsh: SHA256 не сошёлся: $got\" }; `
    Expand-Archive C:\pwsh.zip 'C:\Program Files\PowerShell\7'; Remove-Item C:\pwsh.zip

# ripgrep — поиск opencode (glob, grep, список файлов скилла). Сервер ищет rg.exe в PATH, затем в своём bin, иначе
# качает с GitHub — а контейнеру агента наружу можно только к шлюзу моделей. Без rg в образе glob висел до обрыва хода,
# skill падал «ripgrep archive did not contain executable» (живой ход реалистичного трека 12.12.2026; по бинарю 2.1.44
# — та же версия 15.1.0, что сервер качал бы сам). SHA256 — поле digest ассета релиза = файл .sha256 релиза.
ARG RG_VERSION=15.1.0
ARG RG_SHA256=124510b94b6baa3380d051fdf4650eaa80a302c876d611e9dba0b2e18d87493a
RUN $name = \"ripgrep-$env:RG_VERSION-x86_64-pc-windows-msvc\"; `
    Invoke-WebRequest \"https://github.com/BurntSushi/ripgrep/releases/download/$env:RG_VERSION/$name.zip\" -OutFile C:\rg.zip -UseBasicParsing; `
    $got = (Get-FileHash C:\rg.zip -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $env:RG_SHA256) { throw \"ripgrep: SHA256 не сошёлся: $got\" }; `
    Expand-Archive C:\rg.zip C:\rg-tmp; `
    New-Item -ItemType Directory 'C:\Program Files\ripgrep' | Out-Null; `
    Copy-Item \"C:\rg-tmp\$name\rg.exe\" 'C:\Program Files\ripgrep\rg.exe'; `
    Remove-Item -Recurse -Force C:\rg.zip, C:\rg-tmp; `
    & 'C:\Program Files\ripgrep\rg.exe' --version

# Связка: ext/<каталог расширения>/, VERSION, SHA256 — сверяется до первого запуска.
COPY bundle/ C:/docicod/
COPY gen-config.js entry.ps1 C:/docicod/
RUN $exe = (Get-ChildItem C:\docicod\ext -Directory | Select-Object -First 1).FullName + '\bin\opencode.exe'; `
    $want = (Get-Content C:\docicod\SHA256 -Raw).Trim(); `
    $got = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $want) { throw \"opencode.exe: SHA256 $got, а в связке $want\" }; `
    & $exe --version

ENV PATH="C:\Program Files\PowerShell\7;C:\Program Files\ripgrep;C:\Windows\system32;C:\Windows;C:\Windows\System32\WindowsPowerShell\v1.0"
# Реестр проекта для скриптов скиллов (формат cc-1c-skills): автопоиск платформы в них знает только
# 1cv8\*\bin\1cv8.exe, учебную 1cv8t.exe находит лишь v8path. Адаптер кладёт файл в каталог хода вместе со
# слоем скиллов (agents/docicod.yaml, skills.v8_project) — так платформу указывает и пользователь.
RUN $exe = Get-ChildItem 'C:\Program Files (x86)\1cv8t' -Recurse -Filter 1cv8t.exe | Select-Object -First 1; `
    if (-not $exe) { throw '1cv8t.exe нет — образ собран не на учебной платформе (ONEC_IMAGE)' }; `
    $json = @{ v8path = $exe.FullName } | ConvertTo-Json; `
    [IO.File]::WriteAllText('C:\docicod\v8-project.json', $json, (New-Object Text.UTF8Encoding $false)); `
    $json
# C:\run — HOME сервера и рабочие каталоги ходов; ContainerUser должен в нём писать.
RUN New-Item -ItemType Directory C:\run | Out-Null; icacls C:\run /grant 'BUILTIN\Users:(OI)(CI)M' | Out-Null
USER ContainerUser
EXPOSE 4096
ENTRYPOINT ["C:\\Program Files\\PowerShell\\7\\pwsh.exe", "-NoLogo", "-NoProfile", "-File", "C:\\docicod\\entry.ps1"]
