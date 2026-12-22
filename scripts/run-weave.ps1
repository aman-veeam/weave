<#
.SYNOPSIS
  Deploy and run WEAVE end to end on this machine: tools check, sandbox images, knowledge database (Postgres + pgvector),
  models, cells and code graphs, design docs, RAG index, optional OPA, health check, then the console in your browser.

.EXAMPLE
  .\scripts\run-weave.ps1 -All             # everything, first time: setup + re-index + OPA, then open the console
  .\scripts\run-weave.ps1 -Setup           # first time without OPA: install, models, images, cells, graphs, design docs
  .\scripts\run-weave.ps1                  # every day: start Postgres, apply migrations, health check, open the console
  .\scripts\run-weave.ps1 -Ingest          # also re-index the repos (incremental) before starting
  .\scripts\run-weave.ps1 -Opa             # use the OPA policy engine instead of the Python one
  .\scripts\run-weave.ps1 -Check           # start the services and run the health check, but not the console
  .\scripts\run-weave.ps1 -Stop            # stop Postgres and OPA (data is kept)
  .\scripts\run-weave.ps1 -K8s -User alice # build the image and add a Kubernetes tenant (demo model, no RAG database)

.NOTES
  -Setup is safe to repeat: nothing is overwritten and finished steps are skipped.
  The Kubernetes mode runs deploy\tenant.ps1 against the current kubectl context, so it shows the context and asks first.
#>
param(
    [switch]$All,       # -Setup -Ingest -Opa together: the full stack
    [switch]$Setup,     # first-time steps
    [switch]$Ingest,    # re-index rag_sources.toml before starting (only changed files are embedded)
    [switch]$Opa,       # start OPA and set WEAVE_POLICY_ENGINE=opa (fails closed if OPA goes down)
    [switch]$Check,     # bring the services up and run the health check, then stop before the console
    [switch]$Stop,      # stop Postgres and OPA containers (volumes and data stay)
    [switch]$NoBrowser, # print the login link instead of opening it
    [switch]$K8s,       # deploy a Kubernetes tenant instead of running locally (needs -User)
    [string]$User,
    [ValidateSet("demo", "claude-cli", "anthropic")]
    [string]$K8sBackend = "demo",
    [switch]$Yes,       # -K8s: skip the "deploy to this cluster?" question
    [int]$Port = 8765,
    [string]$Cells = "cells.veeam.toml"      # the live cells: Veeam-Cloud github-workload, rapid-workloads, dcc-frontend, dcc-backend
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
if ($All) { $Setup = $true; $Ingest = $true; $Opa = $true }
$dataRoot = "C:\weave-data"
$env:UV_PROJECT_ENVIRONMENT = "$dataRoot\venv"   # the venv lives outside OneDrive
Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue

function Step($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }
function Run($exe, [string[]]$argv) {
    & $exe @argv
    if ($LASTEXITCODE -ne 0) { throw "'$exe $($argv -join ' ')' failed with exit code $LASTEXITCODE" }
}
function Weave([string[]]$argv) { Run "uv" (@("run", "--no-sync", "python", "-m", "weave") + $argv) }
# Run a native command for its exit code / stdout only. Windows PowerShell 5.1 turns a native command's redirected
# stderr into an error record, which "Stop" makes fatal; inside Quiet it is discarded. $LASTEXITCODE stays set.
function Quiet([scriptblock]$cmd) {
    $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try { & $cmd 2>$null } finally { $ErrorActionPreference = $prev }
}
# Delete a temporary folder. rd with the \\?\ prefix: Go module caches hold paths longer than 260 characters, which
# Remove-Item in Windows PowerShell 5.1 cannot delete.
function RemoveTree([string]$path) {
    if (Test-Path -LiteralPath $path) { & cmd /c rd /s /q "\\?\$path" }
}
function Need($tool, $why) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not installed or not on PATH ($why)" }
}
function DockerUp {
    $null = Quiet { docker info }
    if ($LASTEXITCODE -ne 0) { throw "Docker is not running: start Docker Desktop" }
}

# ---- Stop: containers only, never the data ----------------------------------------------------------------------
if ($Stop) {
    Step "Stopping Postgres and OPA (their data volumes are kept)"
    Need "docker" "to stop the containers"
    Run "docker" @("compose", "stop", "postgres", "opa")
    Write-Host "Stopped. A running console is stopped with Ctrl+C in its own window."
    return
}

