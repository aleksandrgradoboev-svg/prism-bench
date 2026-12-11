# Индексатор навигатора gyrfalcon (одноразовый запуск, сервис navigator-index в compose.yaml).
#
# Синтетические задачи: по выгрузке на задачу (C:\nav\src\<задача>) собирает C:\nav\idx\<задача>.db. Пересборка
# всегда: по синтетической выгрузке это доли секунды, а «свежий ли старый индекс» проверять дороже, чем собрать.
#
# Реалистичный трек (НАШЕ, 11.12.2026): выгрузка базы из DT (C:\nav\real\<имя>, prism real-nav-src) →
# C:\nav\idx\<имя>.db. Индекс типовой БП собирается минутами, поэтому пересобирается только при смене выгрузки:
# рядом с индексом — <имя>.source.json (копия отметки выгрузки), совпала — индекс прежний. Индексы реалистичного
# трека пересборка синтетики не стирает; выгрузка без отметки source.json (недовыгрузка) не индексируется.
$ErrorActionPreference = 'Stop'
$src = 'C:\nav\src'; $real = 'C:\nav\real'; $idx = 'C:\nav\idx'
New-Item -ItemType Directory -Force $idx | Out-Null

$realDirs = @(if (Test-Path $real) { Get-ChildItem $real -Directory })
$synthDirs = @(if (Test-Path $src) { Get-ChildItem $src -Directory })
if (-not $realDirs -and -not $synthDirs) {
    throw "нет выгрузок: $src (docker compose run --rm harness-onec nav-src) и $real (… real-nav-src)"
}
$clash = @($synthDirs.Name | Where-Object { $realDirs.Name -contains $_ })
if ($clash) { throw "имя проекта и у синтетической задачи, и у базы: $($clash -join ', ')" }

# снести всё, кроме индексов реалистичного трека с живой выгрузкой
$keep = @($realDirs | ForEach-Object { "$($_.Name).db"; "$($_.Name).source.json" })
Get-ChildItem $idx -File | Where-Object { $keep -notcontains $_.Name -and ($_.Name -like '*.db*' -or $_.Name -like '*.source.json') } |
    Remove-Item -Force

$failed = @(); $built = 0
foreach ($d in $synthDirs) {
    & C:\gyrfalcon\gyrfalcon.exe build $d.FullName --out (Join-Path $idx "$($d.Name).db") | Out-Null
    if ($LASTEXITCODE -ne 0) { $failed += $d.Name } else { $built++ }
}
foreach ($d in $realDirs) {
    $mark = Join-Path $d.FullName 'source.json'
    $db = Join-Path $idx "$($d.Name).db"
    $copy = Join-Path $idx "$($d.Name).source.json"
    if (-not (Test-Path $mark)) { $failed += "$($d.Name) (нет source.json — выгрузка не завершена)"; continue }
    if ((Test-Path $db) -and (Test-Path $copy) -and
        ((Get-Content $mark -Raw) -eq (Get-Content $copy -Raw))) {
        Write-Output "$($d.Name): индекс актуален"
        continue
    }
    Get-ChildItem $idx -File -Filter "$($d.Name).db*" | Remove-Item -Force
    Remove-Item $copy -Force -ErrorAction SilentlyContinue
    $t = Get-Date
    & C:\gyrfalcon\gyrfalcon.exe build $d.FullName --out $db | Out-Null
    if ($LASTEXITCODE -ne 0) { $failed += $d.Name; continue }
    Copy-Item $mark $copy
    $built++
    Write-Output ("{0}: индекс собран за {1:N0} с" -f $d.Name, ((Get-Date) - $t).TotalSeconds)
}
Write-Output "индексов собрано: $built; выгрузок: синтетических $($synthDirs.Count), баз $($realDirs.Count)"
if ($failed) { throw "не собрались: $($failed -join ', ')" }
