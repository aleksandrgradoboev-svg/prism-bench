# Индексатор навигатора gyrfalcon: по выгрузке на задачу (C:\nav\src\<задача>) собирает C:\nav\idx\<задача>.db.
# Одноразовый запуск (сервис navigator-index в compose.yaml). Индекс пересобирается всегда: сборка по синтетической
# выгрузке задачи занимает доли секунды, а «свежий ли старый индекс» здесь проверять дороже, чем собрать заново.
$ErrorActionPreference = 'Stop'
$src = 'C:\nav\src'; $idx = 'C:\nav\idx'
if (-not (Test-Path $src)) { throw "нет $src — сначала: docker compose run --rm harness-onec nav-src" }
New-Item -ItemType Directory -Force $idx | Out-Null
Get-ChildItem $idx -Filter '*.db*' | Remove-Item -Force
$dirs = Get-ChildItem $src -Directory
if (-not $dirs) { throw "в $src нет выгрузок задач" }
$failed = @()
foreach ($d in $dirs) {
    & C:\gyrfalcon\gyrfalcon.exe build $d.FullName --out (Join-Path $idx "$($d.Name).db") | Out-Null
    if ($LASTEXITCODE -ne 0) { $failed += $d.Name }
}
Write-Output "индексов собрано: $($dirs.Count - $failed.Count) из $($dirs.Count)"
if ($failed) { throw "не собрались: $($failed -join ', ')" }
