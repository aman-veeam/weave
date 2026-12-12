<#
.SYNOPSIS
  Adds gVisor to a Rancher Desktop Kubernetes cluster, so WEAVE sandbox pods run in a user-space kernel (the local
  equivalent of GKE Sandbox). Safe to run again; -Release changes the pinned gVisor version.

.EXAMPLE
  .\deploy\gvisor\setup-rancher.ps1
  .\deploy\tenant.ps1 add alice                 # new tenants pick gVisor up by themselves (-SandboxRuntime auto)
  helm upgrade weave deploy/helm/weave-tenant -n weave-u-bob --reuse-values --set sandbox.runtimeClassName=gvisor

.NOTES
  Needs Rancher Desktop with the containerd engine (Preferences > Container Engine, or
  rdctl set --container-engine.name=containerd; images built with docker must then be rebuilt with
  rdctl shell sudo nerdctl --namespace k8s.io build ...).

  What it does:
    1. downloads the pinned gVisor release, checks its SHA-512, keeps runsc, its containerd shim and gvisor-bin/ in
       %LOCALAPPDATA%\rancher-desktop\provisioning\gvisor
    2. installs gvisor.start there: Rancher runs it at every VM start to install the binaries and register the
       "runsc" runtime with containerd (Rancher rewrites containerd's config at start, so a one-off edit would not last)
    3. runs it now and restarts containerd if needed (running pods keep running)
    4. applies the "gvisor" RuntimeClass and starts a test pod that must report the gVisor kernel
#>
[CmdletBinding()]
param(
    [string]$Release = "20261207.4",
    [string]$TestImage = "weave-sandbox:py312"
)

$ErrorActionPreference = "Stop"
$Provisioning = Join-Path $env:LOCALAPPDATA "rancher-desktop\provisioning"
$Target = Join-Path $Provisioning "gvisor"

function Invoke-Native([string]$Exe, [string[]]$Arguments, [string]$Stdin) {
    if ($PSBoundParameters.ContainsKey("Stdin")) { $out = $Stdin | & $Exe @Arguments } else { $out = & $Exe @Arguments }
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($Arguments -join ' ') failed (exit $LASTEXITCODE): $out" }
    return $out
}

function ConvertTo-VmPath([string]$WindowsPath) {
    # C:\Users\x -> /mnt/c/Users/x, as the Rancher Desktop VM sees Windows drives. Long names: no 8.3 short paths.
    $full = (Get-Item -LiteralPath $WindowsPath).FullName
    return "/mnt/" + $full.Substring(0, 1).ToLower() + ($full.Substring(2) -replace '\\', '/')
}

if (-not (Get-Command rdctl -ErrorAction SilentlyContinue)) { throw "rdctl not found: is Rancher Desktop installed?" }
$settings = Invoke-Native rdctl @("list-settings") | Out-String | ConvertFrom-Json
if ($settings.containerEngine.name -ne "containerd") {
    throw ("Rancher Desktop uses the '$($settings.containerEngine.name)' engine; gVisor needs containerd. Switch with: " +
        "rdctl set --container-engine.name=containerd (containers and images of the old engine stay behind; rebuild the " +
        "WEAVE images with nerdctl --namespace k8s.io).")
}

# ---- 1. the pinned release, checked
$installed = if (Test-Path -LiteralPath "$Target\VERSION") { (Get-Content -LiteralPath "$Target\VERSION" -Raw).Trim() } else { "" }
if ($installed -eq $Release -and (Test-Path -LiteralPath "$Target\gvisor-bin\gvisor_sentry")) {
    Write-Host "gVisor $Release already downloaded."
} else {
    $base = "https://storage.googleapis.com/gvisor/releases/release/$Release/x86_64"
    $archive = Join-Path ([IO.Path]::GetTempPath()) "gvisor-$Release.tar.bz2"
    Write-Host "Downloading gVisor $Release..."
    $ProgressPreference = "SilentlyContinue"   # the progress bar makes Invoke-WebRequest many times slower in 5.1
    Invoke-WebRequest "$base/gvisor.tar.bz2" -OutFile $archive -UseBasicParsing
    $sum = (Invoke-WebRequest "$base/gvisor.tar.bz2.sha512" -UseBasicParsing).Content
    if ($sum -is [byte[]]) { $sum = [Text.Encoding]::ASCII.GetString($sum) }
    $want = ($sum.Trim() -split '\s')[0].ToLower()
    $got = (Get-FileHash -LiteralPath $archive -Algorithm SHA512).Hash.ToLower()
    if ($got -ne $want) { Remove-Item -LiteralPath $archive; throw "gVisor $Release failed its SHA-512 check; nothing installed." }
    if (Test-Path -LiteralPath $Target) { Remove-Item -LiteralPath $Target -Recurse -Force }
    New-Item -ItemType Directory -Force $Target | Out-Null
    & tar.exe -xf $archive -C $Target
    $ok = $LASTEXITCODE -eq 0
    Remove-Item -LiteralPath $archive
    if (-not $ok) { throw "Could not unpack gVisor $Release." }
    Set-Content -LiteralPath "$Target\VERSION" -Value $Release -Encoding ascii
    Write-Host "gVisor $Release verified (SHA-512) and unpacked to $Target"
}

# ---- 2. the provisioning script, with Unix line endings whatever git checked out
$script = [IO.File]::ReadAllText((Join-Path $PSScriptRoot "gvisor.start")) -replace "`r`n", "`n"
[IO.File]::WriteAllText((Join-Path $Provisioning "gvisor.start"), $script, (New-Object Text.UTF8Encoding $false))
Write-Host "Installed $Provisioning\gvisor.start (runs at every Rancher Desktop start)"

# ---- 3. apply it to the running VM
$vmScript = ConvertTo-VmPath (Join-Path $Provisioning "gvisor.start")
Invoke-Native rdctl @("shell", "sudo", "sh", $vmScript) | Out-Null
$check = "sudo k3s crictl --runtime-endpoint unix:///run/k3s/containerd/containerd.sock info 2>/dev/null | grep -c '`"runsc`"'"
$loaded = (& rdctl shell sh -c $check) -join ""
if ($loaded -notmatch '^[1-9]') {
    Write-Host "Restarting containerd to load the runsc runtime (running pods keep running)..."
    Invoke-Native rdctl @("shell", "sudo", "rc-service", "containerd", "restart") | Out-Null
    Start-Sleep -Seconds 5
}

# ---- 4. RuntimeClass and a test pod
Invoke-Native kubectl @("apply", "-f", (Join-Path $PSScriptRoot "runtimeclass.yaml")) | Out-Null
$pod = @{
    apiVersion = "v1"; kind = "Pod"
    metadata = @{ name = "weave-gvisor-check"; namespace = "default" }
    spec = @{
        runtimeClassName = "gvisor"; restartPolicy = "Never"; automountServiceAccountToken = $false
        containers = @(@{ name = "check"; image = $TestImage; imagePullPolicy = "IfNotPresent"; command = @("uname", "-r") })
    }
} | ConvertTo-Json -Depth 6 -Compress
$ErrorActionPreference = "Continue"
& kubectl -n default delete pod weave-gvisor-check --ignore-not-found 2>&1 | Out-Null
try {
    $pod | & kubectl create -f - 2>&1 | Out-Null
    & kubectl -n default wait pod/weave-gvisor-check "--for=jsonpath={.status.phase}=Succeeded" --timeout=180s 2>&1 | Out-Null
    $kernel = (& kubectl -n default logs weave-gvisor-check 2>&1) -join " "
} finally {
    & kubectl -n default delete pod weave-gvisor-check --ignore-not-found --wait=false 2>&1 | Out-Null
}
if ($kernel -match "gvisor") {
    Write-Host "gVisor works: a test pod reported kernel '$kernel'." -ForegroundColor Green
    Write-Host "New tenants use it by themselves. Existing ones:"
    Write-Host "  helm upgrade weave deploy/helm/weave-tenant -n weave-u-<user> --reuse-values --set sandbox.runtimeClassName=gvisor"
} else {
    Write-Host "The gVisor test pod did not report the gVisor kernel (got: '$kernel')." -ForegroundColor Red
    Write-Host "Check: kubectl -n default describe pod weave-gvisor-check; rdctl shell cat /var/log/gvisor-provision.log"
    exit 1
}
