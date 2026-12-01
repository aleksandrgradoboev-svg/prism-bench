# Старт шлюза к Напарнику (НАШЕ, этап 6г): чистая база, ключ Напарника, токен для харнесса, serve.
#
# NAPARNIK_API_KEY        — ключ API Напарника (code.1c.ai) — только из окружения, в образ и на хост не пишется;
# NAPARNIK_DENY_TOOLS     — через запятую: серверные инструменты Напарника, которым шлюз ответит rejected
#                           (рука «без ИТС»); пусто — все разрешены (Напарник как есть);
# C:\shared\gateway.token — токен шлюза для харнесса (том ./work/naparnik): выпускается при каждом старте,
#                           CLI шлюза задать своё значение не даёт. Токен открывает только этот шлюз в сети стенда.
$ErrorActionPreference = 'Stop'
if (-not $env:NAPARNIK_API_KEY) { throw 'naparnik-gw: не задан NAPARNIK_API_KEY' }
$exe = 'C:\gw\naparnik-admin.exe'
$cfg = 'C:\data\config.yaml'
Get-ChildItem C:\data -Force | Remove-Item -Recurse -Force

$rules = ''
if ($env:NAPARNIK_DENY_TOOLS) {
    $rules = "server_tool_rules:`n" + (($env:NAPARNIK_DENY_TOOLS -split ',' | Where-Object { $_.Trim() } |
        ForEach-Object { "  $($_.Trim()): false" }) -join "`n")
}
@"
data_dir: C:/data
upstream_base: https://code.1c.ai/public/v1
model_id: naparnik
conversation_defaults:
  ui_language: ru
  programming_language: 1c
  script_language: ru
$rules
listeners:
  - addr: 0.0.0.0:47831
    kind: gateway
  - addr: 127.0.0.1:47830
    kind: admin
stream_mode: final
auto_compact_at: 0.85
budget_poll_interval: 5m
session_ttl: 2h
request_timeout: 10m
"@ | Set-Content $cfg -Encoding ascii

& $exe -config $cfg key add -name prism -key $env:NAPARNIK_API_KEY | Out-Null
if ($LASTEXITCODE) { throw "naparnik-gw: key add — код $LASTEXITCODE" }
$out = & $exe -config $cfg token create -key-id 1 -name prism -provider openai
if ($LASTEXITCODE) { throw "naparnik-gw: token create — код $LASTEXITCODE" }
$token = ($out | Select-Object -Last 1).Trim()
if ($token.Length -lt 16) { throw 'naparnik-gw: токен не получен' }
New-Item -ItemType Directory -Force C:\shared | Out-Null
[IO.File]::WriteAllText('C:\shared\gateway.token', $token)
"naparnik-gw: $(& $exe version); запрещены: $(if ($env:NAPARNIK_DENY_TOOLS) { $env:NAPARNIK_DENY_TOOLS } else { 'нет' })"
& $exe -config $cfg serve
exit $LASTEXITCODE
