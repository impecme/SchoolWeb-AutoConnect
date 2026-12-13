param([string]$PythonExe)

$ErrorActionPreference = "Stop"
$projectRoot = $PSScriptRoot
Set-Location -LiteralPath $projectRoot
$launcherArgs = @()
if (-not $PythonExe) {
    $candidate = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($candidate -and ((& $candidate.Source --version 2>&1 | Out-String).Trim() -match '^Python 3\.13\.')) {
        $PythonExe = $candidate.Source
    } else {
        $PythonExe = (Get-Command py.exe -ErrorAction Stop).Source
        $launcherArgs = @("-3.13")
    }
}
$pythonVersion = (& $PythonExe @launcherArgs -c "import platform,struct; print(platform.python_version(), struct.calcsize('P')*8)" | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $pythonVersion -notmatch '^3\.13\.\d+ 64$') {
    throw "Choose a 64-bit Python 3.13 interpreter with -PythonExe."
}
$pyInstallerVersion = (& $PythonExe @launcherArgs -m PyInstaller --version | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $pyInstallerVersion -ne "6.22.2") {
    throw "Install requirements-build.txt into the selected interpreter (PyInstaller 6.22.2 required)."
}
$releaseVersion = (& $PythonExe @launcherArgs -c "from schoolnet_autoconnect import __version__; print(__version__)" | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $releaseVersion -notmatch '^\d+\.\d+\.\d+$') { throw "Invalid project version." }
Write-Host "Building $releaseVersion with Python $pythonVersion and PyInstaller $pyInstallerVersion"

function Get-ProjectPath([string]$RelativePath) {
    $path = [IO.Path]::GetFullPath((Join-Path $projectRoot $RelativePath))
    if (-not $path.StartsWith($projectRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Output path outside the project: $path"
    }
    for ($part = $path; $part -ne $projectRoot; $part = [IO.Path]::GetDirectoryName($part)) {
        $item = Get-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue
        if ($item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Refusing to publish through a reparse point: $part"
        }
    }
    return $path
}

function Move-Output([string]$FromName, [string]$ToName) {
    $source = Get-ProjectPath $FromName
    $target = Get-ProjectPath $ToName
    if ([IO.Directory]::Exists($source)) {
        [IO.Directory]::Move($source, $target)
    } else {
        [IO.File]::Move($source, $target)
    }
}

# A fresh COLLECT directory keeps stale DLLs from entering the manifest or ZIP.
$run = "build/$releaseVersion-$([Guid]::NewGuid().ToString('N'))"
$distPath = Get-ProjectPath "$run/dist"
$workPath = Get-ProjectPath "$run/work"
$specPath = Get-ProjectPath "$run/spec"
& $PythonExe @launcherArgs -m PyInstaller --onedir --contents-directory _internal --console --name SchoolWebAutoConnect `
    --version-file (Join-Path $projectRoot "version_info.txt") --distpath $distPath `
    --workpath $workPath --specpath $specPath (Join-Path $projectRoot "autoconnect.py")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

$bundleName = "$run/dist/SchoolWebAutoConnect"
$bundlePath = Get-ProjectPath $bundleName
$executable = Get-Item -LiteralPath (Join-Path $bundlePath "SchoolWebAutoConnect.exe")
if ($executable.VersionInfo.FileVersion -ne $releaseVersion) { throw "EXE file version mismatch." }
$archiveName = "SchoolWebAutoConnect-$releaseVersion-win64.zip"
$stagedArchive = Get-ProjectPath "$run/$archiveName"
& $PythonExe @launcherArgs -B -m schoolnet_autoconnect.bundle $projectRoot $bundlePath $stagedArchive
if ($LASTEXITCODE -ne 0) { throw "Release archive validation failed." }
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $stagedArchive).Hash.ToLowerInvariant()
Set-Content -LiteralPath ($stagedArchive + ".sha256") -Value "$hash  $archiveName" -Encoding ascii

# Move complete outputs on the same volume. Keep prior outputs in this build's
# workspace, including any unrelated files someone placed in the old release.
$outputs = [ordered]@{ release = $bundleName }
$outputs[$archiveName] = "$run/$archiveName"
$outputs["$archiveName.sha256"] = "$run/$archiveName.sha256"
$undo = [Collections.Stack]::new()
try {
    foreach ($name in $outputs.Keys) {
        $existing = Get-Item -LiteralPath (Get-ProjectPath $name) -Force -ErrorAction SilentlyContinue
        if ($existing) {
            if ($existing.PSIsContainer -ne ($name -eq "release")) { throw "Unexpected output type: $name" }
            $backup = "$run/previous-$name"
            Move-Output $name $backup
            $undo.Push(@($backup, $name))
        }
        Move-Output $outputs[$name] $name
        $undo.Push(@($name, $outputs[$name]))
    }
} catch {
    while ($undo.Count) {
        $move = $undo.Pop()
        Move-Output $move[0] $move[1]
    }
    throw
}
Write-Host "Archive: $(Join-Path $projectRoot $archiveName)"
Write-Host "SHA256: $hash"
