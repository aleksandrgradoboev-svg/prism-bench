# Связка DoC&coD для образа docker/docicod/Dockerfile (НАШЕ, этап 6д).
#
# DoC&coD приносит пользователь — как дистрибутив учебной 1С: в репозитории призмы нет ни его кода, ни бинарей.
# Источник — установленное расширение VS Code (каталог docicod.docicod-vscode-<версия>) или его VSIX:
#
#   pwsh docker/docicod/prepare.ps1 -ExtDir "$env:USERPROFILE\.vscode\extensions\docicod.docicod-vscode-2.1.44"
#   pwsh docker/docicod/prepare.ps1 -Vsix C:\path\docicod-vscode-2.1.44.vsix
#   docker compose build agent-docicod
#
# Выход — docker/docicod/bundle/ (вне git): ext/<каталог расширения>/, VERSION, SHA256 (opencode.exe).
[CmdletBinding(DefaultParameterSetName = 'dir')]
param(
    [Parameter(Mandatory, ParameterSetName = 'dir')] [string] $ExtDir,
    [Parameter(Mandatory, ParameterSetName = 'vsix')] [string] $Vsix
)
$ErrorActionPreference = 'Stop'
$out = Join-Path $PSScriptRoot 'bundle'
if (Test-Path $out) { Remove-Item -Recurse -Force $out }
New-Item -ItemType Directory -Force "$out\ext" | Out-Null

$tmp = $null
if ($Vsix) {
    $tmp = Join-Path ([IO.Path]::GetTempPath()) "prism-docicod-$([guid]::NewGuid().ToString('n').Substring(0, 8))"
    Expand-Archive $Vsix $tmp   # VSIX — zip; само расширение — в extension/
    $ExtDir = Join-Path $tmp 'extension'
}
try {
$pkg = Get-Content (Join-Path $ExtDir 'package.json') -Raw -Encoding utf8 | ConvertFrom-Json
if ($pkg.name -ne 'docicod-vscode') { throw "$ExtDir — не DoC&coD (package.json name=$($pkg.name))" }
$exe = Join-Path $ExtDir 'bin\opencode.exe'
if (-not (Test-Path $exe)) { throw "в сборке нет bin\opencode.exe — нужна сборка для Windows x64" }

$name = "$($pkg.publisher).$($pkg.name)-$($pkg.version)"   # как каталог расширения у VS Code
Copy-Item $ExtDir (Join-Path $out "ext\$name") -Recurse
} finally {
    if ($tmp -and (Test-Path $tmp)) { Remove-Item -Recurse -Force $tmp }   # распакованный VSIX — и при сбое
}
$exe = Join-Path $out "ext\$name\bin\opencode.exe"   # версия и хэш — с копии в связке (VSIX уже удалён)

$oc = (& $exe --version 2>$null | Select-Object -Last 1).Trim()
$sha = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLower()
Set-Content (Join-Path $out 'VERSION') "docicod $($pkg.version) opencode $oc" -Encoding ascii -NoNewline
Set-Content (Join-Path $out 'SHA256') $sha -Encoding ascii -NoNewline
"связка: $out — DoC&coD $($pkg.version), opencode $oc, opencode.exe sha256 $sha"