# ---- Kubernetes: build the image, add a tenant ------------------------------------------------------------------
if ($K8s) {
    if (-not $User) { throw "-K8s needs -User <name>, one user = one namespace (weave-u-<name>)" }
    Step "Checking tools for the Kubernetes deployment"
    foreach ($t in "docker", "kubectl", "helm") { Need $t "needed to build and deploy the tenant" }
    DockerUp
    $ctx = Quiet { kubectl config current-context }
    Write-Host "kubectl context: $ctx"
    Write-Host "This builds the weave image and installs the weave-tenant chart (namespace weave-u-$User, backend $K8sBackend)."
    if (-not $Yes) {
        if ((Read-Host "Deploy to this cluster? (y/N)") -ne "y") { throw "Cancelled: nothing was deployed" }
    }
    Step "Building the WEAVE image (weave:dev$(if ($K8sBackend -eq 'claude-cli') { '-cli' }))"
    if ($K8sBackend -eq "claude-cli") { Run "docker" @("build", "--target", "cli", "-t", "weave:dev-cli", ".") }
    else { Run "docker" @("build", "-t", "weave:dev", ".") }
    Step "Adding the tenant"
    & "$root\deploy\tenant.ps1" add $User -Backend $K8sBackend
    Step "Opening the console"
    & "$root\deploy\tenant.ps1" login $User
    Write-Warning "The Kubernetes tenant has no Postgres or Qwen models, so RAG search is off there (agents use read_file / search_code). Run this script without -K8s for the full stack."
    return
}

# ---- 1. Pre-flight ----------------------------------------------------------------------------------------------
Step "Checking tools, backend, disk and version"
foreach ($t in "uv", "docker", "git") { Need $t "install it first" }
DockerUp
if (-not $env:ANTHROPIC_API_KEY -and -not (Get-Command claude -ErrorAction SilentlyContinue)) {
    throw "No model backend: install Claude Code (the 'claude' CLI) or set ANTHROPIC_API_KEY"
}
$backend = if ($env:WEAVE_BACKEND) { $env:WEAVE_BACKEND } elseif ($env:ANTHROPIC_API_KEY) { "anthropic" } else { "claude-cli" }
# Git reaches GitHub over SSH (cell urls are git@github.com:...); pull requests use the GitHub API over HTTPS with a
# token. The GitHub CLI (gh) is not used.
$null = Quiet { ssh -o BatchMode=yes -o ConnectTimeout=15 -T git@github.com }   # exits 1 when the key works
if ($LASTEXITCODE -ne 1) { Write-Warning "SSH to github.com failed: add your SSH key to GitHub and authorize it for the org's SSO" }
if (-not $env:WEAVE_GITHUB_TOKEN -and -not $env:GITHUB_TOKEN -and -not (Test-Path "$dataRoot\secrets\github_token")) {
    Write-Warning "No GitHub token ($dataRoot\secrets\github_token or WEAVE_GITHUB_TOKEN): G3 cannot open or track pull requests"
}
if ($Setup) {
    $free = [math]::Round((Get-PSDrive C).Free / 1GB, 1)
    if ($free -lt 10) { throw "Only $free GB free on C:. Setup needs about 10 GB (models 2.4 GB, images, clones, database)." }
    Write-Host "$free GB free on C:"
}
try {
    & git fetch -q origin main *> $null
    $behind = [int](& git rev-list --count HEAD..origin/main 2>$null)
    if ($behind -gt 0) { Write-Warning "This checkout is $behind commit(s) behind origin/main. Run 'git pull --ff-only' for the latest WEAVE." }
} catch { }
$env:WEAVE_CELLS = (Resolve-Path $Cells).Path
Write-Host "cells: $env:WEAVE_CELLS   backend: $backend"

