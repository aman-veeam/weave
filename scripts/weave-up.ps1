<#
.SYNOPSIS
  One command for WEAVE on local Kubernetes: cluster, images, users, then a web page where you pick a user and sign in.

.EXAMPLE
  .\scripts\weave-up.ps1                                   # first run builds everything; later runs just open the page
  .\scripts\weave-up.ps1 -Users github,rapid-workload      # which users to make sure exist
  .\scripts\weave-up.ps1 -Rebuild                          # rebuild weave:dev and reload it into the cluster
  .\scripts\weave-up.ps1 -Remove test                      # delete user "test" with its data first (asks you to type the name)

.NOTES
  Uses a local kind cluster (default name "weave", context kind-weave) and always switches kubectl to it, so it never
  touches another cluster. Users use the demo model (no credentials, no cost). The page is http://127.0.0.1:8770.
  This does not set up the RAG database (the Helm chart has none yet); run-weave.ps1 does that on a laptop.
#>
param(
    [string[]]$Users = @("github", "rapid-workload", "azure-workload"),
    [string]$ClusterName = "weave",
    [int]$Port = 8770,
    [string[]]$Remove = @(),      # users to delete first, with their data (tenant.ps1 remove <user> -DeleteData)
    [switch]$Rebuild,
    [switch]$NoBrowser
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$context = "kind-$ClusterName"

function Step($t) { Write-Host "`n==> $t" -ForegroundColor Cyan }
function Run($exe, [string[]]$argv) {
    & $exe @argv
    if ($LASTEXITCODE -ne 0) { throw "'$exe $($argv -join ' ')' failed with exit code $LASTEXITCODE" }
}
function Quiet($exe, [string[]]$argv) {   # a command whose failure is an answer, not an error
    $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    $out = & $exe @argv 2>$null
    $ok = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $old
    return [pscustomobject]@{ Ok = $ok; Out = $out }
}

Step "Checking tools"
foreach ($t in "docker", "kubectl", "helm") {
    if (-not (Get-Command $t -ErrorAction SilentlyContinue)) { throw "$t is not installed or not on PATH" }
}
if (-not (Quiet docker @("info")).Ok) { throw "Docker is not running: start Docker Desktop" }
$kind = (Get-Command kind -ErrorAction SilentlyContinue).Source
if (-not $kind) {   # winget installs it but an already-open shell has not picked up the new PATH
    $kind = Get-ChildItem (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages") -Filter kind.exe -Recurse -ErrorAction SilentlyContinue |
        Select-Object -First 1 -ExpandProperty FullName
}
if (-not $kind) { throw "kind is not installed. Install it with: winget install Kubernetes.kind" }
# The launcher uses only the standard library. "python" on Windows is often the Microsoft Store stub that opens the Store
# instead of running, so each candidate has to prove it can run code.
$pythonCmd = $null
foreach ($c in @(@("py", "-3"), @("uv", "run", "--no-sync", "python"), @("python"))) {
    if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
    $rest = @($c | Select-Object -Skip 1) + @("-c", "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)")
    if ((Quiet $c[0] $rest).Ok) { $pythonCmd = $c; break }
}
if (-not $pythonCmd) { throw "No working Python 3.9+ found (tried py, uv, python). Install one, for example: winget install Python.Python.3.12" }

Step "Images"
foreach ($i in @(@{ Tag = "weave:dev"; Args = @("build", "-t", "weave:dev", ".") },
                 @{ Tag = "weave-sandbox:py312"; Args = @("build", "-t", "weave-sandbox:py312", "sandbox/") })) {
    if ($Rebuild -or -not (Quiet docker @("image", "inspect", $i.Tag)).Ok) {
        Write-Host "Building $($i.Tag) (the first build can take several minutes)..."
        Run docker $i.Args
    } else { Write-Host "$($i.Tag) is already built." }
}

Step "Cluster ($context)"
$exists = (Quiet $kind @("get", "clusters")).Out -contains $ClusterName
if (-not $exists) { Run $kind @("create", "cluster", "--name", $ClusterName) }
else { Write-Host "kind cluster '$ClusterName' already exists." }
Run kubectl @("config", "use-context", $context)
Run kubectl @("get", "nodes")

Step "Loading images into the cluster"
$node = "$ClusterName-control-plane"
foreach ($tag in "weave:dev", "weave-sandbox:py312") {
    $have = (Quiet docker @("exec", $node, "crictl", "images")).Out -join "`n"
    $name = $tag.Split(":")[0]; $ver = $tag.Split(":")[1]
    if ($Rebuild -or $have -notmatch "(?m)$([regex]::Escape($name))\s+$([regex]::Escape($ver))") {
        Write-Host "Loading $tag..."
        Run $kind @("load", "docker-image", $tag, "--name", $ClusterName)
    } else { Write-Host "$tag is already in the cluster." }
}

function Get-CleanName([string]$n) { return ($n.Trim().ToLower() -replace '[\s_]+', '-') }   # Kubernetes names are lowercase only
$Users = @($Users | ForEach-Object { Get-CleanName $_ } | Select-Object -Unique)
$Remove = @($Remove | ForEach-Object { Get-CleanName $_ } | Select-Object -Unique)

if ($Remove.Count) {
    Step "Removing users and their data"
    foreach ($u in $Remove) {
        if ((Quiet kubectl @("get", "namespace", "weave-u-$u")).Ok) {
            Run powershell.exe @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "deploy\tenant.ps1", "remove", $u, "-DeleteData")
        } else { Write-Host "$u does not exist." }
    }
    $Users = @($Users | Where-Object { $Remove -notcontains $_ })   # do not add back what was just removed
}

Step "Users"
foreach ($u in $Users) {
    if ((Quiet kubectl @("get", "namespace", "weave-u-$u")).Ok) { Write-Host "$u exists." }
    else { Run powershell.exe @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "deploy\tenant.ps1", "add", $u) }
}

Step "Opening the user page"
$argv = @("deploy\launcher.py", "--context", $context, "--port", "$Port")
if ($NoBrowser) { $argv += "--no-browser" }
Run $pythonCmd[0] (@($pythonCmd | Select-Object -Skip 1) + $argv)
