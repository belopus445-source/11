# pcwork-push.ps1 - push pcwork results back to GitHub so olliE reads them.
# same token setup as relay-push.ps1: RELAY_TOKEN env var or relay-token.txt
# next to this script. the token never goes anywhere except api.github.com.
#
# usage: powershell -NoProfile -ExecutionPolicy Bypass -File pcwork-push.ps1 [status]

param(
    [string]$Repo = "belopus445-source/11",
    [string]$Branch = "relay-data",
    [string]$Only = ""
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

$token = $env:RELAY_TOKEN
if (-not $token) {
    $tf = Join-Path $here "relay-token.txt"
    if (Test-Path $tf) { $token = (Get-Content $tf -Raw).Trim() }
}
if (-not $token) {
    Write-Host "[push] no token (RELAY_TOKEN or relay-token.txt) - skip upload"
    exit 0
}

$hdr = @{
    "Authorization" = "Bearer $token"
    "User-Agent"    = "ollie-relay"
    "Accept"        = "application/vnd.github+json"
}

function Ensure-Branch {
    try {
        Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/git/refs/heads/$Branch" -Headers $hdr | Out-Null
        return
    } catch { }
    $sha = $null
    try {
        $r = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo" -Headers $hdr
        $b = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/git/refs/heads/$($r.default_branch)" -Headers $hdr
        $sha = $b.object.sha
    } catch { }
    if (-not $sha) { Write-Host "[push] cannot resolve default branch sha"; return }
    $body = @{ ref = "refs/heads/$Branch"; sha = $sha } | ConvertTo-Json
    try {
        Invoke-RestMethod -Method Post -Uri "https://api.github.com/repos/$Repo/git/refs" `
            -Headers $hdr -ContentType "application/json" -Body $body | Out-Null
    } catch {
        Write-Host "[push] branch create failed: $($_.ErrorDetails.Message)"
    }
}

function Push-Blob([string]$relpath, [string]$b64, [string]$msg) {
    $url = "https://api.github.com/repos/$Repo/contents/$relpath"
    $sha = $null
    try {
        $r = Invoke-RestMethod -Uri "$url`?ref=$Branch" -Headers $hdr
        $sha = $r.sha
    } catch { }
    $body = @{ message = $msg; content = $b64; branch = $Branch }
    if ($sha) { $body["sha"] = $sha }
    $json = $body | ConvertTo-Json
    Invoke-RestMethod -Method Put -Uri $url -Headers $hdr `
        -ContentType "application/json; charset=utf-8" -Body $json | Out-Null
}

function Push-File([string]$local, [string]$remote, [string]$stamp) {
    $p = Join-Path $here $local
    if (-not (Test-Path $p)) { return }
    $b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($p))
    try {
        Push-Blob $remote $b64 "$local $stamp"
        Write-Host "[push] $local -> $remote"
    } catch {
        Write-Host "[push] $local FAILED: $($_.ErrorDetails.Message)"
    }
}

Ensure-Branch
$stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

if ($Only -eq "status") {
    Push-File "pcwork-status.txt" "relay/pcwork-status.txt" $stamp
    exit 0
}
Push-File "pcwork-out.txt" "relay/pcwork-out.txt" $stamp
Push-File "gilla-servers.log" "relay/gilla-servers.log" $stamp
Push-File "pcwork-status.txt" "relay/pcwork-status.txt" $stamp
exit 0
