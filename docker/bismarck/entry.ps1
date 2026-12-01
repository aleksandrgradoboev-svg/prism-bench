# Старт сервиса agent-bismarck (НАШЕ, этап 6в): конфиг из шаблона + окружения, пользователь стенда, serve.
#
# Секреты только из окружения сервиса и только в каталог контейнера C:\run (одноразовый):
#   LITELLM_API_KEY      — ключ модели пользователя стенда (llm-keys.json)
#   PRISM_BISMARCK_KEY   — ключ входа пользователя стенда; в users.json — только его SHA-256, как у Бисмарка
# Скиллы и роли копируются из образа в C:\run: песочнице AppContainer сервер выдаёт чтение каталога скиллов
# (icacls), на томе это не работает (проба 01.12.2026).
$ErrorActionPreference = 'Stop'
$run = 'C:\run'
$need = 'LITELLM_API_KEY', 'PRISM_BISMARCK_KEY', 'LITELLM_BASE_URL', 'PRISM_NAVIGATOR_URL'
$miss = $need | Where-Object { -not [Environment]::GetEnvironmentVariable($_) }
if ($miss) { throw "agent-bismarck: не заданы $($miss -join ', ')" }

New-Item -ItemType Directory -Force $run, "$run\workspaces\prism", "$run\local" | Out-Null
Copy-Item C:\bismarck\skills "$run\skills" -Recurse -Force
Copy-Item C:\bismarck\agents "$run\agents" -Recurse -Force
$ca = ''
if ($env:PRISM_CA_FILE -and (Test-Path "C:\certs\$env:PRISM_CA_FILE")) {
    Copy-Item "C:\certs\$env:PRISM_CA_FILE" "$run\ca.pem"; $ca = 'ca.pem'
}

$vars = @{
    MODEL = ($env:PRISM_BISMARCK_MODEL ?? 'glm-5.3-flash'); LITELLM_BASE_URL = $env:LITELLM_BASE_URL
    CA_FILE = $ca; NAV_URL = $env:PRISM_NAVIGATOR_URL; NAV_INDEX = ($env:PRISM_BISMARCK_NAV_INDEX ?? 'B1')
}
$cfg = Get-Content C:\bismarck\bismarck.json.tmpl -Raw -Encoding utf8
foreach ($k in $vars.Keys) { $cfg = $cfg.Replace('${' + $k + '}', ($vars[$k] -replace '\\', '\\')) }
$utf8 = [Text.UTF8Encoding]::new($false)
[IO.File]::WriteAllText("$run\bismarck.json", $cfg, $utf8)

$login = $env:PRISM_BISMARCK_LOGIN ?? 'prism'
$sha = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($env:PRISM_BISMARCK_KEY))).ToLower()
$users = @{ users = @(@{ login = $login; name = 'Стенд prism-bench'; keySha256 = $sha; projects = @('prism'); admin = $true }) }
[IO.File]::WriteAllText("$run\users.json", ($users | ConvertTo-Json -Depth 5), $utf8)
[IO.File]::WriteAllText("$run\llm-keys.json", (@{ $login = $env:LITELLM_API_KEY } | ConvertTo-Json), $utf8)

Set-Location $run
"agent-bismarck: $(Get-Content C:\bismarck\VERSION), модель $($vars.MODEL), навигатор $($vars.NAV_URL)"
& C:\bismarck\bismarck.exe serve -config "$run\bismarck.json"
exit $LASTEXITCODE
