# relay-push.ps1 - push relay output back to GitHub so olliE reads it directly.
# no more sending files through chat.
#
# setup (once, on THIS machine only):
#   create a GitHub personal access token (scope: repo, or public_repo for a
#   public repo) and save it either as environment variable RELAY_TOKEN or as
#   file relay-token.txt next to this script. the token never goes anywhere
#   except api.github.com. never send it to olliE.
#
# usage: powershell -NoProfile -ExecutionPolicy Bypass -File relay-push.ps1
#   [-Repo owner/name] [-Branch relay-data]
#   default repo is belopus445-source/11 - if your account cannot write there,
#   create your OWN public repo (any name) and pass -Repo yourname/thatname,
#   then tell olliE the name.

param(
    [string]$Repo = "belopus445-source/11",
    [string]$Branch = "relay-data"
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

$token = $env:RELAY_TOKEN
if (-not $token) {
    $tf = Join-Path $here "relay-token.txt"
    if (Test-Path $tf) { $token = (Get-Content $tf -Raw).Trim() }
}
if (-not $token) {
    Write-Host "[push] no token (RELAY_TOKEN or relay-token.txt) - skip, send relay-out.txt manually"
    exit 0
}

$hdr = @{
    "Authorization" = "Bearer $token"
    "User-Agent"    = "ollie-relay"
    "Accept"        = "application/vnd.github+json"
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

$stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

$out = Join-Path $here "relay-out.txt"
if (Test-Path $out) {
    $b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($out))
    try {
        Push-Blob "relay/relay-out.txt" $b64 "relay-out $stamp"
        Write-Host "[push] relay-out.txt -> $Repo@$Branch ($stamp)"
    } catch {
        Write-Host "[push] FAILED: $($_.Exception.Message)"
        Write-Host "[push] hint: 404/403 = no write access -> create your own PUBLIC repo,"
        Write-Host "        run with -Repo yourname/yourrepo, tell olliE the name"
        exit 1
    }
}

# newest screenshot, if present and small enough
$shots = Get-ChildItem -Path $here -Filter "*.png" -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match "screen" -and $_.Length -lt 4MB } |
    Sort-Object LastWriteTime -Descending
if ($shots) {
    $b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($shots[0].FullName))
    try {
        Push-Blob "relay/screen.png" $b64 "relay screen $stamp ($($shots[0].Name))"
        Write-Host "[push] $($shots[0].Name) -> relay/screen.png"
    } catch {
        Write-Host "[push] screen FAILED: $($_.Exception.Message)"
    }
}
exit 0
