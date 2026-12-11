# escape=`n# Образ внешних CLI-агентов (НАШЕ, 11.12.2026): харнесс поверх учебной платформы + PowerShell 7 —
# та же среда исполнения, что у agent-docicod (docker/docicod/Dockerfile): скрипты скиллов слоя зовут
# 1cv8t.exe и pwsh. Сами CLI в образ не входят — их runtime монтируется томом (work/agent-runtimes).
#   docker compose build harness-onec harness-cli
ARG BASE_IMAGE=prism-harness-onec:dev
FROM ${BASE_IMAGE}
USER ContainerAdministrator

SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue';"]

ARG PWSH_VERSION=7.6.10
ARG PWSH_SHA256=7d871531806eb1646264e4bbabd9f0c30c23355591bc756bb9909448c29ae166
RUN $url = \"https://github.com/PowerShell/PowerShell/releases/download/v$env:PWSH_VERSION/PowerShell-$env:PWSH_VERSION-win-x64.zip\"; `
    Invoke-WebRequest $url -OutFile C:\pwsh.zip -UseBasicParsing; `
    $got = (Get-FileHash C:\pwsh.zip -Algorithm SHA256).Hash.ToLower(); `
    if ($got -ne $env:PWSH_SHA256) { throw \"pwsh: SHA256 не сошёлся: $got\" }; `
    Expand-Archive C:\pwsh.zip 'C:\Program Files\PowerShell\7'; Remove-Item C:\pwsh.zip

# реестр проекта cc-1c-skills: путь к 1cv8t учебной платформы — как C:\docicod\v8-project.json у DoC&coD
RUN $exe = Get-ChildItem 'C:\Program Files (x86)\1cv8t' -Recurse -Filter 1cv8t.exe | Select-Object -First 1; `
    if (-not $exe) { throw '1cv8t.exe нет — BASE_IMAGE собран не на учебной платформе' }; `
    New-Item -ItemType Directory -Force C:\cli | Out-Null; `
    $json = @{ v8path = $exe.FullName } | ConvertTo-Json; `
    [IO.File]::WriteAllText('C:\cli\v8-project.json', $json, (New-Object Text.UTF8Encoding $false)); `
    $json

# pwsh 7 — первым в PATH, как у agent-docicod
RUN $p = [Environment]::GetEnvironmentVariable('Path', 'Machine'); `
    [Environment]::SetEnvironmentVariable('Path', 'C:\Program Files\PowerShell\7;' + $p, 'Machine')
USER ContainerUser
