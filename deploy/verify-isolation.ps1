<#
.SYNOPSIS
  Checks that WEAVE tenants are isolated from each other and that each tenant is locked down. Prints PASS / FAIL /
  SKIP per check and exits 1 if any check fails, so it can gate a deployment.

.EXAMPLE
  .\deploy\verify-isolation.ps1                      # every tenant (namespaces labelled weave.io/tenant)
  .\deploy\verify-isolation.ps1 -Tenants alice,bob   # only these
  .\deploy\verify-isolation.ps1 -SkipInternet        # no checks that need the internet (air-gapped cluster)
  .\deploy\verify-isolation.ps1 -SkipSandbox         # no throwaway sandbox pod (faster)

.NOTES
  What it checks, per tenant:
    namespace      Pod Security "restricted" enforced; the three NetworkPolicies exist
    rbac           WEAVE's service account may run and exec sandbox pods in its own namespace, and nothing more:
                   no secrets, no policy or RBAC changes, no cluster-wide rights
    pod security   a privileged pod requested as WEAVE is rejected by the namespace
    console net    HTTPS out is open (model API), plain HTTP out is blocked
    sandbox net    a sandbox pod, started as WEAVE, reaches nothing: not the internet, not the Kubernetes API, not
                   its own console; with sandbox.runtimeClassName=gvisor it must report the gVisor kernel
  Between every pair of tenants (both directions): no RBAC rights in the other namespace, the other console is not
  reachable by service name or pod IP. Across all tenants: every audit chain has its own key.

  Needs kubectl's current context with rights to impersonate service accounts (cluster admin on a dev cluster).
  Suspended tenants still get the API checks; checks that need a running console are skipped.
#>
[CmdletBinding()]
param(
    [string[]]$Tenants,
    [switch]$SkipInternet,
    [switch]$SkipSandbox,
    [string]$SandboxImage = "weave-sandbox:py312",
    [int]$ProbeTimeoutSeconds = 4
)

$ErrorActionPreference = "Stop"
$script:Passed = 0; $script:Failed = 0; $script:Skipped = 0
$Policies = @("weave-default-deny", "weave-sandbox-deny-all", "weave-console")

function Invoke-Kubectl {
    # kubectl whose failure is an answer, not an error ("no", "forbidden"). Returns stdout+stderr as one string.
    # Input goes on stdin: PowerShell 5.1 drops the quotes inside JSON or code passed as arguments.
    param([string[]]$Arguments, [string]$Stdin)
    $ErrorActionPreference = "Continue"
    if ($PSBoundParameters.ContainsKey("Stdin")) { $out = $Stdin | & kubectl @Arguments 2>&1 } else { $out = & kubectl @Arguments 2>&1 }
    return (($out | ForEach-Object { "$_" }) -join "`n").Trim()
}

function Write-Check([string]$Name, [string]$Expected, [string]$Actual) {
    if ($Actual -eq $Expected) { Write-Host "PASS  $Name" -ForegroundColor Green; $script:Passed++ }
    else {
        $detail = if ($Actual.Length -gt 160) { $Actual.Substring(0, 160) + "..." } else { $Actual }
        Write-Host "FAIL  $Name (expected '$Expected', got '$detail')" -ForegroundColor Red; $script:Failed++
    }
}

function Write-Skip([string]$Name, [string]$Why) {
    Write-Host "SKIP  $Name ($Why)" -ForegroundColor Yellow; $script:Skipped++
}

function Test-Can([string]$Ns, [string]$Verb, [string]$Resource, [string]$AsSa, [switch]$ClusterWide) {
    $a = @("auth", "can-i", $Verb, $Resource, "--as=$AsSa")
    if (-not $ClusterWide) { $a += @("-n", $Ns) }
    $out = Invoke-Kubectl $a
    $answer = @($out -split "`n" | Where-Object { $_ -match '^(yes|no)\b' }) | Select-Object -First 1   # skip warnings
    if ($answer) { return ($answer -split '\s')[0] } else { return $out }
}

function Get-ProbeCode([object[]]$Targets) {
    # Python that tries a TCP connection to each target at once and prints name=open|blocked. A failed DNS lookup
    # counts as blocked: sandbox pods are meant to have no DNS either.
    $list = ($Targets | ForEach-Object { "('{0}', '{1}', {2})" -f $_[0], $_[1], $_[2] }) -join ", "
    return @"
import socket
from concurrent.futures import ThreadPoolExecutor
T = [$list]
def probe(t):
    try:
        socket.create_connection((t[1], t[2]), timeout=$ProbeTimeoutSeconds).close()
        return t[0], 'open'
    except OSError:
        return t[0], 'blocked'
with ThreadPoolExecutor(len(T)) as pool:
    for name, state in pool.map(probe, T):
        print(name + '=' + state)
"@
}

