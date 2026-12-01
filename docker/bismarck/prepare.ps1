# Связка Бисмарка для образа docker/agent-bismarck.Dockerfile (НАШЕ, этап 6в).
#
# Бисмарк приносит пользователь — как дистрибутив учебной 1С: в репозитории призмы нет ни его кода, ни бинаря.
# Скрипт берёт тег выпуска из локального клона репозитория Бисмарка и собирает сервер под Windows:
#
#   pwsh docker/bismarck/prepare.ps1 -Repo C:\path\to\bismarck -Tag v0.1.26
#   docker compose build agent-bismarck
#
# Выход — docker/bismarck/bundle/ (вне git): bismarck.exe, skills/, agents/, VERSION, SHA256.
# Нужны git и Go той версии, что требует go.mod выпуска (vendor в репозитории — сеть не нужна).
param(
    [Parameter(Mandatory)] [string] $Repo,
    [Parameter(Mandatory)] [string] $Tag
)
$ErrorActionPreference = 'Stop'
$out = Join-Path $PSScriptRoot 'bundle'
$src = Join-Path ([IO.Path]::GetTempPath()) "prism-bismarck-$Tag"

if (-not (git -C $Repo rev-parse --verify --quiet "refs/tags/$Tag")) { throw "в $Repo нет тега $Tag" }
if (Test-Path $src) { Remove-Item -Recurse -Force $src }
if (Test-Path $out) { Remove-Item -Recurse -Force $out }
New-Item -ItemType Directory -Force $src, $out | Out-Null

git -C $Repo archive $Tag | tar -x -C $src
if ($LASTEXITCODE) { throw "git archive ${Tag}: код $LASTEXITCODE" }

Push-Location $src
try {
    $env:GOFLAGS = '-mod=vendor'; $env:GOTOOLCHAIN = 'local'; $env:CGO_ENABLED = '0'
    $env:GOOS = 'windows'; $env:GOARCH = 'amd64'
    go build -trimpath -ldflags "-s -w -X main.version=$Tag" -o (Join-Path $out 'bismarck.exe') ./cmd/bismarck
    if ($LASTEXITCODE) { throw "go build: код $LASTEXITCODE" }
} finally {
    Pop-Location
    Remove-Item Env:GOOS, Env:GOARCH -ErrorAction SilentlyContinue
}
Copy-Item (Join-Path $src 'skills') (Join-Path $out 'skills') -Recurse
Copy-Item (Join-Path $src 'agents') (Join-Path $out 'agents') -Recurse
$commit = git -C $Repo rev-list -n 1 $Tag
$sha = (Get-FileHash (Join-Path $out 'bismarck.exe') -Algorithm SHA256).Hash.ToLower()
Set-Content (Join-Path $out 'VERSION') "$Tag $commit" -Encoding ascii -NoNewline
Set-Content (Join-Path $out 'SHA256') $sha -Encoding ascii -NoNewline
Remove-Item -Recurse -Force $src
"связка: $out — $Tag ($($commit.Substring(0, 12))), bismarck.exe sha256 $sha"
