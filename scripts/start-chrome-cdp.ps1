param(
    [int]$Port = 9222,
    [string]$ProfileDir = (Join-Path $env:USERPROFILE "chrome_debug_profile"),
    [string]$ChromePath = "C:\Program Files\Google\Chrome\Application\chrome.exe",
    [string]$StartUrl = "https://aistudio.google.com/apps"
)

$ErrorActionPreference = "Stop"
$versionUrl = "http://127.0.0.1:$Port/json/version"

try {
    $existing = Invoke-RestMethod -Uri $versionUrl -TimeoutSec 2 -ErrorAction Stop
    Write-Host "[chrome-cdp] Already running on $versionUrl ($($existing.Browser))"
    exit 0
} catch {
    # Not running yet; launch Chrome below.
}

if (-not (Test-Path $ChromePath)) {
    Write-Error "Chrome executable not found at $ChromePath. Pass -ChromePath explicitly."
    exit 1
}

if (-not (Test-Path $ProfileDir)) {
    New-Item -ItemType Directory -Path $ProfileDir -Force | Out-Null
}

$argsList = @(
    "--remote-debugging-port=$Port",
    "--user-data-dir=$ProfileDir",
    "--no-first-run",
    "--no-default-browser-check",
    $StartUrl
)

Start-Process -FilePath $ChromePath -ArgumentList $argsList | Out-Null
Write-Host "[chrome-cdp] Launched Chrome with CDP on port $Port (profile: $ProfileDir)"
Write-Host "[chrome-cdp] Sign into Google AI Studio in the visible Chrome window if prompted."