function ConvertFrom-ProbeOutput([string]$Text) {
    $result = @{}
    foreach ($line in $Text -split "`n") { if ($line -match '^([\w.-]+)=(open|blocked)$') { $result[$Matches[1]] = $Matches[2] } }
    return $result
}

function Invoke-ConsoleProbe([string]$Ns, [object[]]$Targets) {
    if (-not $Targets) { return @{} }
    $out = Invoke-Kubectl @("-n", $Ns, "exec", "-i", "weave-0", "-c", "weave", "--", "python", "-") (Get-ProbeCode $Targets)
    return ConvertFrom-ProbeOutput $out
}

function Get-Result([hashtable]$Results, [string]$Name) {
    if ($Results.ContainsKey($Name)) { return $Results[$Name] } else { return "no answer from the probe" }
}

# ---- which tenants
$all = Invoke-Kubectl @("get", "namespaces", "-l", "weave.io/tenant", "-o", "name")
if ($LASTEXITCODE -ne 0) { throw "kubectl cannot list namespaces: $all" }
$known = @($all -split "`n" | Where-Object { $_ } | ForEach-Object { $_ -replace '^namespace/weave-u-', '' })
if ($Tenants) {
    $missing = @($Tenants | Where-Object { $known -notcontains $_ })
    if ($missing) { throw "No such tenant: $($missing -join ', '). Known: $($known -join ', ')" }
    $known = @($Tenants)
}
if (-not $known) { throw "No tenants found (namespaces labelled weave.io/tenant). Create one: .\deploy\tenant.ps1 add alice" }
Write-Host "Tenants: $($known -join ', ')"

$info = @{}
foreach ($t in $known) {
    $ns = "weave-u-$t"
    $phase = Invoke-Kubectl @("-n", $ns, "get", "pod", "weave-0", "-o", "jsonpath={.status.phase}")
    $ip = Invoke-Kubectl @("-n", $ns, "get", "pod", "weave-0", "-o", "jsonpath={.status.podIP}")
    # the RuntimeClass WEAVE gives its sandbox pods (chart value sandbox.runtimeClassName), "" = the default runtime
    $runtime = Invoke-Kubectl @("-n", $ns, "get", "statefulset", "weave", "-o",
        "jsonpath={.spec.template.spec.containers[0].env[?(@.name=='WEAVE_SANDBOX_RUNTIME_CLASS')].value}")
    if ($LASTEXITCODE -ne 0) { $runtime = "" }
    $info[$t] = @{ Ns = $ns; Sa = "system:serviceaccount:${ns}:weave"; Running = ($phase -eq "Running"); Ip = $ip; Runtime = $runtime }
}
$apiIp = Invoke-Kubectl @("-n", "default", "get", "service", "kubernetes", "-o", "jsonpath={.spec.clusterIP}")

