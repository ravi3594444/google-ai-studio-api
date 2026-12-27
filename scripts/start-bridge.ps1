param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8790,
    [string]$DriverMode = "cdp",
    [string]$CdpUrl = "http://127.0.0.1:9222",
    [string]$DataDir = (Join-Path $env:USERPROFILE ".aistudio-bridge"),
    [string]$SelectorsFile = "",
    [switch]$Headless
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot

$pyCandidates = @(
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe")
)
$pyExe = $null
foreach ($cand in $pyCandidates) {
    if ($cand -and (Test-Path $cand)) {
        $pyExe = $cand
        break
    }
}
if (-not $pyExe) {
    $cmd = Get-Command python3 -ErrorAction SilentlyContinue
    if ($cmd) { $pyExe = $cmd.Source }
}
if (-not $pyExe) {
    $cmd = Get-Command py -ErrorAction SilentlyContinue
    if ($cmd) { $pyExe = $cmd.Source }
}
if (-not $pyExe) {
    Write-Error "Python 3 not found. Install Python 3.12+ or update PATH."
    exit 1
}

$cmdArgs = @(
    "-m", "aistudio_bridge.server",
    "--host", $BindHost,
    "--port", "$Port",
    "--driver-mode", $DriverMode,
    "--cdp-url", $CdpUrl,
    "--data-dir", $DataDir
)
if ($SelectorsFile -ne "") {
    $cmdArgs += @("--selectors-file", $SelectorsFile)
}
if ($Headless) {
    $cmdArgs += "--headless"
}

Push-Location $repoRoot
try {
    Write-Host "[bridge] Starting server at http://${BindHost}:${Port} (driver=$DriverMode)"
    & $pyExe @cmdArgs
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
