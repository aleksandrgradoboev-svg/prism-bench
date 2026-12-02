# Старт сервиса agent-docicod (НАШЕ, этап 6д): окружение как у расширения VS Code, конфиг — gen-config.js
# функциями самой сборки, затем `opencode serve`.
#
# Секрет — только из окружения сервиса: LITELLM_API_KEY (opencode читает его сам по {env:LITELLM_API_KEY}).
# Изолированный HOME/APPDATA/TEMP — каталог контейнера C:\run (одноразовый). Рабочие каталоги ходов —
# C:\run\ws\<ход>: адаптер (harness/agents/opencode.py) создаёт и удаляет их командой оболочки сервера — сам
# opencode каталог экземпляра по параметру directory не создаёт (ENOENT, проба 03.12.2026).
$ErrorActionPreference = 'Stop'
$need = 'LITELLM_API_KEY', 'LITELLM_BASE_URL', 'PRISM_NAVIGATOR_URL'
$miss = $need | Where-Object { -not [Environment]::GetEnvironmentVariable($_) }
if ($miss) { throw "agent-docicod: не заданы $($miss -join ', ')" }

$ext = (Get-ChildItem C:\docicod\ext -Directory | Select-Object -First 1).FullName
$exe = Join-Path $ext 'bin\opencode.exe'
$run = 'C:\run'; $home_ = "$run\home"; $ws = "$run\ws"
New-Item -ItemType Directory -Force $home_, $ws, "$run\tmp", "$home_\AppData\Roaming", "$home_\AppData\Local" | Out-Null

# окружение процесса — как у start.cmd стенда и opencode-spawn.ts расширения (release/2.1.x)
$env:USERPROFILE = $home_; $env:HOME = $home_
$env:APPDATA = "$home_\AppData\Roaming"; $env:LOCALAPPDATA = "$home_\AppData\Local"
$env:XDG_CONFIG_HOME = "$home_\.config"; $env:XDG_DATA_HOME = "$home_\.local\share"
$env:XDG_STATE_HOME = "$home_\.local\state"; $env:XDG_CACHE_HOME = "$home_\.cache"
$env:TEMP = "$run\tmp"; $env:TMP = "$run\tmp"
$env:OPENCODE_DISABLE_CLAUDE_CODE = '1'
$env:NO_PROXY = 'localhost,127.0.0.1'
if ($env:PRISM_CA_FILE -and (Test-Path "C:\certs\$env:PRISM_CA_FILE")) {
    Copy-Item "C:\certs\$env:PRISM_CA_FILE" "$home_\ca.pem"; $env:NODE_EXTRA_CA_CERTS = "$home_\ca.pem"
}
# переменные DOCICOD_* — умолчания настроек расширения (docicod.* в VS Code)
$env:DOCICOD_EXT_DIR = $ext; $env:DOCICOD_EXTENSION_PATH = $ext
$env:DOCICOD_KL_THRESHOLD = '20000'; $env:DOCICOD_WALL_WS = $ws; $env:STT_ALLOWED_ROOTS = $ws
$env:DOCICOD_MCP_COMPACT = '1'; $env:DOCICOD_MCP_ULTRA = 'tracker'
$env:DOCICOD_BG_DIR = "$run\tmp\opencode\docicod-bg"
$env:DOCICOD_GOAL_ANCHOR_ENABLED = 'false'
$env:DOCICOD_LOOPGUARD_ENABLED = 'true'; $env:DOCICOD_LOOPGUARD_SOFTLIMIT = '25'
$env:DOCICOD_LOOPGUARD_HARDLIMIT = '100'; $env:DOCICOD_LOOPGUARD_ECHOLIMIT = '3'

$env:BUN_BE_BUN = '1'
$wsCfg = & $exe C:\docicod\gen-config.js $ext $home_
if ($LASTEXITCODE) { throw "gen-config: код $LASTEXITCODE" }
Remove-Item Env:BUN_BE_BUN
$env:OPENCODE_CONFIG = ($wsCfg | Select-Object -Last 1).Trim()

Set-Location $ws
"agent-docicod: $(Get-Content C:\docicod\VERSION), модель $($env:PRISM_DOCICOD_MODEL ?? 'glm-5.3-flash'), навигатор $env:PRISM_NAVIGATOR_URL"
& $exe serve --port 4096 --hostname 0.0.0.0 --print-logs --log-level WARN
exit $LASTEXITCODE