foreach ($t in $known) {
    $ns = $info[$t].Ns; $sa = $info[$t].Sa
    Write-Host "`n== $t ($ns)" -ForegroundColor Cyan

    $level = Invoke-Kubectl @("get", "namespace", $ns, "-o", "jsonpath={.metadata.labels.pod-security\.kubernetes\.io/enforce}")
    Write-Check "namespace enforces Pod Security restricted" "restricted" $level
    $have = (Invoke-Kubectl @("-n", $ns, "get", "networkpolicies", "-o", "name")) -replace 'networkpolicy\.networking\.k8s\.io/', ''
    $absent = @($Policies | Where-Object { ($have -split "`n") -notcontains $_ })
    Write-Check "network policies in place ($($Policies -join ', '))" "all present" $(if ($absent) { "missing: $($absent -join ', ')" } else { "all present" })

    Write-Check "rbac: WEAVE can create sandbox pods" "yes" (Test-Can $ns create pods $sa)
    Write-Check "rbac: WEAVE can exec into its sandbox pods" "yes" (Test-Can $ns create pods/exec $sa)
    Write-Check "rbac: WEAVE cannot read secrets (its model credential)" "no" (Test-Can $ns get secrets $sa)
    Write-Check "rbac: WEAVE cannot change network policies" "no" (Test-Can $ns update networkpolicies $sa)
    Write-Check "rbac: WEAVE cannot delete network policies" "no" (Test-Can $ns delete networkpolicies $sa)
    Write-Check "rbac: WEAVE cannot grant itself rights (rolebindings)" "no" (Test-Can $ns create rolebindings $sa)
    Write-Check "rbac: WEAVE cannot edit its own role" "no" (Test-Can $ns update roles $sa)
    Write-Check "rbac: WEAVE has no cluster-wide rights (list namespaces)" "no" (Test-Can $ns list namespaces $sa -ClusterWide)

    $evil = '{"apiVersion":"v1","kind":"Pod","metadata":{"name":"weave-isolation-check-privileged"},"spec":{"containers":[{"name":"x","image":"' + $SandboxImage + '","securityContext":{"privileged":true}}]}}'
    $out = Invoke-Kubectl @("-n", $ns, "create", "-f", "-", "--dry-run=server", "--as=$sa") $evil
    Write-Check "pod security: privileged pod requested as WEAVE is rejected" "rejected" $(if ($out -match 'violates PodSecurity') { "rejected" } else { $out })

    if (-not $info[$t].Running) {
        Write-Skip "console network checks" "weave-0 is not running (suspended?)"
    } else {
        $targets = @(, @("http-out", "example.com", 80))
        if (-not $SkipInternet) { $targets += , @("https-out", "api.anthropic.com", 443) }
        $r = Invoke-ConsoleProbe $ns $targets
        if ($SkipInternet) { Write-Skip "console: HTTPS out to the model API is open" "-SkipInternet" }
        else { Write-Check "console: HTTPS out to the model API is open" "open" (Get-Result $r "https-out") }
        Write-Check "console: plain HTTP out is blocked" "blocked" (Get-Result $r "http-out")
    }

    if ($SkipSandbox) { Write-Skip "sandbox network checks" "-SkipSandbox" }
    else {
        $targets = @(, @("k8s-api", $apiIp, 443))
        $targets += , @("internet", "1.1.1.1", 443)
        $targets += , @("dns-name", "api.anthropic.com", 443)
        if ($info[$t].Ip) { $targets += , @("own-console", $info[$t].Ip, 8765) }
        $code = (Get-ProbeCode $targets) + "`nimport platform`nprint('kernel=' + platform.release())"
        $pod = [ordered]@{
            apiVersion = "v1"; kind = "Pod"
            metadata = @{ name = "weave-isolation-check"; labels = @{ "weave.io/role" = "sandbox"; "app.kubernetes.io/part-of" = "weave" } }
            spec = [ordered]@{
                restartPolicy = "Never"; automountServiceAccountToken = $false; enableServiceLinks = $false
                runtimeClassName = $(if ($info[$t].Runtime) { $info[$t].Runtime } else { $null })   # as WEAVE's sandboxes
                activeDeadlineSeconds = 120
                securityContext = @{ runAsNonRoot = $true; runAsUser = 10001; seccompProfile = @{ type = "RuntimeDefault" } }
                containers = @(@{
                    name = "probe"; image = $SandboxImage; imagePullPolicy = "IfNotPresent"
                    command = @("python", "-c", $code)
                    resources = @{ limits = @{ cpu = "200m"; memory = "128Mi" }; requests = @{ cpu = "50m"; memory = "64Mi" } }
                    securityContext = @{ allowPrivilegeEscalation = $false; readOnlyRootFilesystem = $true; capabilities = @{ drop = @("ALL") } }
                })
            }
        }
        Invoke-Kubectl @("-n", $ns, "delete", "pod", "weave-isolation-check", "--ignore-not-found", "--wait=true") | Out-Null
        try {
            $created = Invoke-Kubectl @("-n", $ns, "create", "-f", "-", "--as=$sa") ($pod | ConvertTo-Json -Depth 10 -Compress)
            if ($LASTEXITCODE -ne 0) { Write-Check "sandbox: WEAVE can start a locked-down sandbox pod" "created" $created }
            else {
                $done = Invoke-Kubectl @("-n", $ns, "wait", "pod/weave-isolation-check", "--for=jsonpath={.status.phase}=Succeeded", "--timeout=150s")
                $logs = Invoke-Kubectl @("-n", $ns, "logs", "weave-isolation-check")
                $r = ConvertFrom-ProbeOutput $logs
                $kernel = if ($logs -match '(?m)^kernel=(.+)$') { $Matches[1].Trim() } else { "" }
                if ($info[$t].Runtime -eq "gvisor") {
                    Write-Check "sandbox: runs in the gVisor kernel, not the node's" "gvisor" $(if ($kernel -match 'gvisor') { "gvisor" } else { "kernel '$kernel'" })
                } elseif ($info[$t].Runtime) {
                    Write-Host "INFO  sandbox runs on RuntimeClass '$($info[$t].Runtime)', kernel '$kernel'"
                } else {
                    Write-Skip "sandbox: kernel isolation (gVisor)" "sandboxes use the default runtime, sharing the node's kernel '$kernel'"
                }
                if ($r.Count -eq 0) { Write-Check "sandbox: probe pod ran" "ran" "did not finish: $done" }
                else {
                    Write-Check "sandbox: no route to the internet (1.1.1.1:443)" "blocked" (Get-Result $r "internet")
                    Write-Check "sandbox: no DNS / model API by name" "blocked" (Get-Result $r "dns-name")
                    Write-Check "sandbox: no access to the Kubernetes API" "blocked" (Get-Result $r "k8s-api")
                    if ($info[$t].Ip) { Write-Check "sandbox: cannot reach its own WEAVE console" "blocked" (Get-Result $r "own-console") }
                }
            }
        } finally {
            Invoke-Kubectl @("-n", $ns, "delete", "pod", "weave-isolation-check", "--ignore-not-found", "--wait=false") | Out-Null
        }
    }
}

