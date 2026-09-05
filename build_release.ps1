$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $projectRoot
$releaseVersion = "0.2.0"
$requiredPyInstallerVersion = "6.22.2"

if (-not (Get-Command py.exe -ErrorAction SilentlyContinue)) {
    throw "Python Launcher (py.exe) not found. Install Python 3.13."
}

$pythonVersion = (& py.exe -3.13 -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -ne 0) {
    throw "Python 3.13 not found. Install Python 3.13."
}
if (-not $pythonVersion.StartsWith("3.13.")) {
    throw "Expected Python 3.13, found $pythonVersion."
}

$pyInstallerVersion = (& py.exe -3.13 -m PyInstaller --version 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller not found. Run: py -3.13 -m pip install -r requirements-build.txt"
}
if ($pyInstallerVersion -ne $requiredPyInstallerVersion) {
    throw "Expected PyInstaller $requiredPyInstallerVersion, found $pyInstallerVersion. Run: py -3.13 -m pip install -r requirements-build.txt"
}
Write-Host "Python: $pythonVersion"
Write-Host "PyInstaller: $pyInstallerVersion"

$releasePath = Join-Path $projectRoot "release"
$workPath = Join-Path $projectRoot "build"
$specPath = Join-Path $projectRoot "build-spec"

foreach ($path in @($releasePath, $workPath, $specPath)) {
    if (Test-Path -LiteralPath $path) {
        Remove-Item -LiteralPath $path -Recurse -Force
    }
}

& py.exe -3.13 -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --console `
    --name "SchoolWebAutoConnect" `
    --version-file (Join-Path $projectRoot "version_info.txt") `
    --distpath $releasePath `
    --workpath $workPath `
    --specpath $specPath `
    (Join-Path $projectRoot "autoconnect.py")

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed."
}

Copy-Item -LiteralPath (Join-Path $projectRoot "install_one_click.cmd") -Destination $releasePath
Copy-Item -LiteralPath (Join-Path $projectRoot "configure_one_click.cmd") -Destination $releasePath
Copy-Item -LiteralPath (Join-Path $projectRoot "uninstall_one_click.cmd") -Destination $releasePath
Copy-Item -LiteralPath (Join-Path $projectRoot "README.md") -Destination $releasePath

$archivePath = Join-Path $projectRoot "SchoolWebAutoConnect-$releaseVersion-win64.zip"
$checksumPath = $archivePath + ".sha256"
Compress-Archive -Path (Join-Path $releasePath "*") -DestinationPath $archivePath -CompressionLevel Optimal -Force
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $archivePath).Hash.ToLowerInvariant()
Set-Content -LiteralPath $checksumPath -Value ($hash + "  " + (Split-Path -Leaf $archivePath)) -Encoding ascii

Write-Host "Release package created: $releasePath"
Write-Host "Archive: $archivePath"
Write-Host "SHA256: $checksumPath"
Write-Host "Double-click install_one_click.cmd for first-time setup and startup installation."