# ---- 2. Setup (first time) --------------------------------------------------------------------------------------
if ($Setup) {
    Step "Installing Python dependencies"
    Run "uv" @("sync")
    Step "Building the sandbox images that run agent-written code"
    $null = Quiet { docker image inspect weave-sandbox:py312 }
    if ($LASTEXITCODE -ne 0) { Run "docker" @("build", "-t", "weave-sandbox:py312", "sandbox/") } else { Write-Host "weave-sandbox:py312 already built" }
    # A cell whose tests need packages gets its own image with them installed (the sandbox has no network at run time).
    $cellList = uv run --no-sync python -c "import json; from weave.cell import cells; print(json.dumps([{'id': k, 'url': c.get('url', ''), 'image': c.get('sandbox_image', ''), 'branch': c.get('base_branch', 'main'), 'dockerfile': c.get('sandbox_dockerfile', 'sandbox/Dockerfile.requirements'), 'context': c.get('sandbox_context', '.'), 'go': c.get('go_modules', [])} for k, c in cells.all_cells().items()]))" | ConvertFrom-Json
    foreach ($c in $cellList) {
        if ($c.image -eq "weave-sandbox:py312" -or -not $c.url) { continue }
        $null = Quiet { docker image inspect $c.image }
        if ($LASTEXITCODE -eq 0) { Write-Host "$($c.image) already built"; continue }
        $tmp = "$dataRoot\tmp\sandbox-$($c.id)"   # not %TEMP%: its 8.3 short name trips Remove-Item
        RemoveTree $tmp
        # autocrlf=false: files go into a Linux image exactly as committed (CRLF breaks shell scripts there)
        Run "git" @("-c", "core.autocrlf=false", "clone", "-q", "--depth", "1", "--single-branch", "--branch", $c.branch, "--", $c.url, $tmp)
        $context = Join-Path $tmp $c.context
        if ($c.go.Count -gt 0) {
            # Go: download the modules here, where your git login reaches the private Veeam-Cloud modules; only this
            # staging module cache goes into the image. Your own module cache is read first (old Bitbucket forks).
            Need "go" "to download a Go cell's modules for its sandbox image"
            $context = "$tmp-ctx"
            RemoveTree $context
            New-Item -ItemType Directory -Force "$context\gomod" | Out-Null
            $hostCache = ((& go env GOMODCACHE) -replace '\\', '/') + "/cache/download"
            $saved = @{}
            $gitVars = "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_TERMINAL_PROMPT"
            foreach ($k in @("GOMODCACHE", "GOPROXY", "GOPRIVATE", "GONOSUMDB", "GOFLAGS", "GOTOOLCHAIN") + $gitVars) { $saved[$k] = [Environment]::GetEnvironmentVariable($k) }
            try {
                $env:GOMODCACHE = "$context\gomod"; $env:GOPROXY = "file:///$hostCache,https://proxy.golang.org,direct"
                $env:GOPRIVATE = ""; $env:GONOSUMDB = "github.com/Veeam-Cloud,bitbucket.org/securitiai"
                $env:GOFLAGS = "-mod=mod"; $env:GOTOOLCHAIN = "local"
                # Private modules: go runs git over https://github.com/...; send it over SSH for this step only
                # (environment config, not your .gitconfig), and never prompt.
                $env:GIT_CONFIG_COUNT = "1"; $env:GIT_CONFIG_KEY_0 = "url.git@github.com:.insteadOf"
                $env:GIT_CONFIG_VALUE_0 = "https://github.com/"; $env:GIT_TERMINAL_PROMPT = "0"
                foreach ($m in $c.go) {
                    Push-Location (Join-Path $tmp $m)
                    try { Run "go" @("mod", "download") } finally { Pop-Location }
                }
            } finally {
                foreach ($k in $saved.Keys) { [Environment]::SetEnvironmentVariable($k, $saved[$k]) }
            }
        }
        Run "docker" @("build", "-q", "-t", $c.image, "-f", $c.dockerfile, $context)
        RemoveTree $tmp
        if ($c.go.Count -gt 0) { RemoveTree $context }
        Write-Host "$($c.image) built from $($c.url)"
    }
    Step "Creating the knowledge-database password (kept if it exists)"
    Weave @("rag-secret")
}

# ---- 3. Knowledge database --------------------------------------------------------------------------------------
Step "Starting Postgres + pgvector (127.0.0.1 only)"
Run "docker" @("compose", "up", "-d", "postgres")
$deadline = (Get-Date).AddSeconds(90)
do {
    Start-Sleep -Seconds 2
    $health = Quiet { docker inspect -f "{{.State.Health.Status}}" weave-knowledge-postgres-1 }
} until ($health -eq "healthy" -or (Get-Date) -gt $deadline)
if ($health -ne "healthy") { throw "Postgres did not become healthy in 90 s (status: $health)" }

Step "Applying knowledge-database migrations"
Weave @("rag-migrate")

