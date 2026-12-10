$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
$stageRoot = Join-Path $projectRoot 'build\portable-stage'
$stageBundle = Join-Path $stageRoot 'SBM'
$packageRoot = Join-Path $projectRoot 'build\portable-package'
$packageBundle = Join-Path $packageRoot 'SBM'
$liveBundle = Join-Path $projectRoot 'dist\SBM'
if (-not (Test-Path -LiteralPath $venvPython)) {
    throw "Create the project virtual environment first: $venvPython was not found."
}

Push-Location $projectRoot
$previousTclLibrary = $env:TCL_LIBRARY
$previousTkLibrary = $env:TK_LIBRARY
try {
    & $venvPython -m pip install -r requirements.txt pyinstaller
    if ($LASTEXITCODE -ne 0) { throw 'Installing SBM packaging dependencies failed.' }

    # Some Windows Python distributions install Tcl/Tk under <base>\tcl rather
    # than <base>\tcl8.6 and do not set these environment variables. PyInstaller
    # treats Tkinter as unavailable in that case and silently excludes it.
    $pythonBase = (& $venvPython -c 'import sys; print(sys.base_prefix)').Trim()
    $tclLibrary = Join-Path $pythonBase 'tcl\tcl8.6'
    $tkLibrary = Join-Path $pythonBase 'tcl\tk8.6'
    if ((Test-Path -LiteralPath (Join-Path $tclLibrary 'init.tcl')) -and
        (Test-Path -LiteralPath (Join-Path $tkLibrary 'tk.tcl'))) {
        $env:TCL_LIBRARY = $tclLibrary
        $env:TK_LIBRARY = $tkLibrary
    }

    $bundleArgs = @(
        '-m', 'PyInstaller', '--noconfirm', '--clean', '--windowed', '--onedir',
        '--name', 'SBM', '--distpath', $stageRoot, '--workpath', 'build\pyinstaller',
        '--icon', 'static\images\sbm-app.ico',
        '--add-data', 'templates;templates',
        '--add-data', 'static;static',
        '--add-data', 'migrations;migrations',
        '--hidden-import', 'logging.config',
        '--hidden-import', 'tkinter',
        '--collect-all', 'pillow_heif',
        '--collect-all', 'pystray',
        '--collect-all', 'qrcode',
        '--collect-all', 'flask_migrate',
        '--collect-all', 'flask_sqlalchemy',
        '--collect-all', 'sqlalchemy',
        '--collect-all', 'alembic',
        '--collect-all', 'psycopg',
        '--collect-all', 'psutil',
        '--hidden-import', 'clipboard_bridge',
        'launcher.py'
    )
    & $venvPython @bundleArgs
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed to build SBM.' }

    Set-Content -LiteralPath (Join-Path $stageBundle 'portable.mode') -Value 'SBM portable mode' -Encoding ascii
    @'
SBM Portable

Run SBM.exe. It stays in the Windows notification area (system tray).
Right-click the tray icon for Open admin, Show phone QR code, Test URL
notification, or Exit SBM.
The first run opens the one-time administrator setup dialog.

While signed in, open Remote mouse from the transfer page to use a phone
touchpad to control the laptop cursor. One finger moves, two fingers scroll,
and the on-screen buttons click or drag.

Open /clipboard on a phone for the no-login text sender, or create the iPhone
Share Sheet text or image Shortcut described in the project README. The image
Shortcut sends its image file to /api/clipboard/image.
Standalone HTTP or HTTPS URLs sent to the clipboard show a small SBM popup
near the lower-right corner; click it to open the URL in the default browser.
For remote use, configure the ngrok authtoken once with `ngrok config add-authtoken`.
SBM starts and stops the loopback bridge tunnel with the tray app. The bridge
supports clipboard transfer and secret-scoped, read-only file shares; it does
not expose the general drive browser or admin pages. Never tunnel port 8000.
Share links expire and can optionally require a passcode. See data/ngrok.log
for ngrok status details and the project README for recipient and link guidance.

The data folder is created beside SBM.exe on first launch. Keep it when updating;
it contains accounts, audit history, the secret key, cached thumbnails, and
resumable upload staging. Completed files go to the destination selected during
first-admin setup (initially SBM_SAVE_DIR or D:\Documents\transfer).
'@ | Set-Content -LiteralPath (Join-Path $stageBundle 'README-Portable.txt') -Encoding utf8

    # Package clean staged files so local accounts and secrets never enter the ZIP.
    $resolvedBuildRoot = [System.IO.Path]::GetFullPath((Join-Path $projectRoot 'build'))
    $resolvedPackageRoot = [System.IO.Path]::GetFullPath($packageRoot)
    $expectedPackageRoot = [System.IO.Path]::GetFullPath((Join-Path $projectRoot 'build\portable-package'))
    if ($resolvedPackageRoot -ne $expectedPackageRoot -or -not $resolvedPackageRoot.StartsWith($resolvedBuildRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to replace package staging outside the build directory: $resolvedPackageRoot"
    }
    if (Test-Path -LiteralPath $packageRoot) { Remove-Item -LiteralPath $packageRoot -Recurse -Force }
    New-Item -ItemType Directory -Path $packageRoot | Out-Null
    New-Item -ItemType Directory -Path $packageBundle | Out-Null
    Copy-Item -Path (Join-Path $stageBundle '*') -Destination $packageBundle -Recurse -Force

    $portableZip = Join-Path $projectRoot 'dist\SBM-Portable.zip'
    if (Test-Path -LiteralPath $portableZip) { Remove-Item -LiteralPath $portableZip -Force }
    Compress-Archive -Path $packageBundle -DestinationPath $portableZip -CompressionLevel Optimal

    # Never remove or overwrite files from a running portable app. The ZIP is
    # already complete, so users can close SBM and rerun the build to update it.
    $expectedExe = [System.IO.Path]::GetFullPath((Join-Path $liveBundle 'SBM.exe'))
    $runningSbm = Get-Process -Name 'SBM' -ErrorAction SilentlyContinue | Where-Object {
        try { [System.IO.Path]::GetFullPath($_.Path) -eq $expectedExe } catch { $false }
    }
    if ($runningSbm) {
        Write-Warning 'SBM is running. The portable ZIP is ready; close SBM and rerun this build to refresh the existing app folder.'
    } else {
        $resolvedLiveBundle = [System.IO.Path]::GetFullPath($liveBundle)
        $expectedLiveBundle = [System.IO.Path]::GetFullPath((Join-Path $projectRoot 'dist\SBM'))
        if ($resolvedLiveBundle -ne $expectedLiveBundle) { throw "Unexpected portable app path: $resolvedLiveBundle" }
        if (-not (Test-Path -LiteralPath $liveBundle)) { New-Item -ItemType Directory -Path $liveBundle | Out-Null }
        $oldInternal = Join-Path $liveBundle '_internal'
        if (Test-Path -LiteralPath $oldInternal) {
            $expectedInternal = [System.IO.Path]::GetFullPath((Join-Path $liveBundle '_internal'))
            if ([System.IO.Path]::GetFullPath($oldInternal) -ne $expectedInternal) { throw "Unexpected app directory: $oldInternal" }
            Remove-Item -LiteralPath $oldInternal -Recurse -Force
        }
        $oldExe = Join-Path $liveBundle 'SBM.exe'
        if (Test-Path -LiteralPath $oldExe) { Remove-Item -LiteralPath $oldExe -Force }
        Copy-Item -Path (Join-Path $stageBundle '*') -Destination $liveBundle -Recurse -Force
    }
    Write-Host "Portable package created: $portableZip"
} finally {
    $env:TCL_LIBRARY = $previousTclLibrary
    $env:TK_LIBRARY = $previousTkLibrary
    Pop-Location
}
