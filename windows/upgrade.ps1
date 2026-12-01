# Upgrades this jddesk installation to the latest GitHub release.
# User configuration (jddesk.ini) is preserved.

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"  # Invoke-WebRequest is very slow with the progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Repo = "jaedolph/jddesk"
$InstallDir = $PSScriptRoot
$VersionFile = Join-Path $InstallDir "version.txt"
$DistDir = Join-Path $InstallDir "__main__.dist"

Write-Host "Checking for the latest jddesk release..."
$release = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases/latest"
$latest = $release.tag_name
$asset = $release.assets | Where-Object { $_.name -like "*-windows-amd64.zip" } | Select-Object -First 1
if (-not $asset) {
    throw "Release $latest does not contain a Windows zip file (it may still be building, try again in a few minutes)"
}

$current = $null
if (Test-Path $VersionFile) {
    $current = (Get-Content $VersionFile -Raw).Trim()
}
Write-Host "Installed version: $(if ($current) { $current } else { 'unknown' })"
Write-Host "Latest version:    $latest"

if ($current -eq $latest) {
    Write-Host "jddesk is already up to date."
    exit 0
}

$answer = Read-Host "Upgrade to $latest? [Y/n]"
if ($answer -and $answer -notmatch "^[Yy]") {
    Write-Host "Upgrade cancelled."
    exit 0
}

# jddesk.exe cannot be replaced while it is running
$running = Get-Process -Name "jddesk" -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.StartsWith($InstallDir, [StringComparison]::OrdinalIgnoreCase) }
if ($running) {
    $answer = Read-Host "jddesk is currently running and must be stopped to upgrade. Stop it now? [Y/n]"
    if ($answer -and $answer -notmatch "^[Yy]") {
        Write-Host "Upgrade cancelled."
        exit 0
    }
    $running | Stop-Process -Force
    $running | Wait-Process -Timeout 30 -ErrorAction SilentlyContinue
}

$tempDir = Join-Path ([IO.Path]::GetTempPath()) ("jddesk-upgrade-" + [Guid]::NewGuid())
New-Item -ItemType Directory -Path $tempDir | Out-Null
try {
    $zipPath = Join-Path $tempDir $asset.name
    Write-Host "Downloading $($asset.name)..."
    Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $zipPath -UseBasicParsing

    Write-Host "Extracting..."
    $extractDir = Join-Path $tempDir "extracted"
    Expand-Archive -Path $zipPath -DestinationPath $extractDir

    # the zip contains a single top level "jddesk" folder
    $newDir = Join-Path $extractDir "jddesk"
    if (-not (Test-Path (Join-Path $newDir "__main__.dist"))) {
        throw "Unexpected zip layout: could not find __main__.dist in $($asset.name)"
    }

    Write-Host "Installing $latest..."
    # keep the old binaries until the new ones are in place so we can roll back
    $backupDir = "$DistDir.old"
    if (Test-Path $backupDir) { Remove-Item -Recurse -Force $backupDir }
    if (Test-Path $DistDir) { Rename-Item $DistDir $backupDir }
    try {
        Move-Item (Join-Path $newDir "__main__.dist") $DistDir
    } catch {
        if (Test-Path $backupDir) { Rename-Item $backupDir $DistDir }
        throw
    }
    if (Test-Path $backupDir) { Remove-Item -Recurse -Force $backupDir }

    # copy remaining files (scripts, README etc.), never overwrite the user's config
    Get-ChildItem $newDir -File | Where-Object { $_.Name -ne "jddesk.ini" } |
        Copy-Item -Destination $InstallDir -Force

    Set-Content -Path $VersionFile -Value $latest
    Write-Host "Successfully upgraded jddesk to $latest."
    if ($running) {
        Write-Host "jddesk was stopped for the upgrade, run 'run.bat' to start it again."
    }
} finally {
    Remove-Item -Recurse -Force $tempDir -ErrorAction SilentlyContinue
}