# ---- 4. Models, cells, design docs, RAG index -------------------------------------------------------------------
if ($Setup) {
    Step "Downloading the design-doc search model (small, once)"
    Weave @("fetch-models")
    Step "Downloading the code-search embedding and re-ranking models (once, about 2.4 GB)"
    Weave @("rag-fetch-models")
    Step "Preparing the cells: clone GitHub cells, build code graphs, run baseline tests in the sandbox"
    if ((Split-Path -Leaf $env:WEAVE_CELLS) -eq "cells.toml" -and -not (Test-Path "$dataRoot\repos\k8s-restore")) {
        Weave @("demo-init")   # the demo cell's repository and its code graph
    }
    Weave @("cells-clone")
    Step "Importing each cell's docs/DESIGN.md as a design doc"
    Run "uv" @("run", "--no-sync", "python", "scripts/import_design_docs.py")
    Weave @("rag-designs-sync")
}
if ($Setup -or $Ingest) {
    Step "Indexing the repos for RAG (only changed files)"
    Weave @("rag-ingest")
}

# ---- 5. Policy engine -------------------------------------------------------------------------------------------
if ($Opa) {
    Step "Starting OPA and switching the policy engine to it"
    Run "docker" @("compose", "up", "-d", "opa")
    $opaPort = if ($env:WEAVE_OPA_PORT) { $env:WEAVE_OPA_PORT } else { "8181" }
    $deadline = (Get-Date).AddSeconds(30)
    $ready = $false
    do {
        try { Invoke-RestMethod "http://127.0.0.1:$opaPort/health" -TimeoutSec 2 | Out-Null; $ready = $true }
        catch { Start-Sleep -Seconds 1 }
    } until ($ready -or (Get-Date) -gt $deadline)
    if (-not $ready) { throw "OPA did not answer on port $opaPort in 30 s" }
    $env:WEAVE_POLICY_ENGINE = "opa"
    Weave @("opa-sync")
} else {
    $env:WEAVE_POLICY_ENGINE = "python"
}

# ---- 6. Health check --------------------------------------------------------------------------------------------
Step "Health check: knowledge database, indexed repos, audit chain"
Weave @("rag-status")
& uv run --no-sync python -m weave verify
if ($LASTEXITCODE -ne 0) { Write-Warning "weave verify reported a problem with the audit chain or a design-doc history (see above). Do not ignore it." }

if ($Check) {
    Step "Check finished. Services are running; no console was started (run the script again without -Check)."
    return
}

# ---- 7. Console -------------------------------------------------------------------------------------------------
Step "Checking port $Port"
$busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($busy) {
    $proc = Get-Process -Id $busy.OwningProcess -ErrorAction SilentlyContinue
    throw "Port $Port is in use by PID $($busy.OwningProcess) ($($proc.ProcessName)). Stop it (Stop-Process -Id $($busy.OwningProcess)) or use -Port"
}

Step "Starting the WEAVE console"
Write-Host "policy engine: $env:WEAVE_POLICY_ENGINE   RAG: Postgres 127.0.0.1:$(if ($env:WEAVE_PG_PORT) { $env:WEAVE_PG_PORT } else { '5432' })   cells: $(Split-Path -Leaf $env:WEAVE_CELLS)"
$log = "$dataRoot\tmp\console.out.log"; $errLog = "$dataRoot\tmp\console.err.log"
New-Item -ItemType Directory -Force "$dataRoot\tmp" | Out-Null
Remove-Item -LiteralPath $log, $errLog -Force -ErrorAction SilentlyContinue
$env:PYTHONUNBUFFERED = "1"
$py = "$dataRoot\venv\Scripts\python.exe"
# The console runs as our own child so the script can read the one-time login link and open it. We stop it on exit.
$console = Start-Process -FilePath $py -ArgumentList @("-m", "weave", "web", "--port", "$Port") -WorkingDirectory $root `
    -RedirectStandardOutput $log -RedirectStandardError $errLog -PassThru -NoNewWindow
try {
    $url = $null
    $deadline = (Get-Date).AddSeconds(90)   # the first start loads the search models
    while (-not $url -and -not $console.HasExited -and (Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 500
        $text = Get-Content -LiteralPath $log -Raw -ErrorAction SilentlyContinue
        if ($text -match "(http://127\.0\.0\.1:$Port/\?token=\S+)") { $url = $Matches[1] }
    }
    if (-not $url) {
        $why = Get-Content -LiteralPath $errLog -Tail 15 -ErrorAction SilentlyContinue
        throw "The console did not print a login link. Last errors:`n$($why -join "`n")"
    }
    Write-Host "`nWEAVE console: $url"
    Write-Host "The link works once; the browser sets your session. Ctrl+C here stops the console.`n"
    if (-not $NoBrowser) { Start-Process $url }
    Wait-Process -Id $console.Id
} finally {
    if (-not $console.HasExited) { Stop-Process -Id $console.Id -Force -ErrorAction SilentlyContinue }
}