if ($known.Count -lt 2) {
    Write-Host ""; Write-Skip "cross-tenant checks" "need at least two tenants"
} else {
    foreach ($a in $known) {
        Write-Host "`n== $a -> other tenants" -ForegroundColor Cyan
        $sa = $info[$a].Sa
        $targets = @()
        foreach ($b in $known | Where-Object { $_ -ne $a }) {
            $nsB = $info[$b].Ns
            Write-Check "rbac: $a cannot list pods of $b" "no" (Test-Can $nsB list pods $sa)
            Write-Check "rbac: $a cannot exec into pods of $b" "no" (Test-Can $nsB create pods/exec $sa)
            Write-Check "rbac: $a cannot read volumes of $b (pvc)" "no" (Test-Can $nsB get persistentvolumeclaims $sa)
            $targets += , @("svc-$b", "weave.$nsB.svc.cluster.local", 8765)
            if ($info[$b].Ip) { $targets += , @("ip-$b", $info[$b].Ip, 8765) }
        }
        if (-not $info[$a].Running) { Write-Skip "network from $a" "weave-0 is not running"; continue }
        $r = Invoke-ConsoleProbe $info[$a].Ns $targets
        foreach ($b in $known | Where-Object { $_ -ne $a }) {
            if (-not $info[$b].Running) { Write-Skip "network: $a -> $b's console" "$b is not running"; continue }
            Write-Check "network: $a cannot reach $b's console by service name" "blocked" (Get-Result $r "svc-$b")
            Write-Check "network: $a cannot reach $b's console by pod IP" "blocked" (Get-Result $r "ip-$b")
        }
    }

    Write-Host "`n== audit chains" -ForegroundColor Cyan
    $keys = @{}
    foreach ($t in $known | Where-Object { $info[$_].Running }) {
        $fp = Invoke-Kubectl @("-n", $info[$t].Ns, "exec", "-i", "weave-0", "-c", "weave", "--", "python", "-") `
            "import hashlib`nfrom weave.control import audit`nprint(hashlib.sha256(audit._key()).hexdigest()[:16])"
        if ($fp -match '^[0-9a-f]{16}$') { $keys[$t] = $fp }   # a fingerprint, never the key itself
    }
    if ($keys.Count -lt 2) { Write-Skip "every tenant has its own audit key" "fewer than two running tenants answered" }
    else {
        $dupes = @($keys.Values | Group-Object | Where-Object { $_.Count -gt 1 })
        Write-Check "every tenant has its own audit key ($($keys.Count) compared)" "all different" $(if ($dupes) { "shared by: " + (($keys.GetEnumerator() | Where-Object { $dupes.Name -contains $_.Value } | ForEach-Object Key) -join ', ') } else { "all different" })
    }
}

Write-Host "`n$script:Passed passed, $script:Failed failed, $script:Skipped skipped" -ForegroundColor $(if ($script:Failed) { "Red" } else { "Green" })
if ($script:Failed) { exit 1 }
