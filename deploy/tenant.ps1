<#
.SYNOPSIS
  Manage WEAVE tenants: one user = one namespace (weave-u-<user>) running the weave-tenant Helm chart.

.EXAMPLE
  .\deploy\tenant.ps1 add alice                         # demo model: no credentials, no cost
  .\deploy\tenant.ps1 add carol -Backend claude-cli     # asks for carol's Claude Code token (claude setup-token)
  .\deploy\tenant.ps1 add erin -SandboxRuntime none     # sandbox pods on the default runtime even if gVisor exists
  .\deploy\tenant.ps1 list
  .\deploy\tenant.ps1 login alice                       # fresh sign-in link, port-forward, opens the browser
  .\deploy\tenant.ps1 set-credential carol              # replace the stored token or key
  .\deploy\tenant.ps1 suspend alice                     # scale to zero, data kept
  .\deploy\tenant.ps1 resume alice
  .\deploy\tenant.ps1 remove alice                      # stop it, keep its data
  .\deploy\tenant.ps1 remove alice -DeleteData          # delete namespace, data and audit keys (asks first)

.NOTES
  Uses kubectl's current context and helm. Credentials are sent to kubectl on stdin, never on a command line or as
  Helm values (Helm keeps values in its release history). Windows PowerShell 5.1 or later.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("add", "list", "login", "set-credential", "suspend", "resume", "remove")]
    [string]$Command,

    [Parameter(Position = 1)]
    [string]$User,

    [ValidateSet("demo", "claude-cli", "anthropic")]
    [string]$Backend = "demo",

    [string]$ImageRepository = "weave",
    [string]$ImageTag = "dev",         # one image for every backend
    [int]$Port = 0,                    # login: local port; 0 = first free one from 18765
    # add: RuntimeClass for sandbox pods. auto = "gvisor" if the cluster has it (deploy/gvisor), else the default;
    # none = the default runtime; anything else = that RuntimeClass, which must exist.
    [string]$SandboxRuntime = "auto",
    [switch]$DeleteData,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$Chart = Join-Path $PSScriptRoot "helm\weave-tenant"
$CredentialKeys = @{ "claude-cli" = "CLAUDE_CODE_OAUTH_TOKEN"; "anthropic" = "ANTHROPIC_API_KEY" }

function Invoke-Native {
    # Runs a native command and stops the script if it fails (PowerShell 5.1 does not do that by itself).
    param([string]$Exe, [string[]]$Arguments, [string]$Stdin)
    if ($PSBoundParameters.ContainsKey("Stdin")) { $out = $Stdin | & $Exe @Arguments } else { $out = & $Exe @Arguments }
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($Arguments -join ' ') failed (exit $LASTEXITCODE)" }
    return $out
}

function Get-NativeQuiet {
    # A native command whose failure is an answer, not an error (e.g. "not found"). PowerShell 5.1 turns redirected
    # stderr into errors, which $ErrorActionPreference = "Stop" would make fatal, so relax it here only.
    param([string]$Exe, [string[]]$Arguments)
    $ErrorActionPreference = "Continue"
    $out = & $Exe @Arguments 2>$null
    return $out
}

function Stop-ProcessTree([int]$ProcessId) {
    # kubectl may be a wrapper (Rancher Desktop's kuberlr) that starts the real kubectl as a child: stop both.
    & taskkill.exe /PID $ProcessId /T /F 2>&1 | Out-Null
}

function Get-TenantNamespace {
    if (-not $User) { throw "Name the user, for example: tenant.ps1 $Command alice" }
    # Kubernetes names are lowercase only, so accept any case and turn spaces and underscores into dashes.
    $script:User = ($User.Trim().ToLower() -replace '[\s_]+', '-')
    if ($User -notmatch '^[a-z0-9]([-a-z0-9]{0,38}[a-z0-9])?$') {
        throw "User '$User' must be lowercase letters, digits and dashes (at most 40), starting and ending with a letter or digit."
    }
    return "weave-u-$User"
}

function Assert-TenantExists([string]$Ns) {
    $found = Get-NativeQuiet kubectl @("get", "namespace", $Ns, "-o", "jsonpath={.metadata.labels.weave\.io/tenant}")
    if (-not $found) { throw "No tenant '$User' (namespace $Ns). See: tenant.ps1 list" }
}

function Read-Credential([string]$Key) {
    $fromEnv = [Environment]::GetEnvironmentVariable($Key)
    if ($fromEnv) { Write-Host "Using $Key from this shell's environment."; return $fromEnv }
    $secure = Read-Host "Paste $Key for $User (input hidden)" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    if (-not $plain) { throw "No $Key given." }
    return $plain.Trim()
}

function Set-CredentialSecret([string]$Ns, [string]$Key, [string]$Value) {
    $manifest = @{
        apiVersion = "v1"; kind = "Secret"; type = "Opaque"
        metadata   = @{ name = "weave-model"; namespace = $Ns; labels = @{ "app.kubernetes.io/part-of" = "weave" } }
        stringData = @{ $Key = $Value }
    } | ConvertTo-Json -Depth 5 -Compress
    # replace, not merge: switching backends must not leave the old credential behind
    Invoke-Native kubectl @("-n", $Ns, "delete", "secret", "weave-model", "--ignore-not-found") | Out-Null
    Invoke-Native kubectl @("apply", "-f", "-") -Stdin $manifest | Out-Null
}

