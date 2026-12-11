<#
.SYNOPSIS
  Start WEAVE on this machine: knowledge database, optional OPA, then the console.

.EXAMPLE
  .\scripts\run-weave.ps1 -Setup          # first time: install, models, sandbox images, clone cells, graphs, design docs
  .\scripts\run-weave.ps1                 # every day: start Postgres, apply migrations, open the console
  .\scripts\run-weave.ps1 -Ingest         # also re-index the repos (incremental) before starting
  .\scripts\run-weave.ps1 -Opa            # use the OPA policy engine instead of the Python one
#>
param(
    [switch]$Setup,   # first-time steps (safe to repeat: nothing is overwritten)
    [switch]$Ingest,  # re-index rag_sources.toml before starting (only changed files are embedded)
    [switch]$Opa,     # start OPA and set WEAVE_POLICY_ENGINE=opa (fails closed if OPA goes down)
    [int]$Port = 8765,
    [string]$Cells = "cells.rw-weave.toml"   # the live cells: RW-WEAVE-PROD-TEST auth-service and data-pipeline
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$env:UV_PROJECT_ENVIRONMENT = "C:\weave-data\venv"   # the venv lives outside OneDrive
$env:WEAVE_CELLS = (Resolve-Path $Cells).Path
Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue

function Step($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }
function Run($exe, [string[]]$argv) {
    & $exe @argv
    if ($LASTEXITCODE -ne 0) { throw "'$exe $($argv -join ' ')' failed with exit code $LASTEXITCODE" }
}
function Weave([string[]]$argv) { Run "uv" (@("run", "--no-sync", "python", "-m", "weave") + $argv) }

Step "Checking tools"
foreach ($tool in "uv", "docker", "git") {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not installed or not on PATH" }
}
if (-not $env:ANTHROPIC_API_KEY -and -not (Get-Command claude -ErrorAction SilentlyContinue)) {
    throw "No model backend: install Claude Code (the 'claude' CLI) or set ANTHROPIC_API_KEY"
}
if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    Write-Warning "gh (GitHub CLI) not found: G3 cannot open or track pull requests for GitHub cells"
} else {
    & gh auth status *> $null
    if ($LASTEXITCODE -ne 0) { Write-Warning "gh is not logged in: run 'gh auth login' before a change reaches G3" }
}
& docker info *> $null
if ($LASTEXITCODE -ne 0) { throw "Docker is not running: start Docker Desktop (needed for Postgres and the code sandbox)" }

if ($Setup) {
    Step "Installing Python dependencies"
    Run "uv" @("sync")
    Step "Building the sandbox images that run agent-written code"
    & docker image inspect weave-sandbox:py312 *> $null
    if ($LASTEXITCODE -ne 0) { Run "docker" @("build", "-t", "weave-sandbox:py312", "sandbox/") } else { Write-Host "weave-sandbox:py312 already built" }
    # A cell whose tests need packages gets its own image with them installed (the sandbox has no network at run time).
    $cellList = uv run --no-sync python -c "import json; from weave.cell import cells; print(json.dumps([{'id': k, 'url': c.get('url', ''), 'image': c.get('sandbox_image', ''), 'branch': c.get('base_branch', 'main')} for k, c in cells.all_cells().items()]))" | ConvertFrom-Json
    foreach ($c in $cellList) {
        if ($c.image -eq "weave-sandbox:py312" -or -not $c.url) { continue }
        $tmp = "C:\weave-data\tmp\sandbox-$($c.id)"   # not %TEMP%: its 8.3 short name trips Remove-Item
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
        Run "git" @("clone", "-q", "--depth", "1", "--branch", $c.branch, "--", $c.url, $tmp)
        Run "docker" @("build", "-q", "-t", $c.image, "-f", "sandbox/Dockerfile.requirements", $tmp)
        Remove-Item -LiteralPath $tmp -Recurse -Force
        Write-Host "$($c.image) built from $($c.url)"
    }
    Step "Creating the knowledge-database password (kept if it exists)"
    Weave @("rag-secret")
}

Step "Starting Postgres + pgvector (127.0.0.1 only)"
Run "docker" @("compose", "up", "-d", "postgres")
$deadline = (Get-Date).AddSeconds(90)
do {
    Start-Sleep -Seconds 2
    $health = (& docker inspect -f "{{.State.Health.Status}}" weave-knowledge-postgres-1 2>$null)
} until ($health -eq "healthy" -or (Get-Date) -gt $deadline)
if ($health -ne "healthy") { throw "Postgres did not become healthy in 90 s (status: $health)" }

Step "Applying knowledge-database migrations"
Weave @("rag-migrate")

if ($Setup) {
    Step "Downloading the local embedding and re-ranking models (once, about 2.4 GB)"
    Weave @("rag-fetch-models")
    Step "Cloning the GitHub cells, building their code graphs and running their tests in the sandbox"
    Weave @("cells-clone")
    Step "Importing each cell's docs/DESIGN.md as a design doc"
    Run "uv" @("run", "--no-sync", "python", "scripts/import_design_docs.py")
    Weave @("rag-designs-sync")
}
if ($Setup -or $Ingest) {
    Step "Indexing the repos for RAG (only changed files)"
    Weave @("rag-ingest")
}

if ($Opa) {
    Step "Starting OPA and switching the policy engine to it"
    Run "docker" @("compose", "up", "-d", "opa")
    $env:WEAVE_POLICY_ENGINE = "opa"
    Start-Sleep -Seconds 2
    Weave @("opa-sync")
} else {
    $env:WEAVE_POLICY_ENGINE = "python"
}

Step "Checking port $Port"
$busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($busy) {
    $proc = Get-Process -Id $busy.OwningProcess -ErrorAction SilentlyContinue
    throw "Port $Port is in use by PID $($busy.OwningProcess) ($($proc.ProcessName)). Stop it (Stop-Process -Id $($busy.OwningProcess)) or use -Port"
}

Step "Starting the WEAVE console. Open the printed URL once (it is single use). Ctrl+C stops it."
Write-Host "cells: $env:WEAVE_CELLS"
Write-Host "policy engine: $env:WEAVE_POLICY_ENGINE   backend: $(if ($env:ANTHROPIC_API_KEY) { 'anthropic' } else { 'claude-cli' })"
Weave @("web", "--port", "$Port")