function Wait-Tenant([string]$Ns) {
    Write-Host "Waiting for WEAVE in $Ns to start (first start loads the search models)..."
    & kubectl -n $Ns rollout status statefulset/weave --timeout=420s | Out-Null
    Invoke-Native kubectl @("-n", $Ns, "wait", "--for=condition=Ready", "pod/weave-0", "--timeout=420s") | Out-Null
}

function Get-FreePort([int]$Start) {
    for ($p = $Start; $p -lt $Start + 200; $p++) {
        $l = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, $p)
        try { $l.Start(); $l.Stop(); return $p } catch { continue }
    }
    throw "No free local port between $Start and $($Start + 199)."
}

function Test-PortOpen([int]$P) {
    $c = New-Object System.Net.Sockets.TcpClient
    try { $c.Connect("127.0.0.1", $P); return $true } catch { return $false } finally { $c.Close() }
}

switch ($Command) {
    "add" {
        $ns = Get-TenantNamespace
        $tag = $ImageTag
        $credential = $null
        if ($Backend -ne "demo") { $credential = Read-Credential $CredentialKeys[$Backend] }

        Write-Host "Creating namespace $ns (Pod Security: restricted)..."
        $nsYaml = Invoke-Native kubectl @("create", "namespace", $ns, "--dry-run=client", "-o", "yaml")
        Invoke-Native kubectl @("apply", "-f", "-") -Stdin ($nsYaml -join "`n") | Out-Null
        Invoke-Native kubectl @("label", "namespace", $ns, "--overwrite", "weave.io/tenant=$User",
            "pod-security.kubernetes.io/enforce=restricted", "pod-security.kubernetes.io/warn=restricted",
            "pod-security.kubernetes.io/audit=restricted") | Out-Null
        $runtime = ""
        if ($SandboxRuntime -eq "auto") {
            if (Get-NativeQuiet kubectl @("get", "runtimeclass", "gvisor", "-o", "name")) { $runtime = "gvisor" }
        } elseif ($SandboxRuntime -ne "none") {
            if (-not (Get-NativeQuiet kubectl @("get", "runtimeclass", $SandboxRuntime, "-o", "name"))) {
                throw "No RuntimeClass '$SandboxRuntime' in this cluster (gVisor on Rancher Desktop: .\deploy\gvisor\setup-rancher.ps1)."
            }
            $runtime = $SandboxRuntime
        }
        $runtimeText = if ($runtime) { $runtime } else { "the default runtime" }

        if ($credential) { Set-CredentialSecret $ns $CredentialKeys[$Backend] $credential; $credential = $null }

        Write-Host "Installing the weave-tenant chart (backend $Backend, image ${ImageRepository}:$tag, sandboxes on $runtimeText)..."
        Invoke-Native helm @("upgrade", "--install", "weave", $Chart, "--namespace", $ns,
            "--set", "user=$User", "--set", "model.backend=$Backend", "--set", "image.repository=$ImageRepository",
            "--set", "image.tag=$tag", "--set", "sandbox.runtimeClassName=$runtime") | Out-Null
        Wait-Tenant $ns
        Write-Host "Tenant '$User' is ready. Sign in with: .\deploy\tenant.ps1 login $User" -ForegroundColor Green
    }

    "list" {
        $list = Invoke-Native kubectl @("get", "namespaces", "-l", "weave.io/tenant", "-o", "json") | ConvertFrom-Json
        if (-not $list.items) { Write-Host "No tenants yet. Add one: .\deploy\tenant.ps1 add <user>"; break }
        $rows = foreach ($n in $list.items) {
            $ns = $n.metadata.name
            $sts = $null
            $json = Get-NativeQuiet kubectl @("-n", $ns, "get", "statefulset", "weave", "-o", "json")
            if ($json) { $sts = ($json -join "`n") | ConvertFrom-Json }
            $tenantBackend = ""
            $sandbox = ""
            if ($sts) {
                $envs = $sts.spec.template.spec.containers[0].env
                $tenantBackend = ($envs | Where-Object { $_.name -eq "WEAVE_BACKEND" }).value
                $sandbox = ($envs | Where-Object { $_.name -eq "WEAVE_SANDBOX_RUNTIME_CLASS" }).value
                if (-not $sandbox) { $sandbox = "default" }
            }
            $state = "removed (data kept)"
            if ($sts) {
                if ($sts.spec.replicas -eq 0) { $state = "suspended" }
                elseif ($sts.status.readyReplicas -ge 1) { $state = "running" }
                else { $state = "starting" }
            }
            [pscustomobject]@{
                User      = $n.metadata.labels.'weave.io/tenant'
                Namespace = $ns
                State     = $state
                Backend   = $tenantBackend
                Sandbox   = $sandbox
                Image     = $(if ($sts) { $sts.spec.template.spec.containers[0].image } else { "" })
                Created   = $n.metadata.creationTimestamp
            }
        }
        $rows | Sort-Object User | Format-Table -AutoSize
    }

    "login" {
        $ns = Get-TenantNamespace
        Assert-TenantExists $ns
        # Each sign-in link works once and lives in the running process, so a new one needs a restart.
        # The data and any change in progress are on the volume; WEAVE resumes changes after the restart.
        Write-Host "Restarting WEAVE in $ns for a fresh sign-in link..."
        Invoke-Native kubectl @("-n", $ns, "delete", "pod", "weave-0", "--wait=true") | Out-Null
        Wait-Tenant $ns
        $token = $null
        for ($i = 0; $i -lt 30 -and -not $token; $i++) {
            $log = (Get-NativeQuiet kubectl @("-n", $ns, "logs", "weave-0", "-c", "weave")) -join "`n"
            $m = [regex]::Matches($log, 'token=([A-Za-z0-9_-]+)')
            if ($m.Count) { $token = $m[$m.Count - 1].Groups[1].Value } else { Start-Sleep -Seconds 2 }
        }
        if (-not $token) { throw "WEAVE started but printed no sign-in link. Check: kubectl -n $ns logs weave-0 -c weave" }

        if ($Port -eq 0) { $Port = Get-FreePort 18765 }
        $pf = Start-Process kubectl -ArgumentList @("-n", $ns, "port-forward", "svc/weave", "${Port}:8765") `
            -NoNewWindow -PassThru
        try {
            $ready = $false
            for ($i = 0; $i -lt 30 -and -not $ready; $i++) { Start-Sleep -Milliseconds 500; $ready = Test-PortOpen $Port }
            if (-not $ready) { throw "port-forward to $ns did not come up on port $Port." }
            $url = "http://localhost:$Port/?token=$token"
            Write-Host ""
            Write-Host "Sign in to $User's WEAVE (the link works once):" -ForegroundColor Green
            Write-Host "  $url"
            if (-not $NoBrowser) { Start-Process $url }
            Write-Host ""
            Write-Host "Forwarding localhost:$Port -> $ns. Keep this window open; press Ctrl+C to stop."
            Wait-Process -Id $pf.Id
        }
        finally {
            if (-not $pf.HasExited) { Stop-ProcessTree $pf.Id }
        }
    }

    "set-credential" {
        $ns = Get-TenantNamespace
        Assert-TenantExists $ns
        $sts = (Invoke-Native kubectl @("-n", $ns, "get", "statefulset", "weave", "-o", "json")) -join "`n" | ConvertFrom-Json
        $current = ($sts.spec.template.spec.containers[0].env | Where-Object { $_.name -eq "WEAVE_BACKEND" }).value
        if (-not $CredentialKeys.ContainsKey($current)) {
            throw "Tenant '$User' uses the '$current' backend, which takes no credential. Re-add it with -Backend claude-cli or anthropic."
        }
        Set-CredentialSecret $ns $CredentialKeys[$current] (Read-Credential $CredentialKeys[$current])
        Invoke-Native kubectl @("-n", $ns, "delete", "pod", "weave-0", "--wait=true") | Out-Null
        Wait-Tenant $ns
        Write-Host "Credential replaced and WEAVE restarted for '$User'." -ForegroundColor Green
    }

    { $_ -in "suspend", "resume" } {
        $ns = Get-TenantNamespace
        Assert-TenantExists $ns
        $flag = ($Command -eq "suspend").ToString().ToLower()
        Invoke-Native helm @("upgrade", "weave", $Chart, "--namespace", $ns, "--reuse-values", "--set", "suspended=$flag") | Out-Null
        if ($Command -eq "resume") { Wait-Tenant $ns }
        $done = @{ "suspend" = "suspended"; "resume" = "resumed" }[$Command]
        Write-Host "Tenant '$User' $done. Data and audit keys are untouched." -ForegroundColor Green
    }

    "remove" {
        $ns = Get-TenantNamespace
        Assert-TenantExists $ns
        if ($DeleteData) {  # ask before touching anything, so "no" leaves the tenant running as it was
            Write-Host "This permanently deletes namespace ${ns}: $User's changes, repos, design docs and audit chain." -ForegroundColor Yellow
            $confirm = Read-Host "Type the user name ($User) to confirm"
            if ($confirm -ne $User) { Write-Host "Not confirmed; nothing changed."; break }
        }
        Get-NativeQuiet helm @("uninstall", "weave", "--namespace", $ns, "--wait") | Out-Null
        if (-not $DeleteData) {
            Write-Host "Tenant '$User' stopped and uninstalled. Namespace $ns keeps its data and audit keys;" -ForegroundColor Green
            Write-Host "add it again to resume, or delete everything with: tenant.ps1 remove $User -DeleteData"
            break
        }
        Invoke-Native kubectl @("delete", "namespace", $ns, "--wait=true") | Out-Null
        Write-Host "Tenant '$User' and all its data deleted." -ForegroundColor Green
    }
}
