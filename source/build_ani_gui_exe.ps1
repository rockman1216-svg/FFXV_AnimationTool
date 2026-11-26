<#
.SYNOPSIS
    Builds a single-file Windows executable `FFXV_Ani_Converter.exe` via PyInstaller
    inside a clean, isolated virtual environment (`.build_venv_ani`).

.DESCRIPTION
    Compiles `standalone_ani_gui.py` (with `assets\*` bundled) into a windowed
    standalone executable using `FFXV_Ani_Converter.spec`.

    Avoids bloated base conda installations (such as `miniconda3` base, which can
    stall on `import PyInstaller`) by automatically creating or reusing a minimal
    isolated venv (`.build_venv_ani`) containing only Python stdlib + PyInstaller.

    Works both from the repository (`tools\build_ani_gui_exe.ps1`, writing to
    `build\dist\FFXV_Ani_Converter.exe`) and from the standalone source package
    (`standalone\source\build_ani_gui_exe.ps1`, writing to `dist\FFXV_Ani_Converter.exe`).

    Noesis is NOT bundled; users configure their local `Noesis.exe`/`Noesis64.exe`
    inside the GUI or download it from https://www.richwhitehouse.com/.

.PARAMETER PythonExe
    Optional base Python 3 interpreter used to create `.build_venv_ani`. If omitted,
    auto-detects a clean standalone CPython 3.10-3.14 install (avoiding conda base).

.PARAMETER VenvDir
    Optional path for the isolated build virtual environment (defaults to
    `<repo>\.build_venv_ani` inside the repo or `<script_dir>\.build_venv_ani` standalone).

.PARAMETER DistDir
    Optional output directory for `FFXV_Ani_Converter.exe`.

.PARAMETER UseSpec
    Build using `FFXV_Ani_Converter.spec` (default: $true). Pass `-UseSpec:$false`
    to invoke PyInstaller CLI flags directly.
#>
param(
    [string]$PythonExe = "",
    [string]$VenvDir = "",
    [string]$DistDir = "",
    [bool]$UseSpec = $true
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ParentDir = Split-Path -Parent $ScriptDir
$InRepoTools = ((Split-Path -Leaf $ScriptDir) -ieq "tools") -and (Test-Path (Join-Path $ParentDir ".git"))

$SourcePy = Join-Path $ScriptDir "standalone_ani_gui.py"
$SpecFile = Join-Path $ScriptDir "FFXV_Ani_Converter.spec"
if (-not (Test-Path $SpecFile)) {
    $SpecFile = Join-Path $ScriptDir "FFXV_PS4_AniToGLB.spec"
}

if (-not $VenvDir) {
    if ($InRepoTools) {
        $VenvDir = Join-Path $ParentDir ".build_venv_ani"
    } else {
        $VenvDir = Join-Path $ScriptDir ".build_venv_ani"
    }
}

if (-not $DistDir) {
    if ($InRepoTools) {
        $DistDir = Join-Path $ParentDir "build\dist"
        $WorkDir = Join-Path $ParentDir "build\pyinstaller"
    } else {
        $DistDir = Join-Path $ScriptDir "dist"
        $WorkDir = Join-Path $ScriptDir "build"
    }
} else {
    $WorkDir = Join-Path (Split-Path -Parent $DistDir) "pyinstaller_work"
}

function Test-CleanPython {
    param([string]$Exe)
    if (-not $Exe -or -not (Test-Path $Exe)) { return $false }
    if ($Exe -match "WindowsApps") { return $false }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $probe = & $Exe -c "import sys, tkinter, venv; print(sys.version_info[:2])" 2>$null
        return ($LASTEXITCODE -eq 0 -and $probe)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Find-CleanBasePython {
    # 1. Explicit standard CPython directories (prefer 3.10-3.13, then 3.14 — skip conda base)
    $candidates = New-Object System.Collections.Generic.List[string]
    foreach ($ver in @("Python313", "Python312", "Python311", "Python310", "Python314")) {
        $candidates.Add((Join-Path "$env:LOCALAPPDATA\Programs\Python" "$ver\python.exe"))
        $candidates.Add("C:\$ver\python.exe")
        $candidates.Add("C:\Program Files\$ver\python.exe")
    }
    foreach ($cand in $candidates) {
        if (Test-CleanPython $cand) {
            return $cand
        }
    }

    # 2. Windows Python Launcher (`py.exe`)
    $pyLaunchers = @()
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) { $pyLaunchers += $pyCmd.Source }
    $localLauncher = Join-Path "$env:LOCALAPPDATA\Programs\Python\Launcher" "py.exe"
    if (Test-Path $localLauncher) { $pyLaunchers += $localLauncher }
    foreach ($launcher in $pyLaunchers) {
        foreach ($tag in @("-3.13", "-3.12", "-3.11", "-3.10", "-3")) {
            $resolved = & $launcher $tag -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $resolved) {
                $exe = ($resolved | Select-Object -First 1).Trim()
                if ($exe -notmatch "conda" -and (Test-CleanPython $exe)) {
                    return $exe
                }
            }
        }
    }

    # 3. Non-conda `python` on PATH
    foreach ($cmd in (Get-Command python -All -ErrorAction SilentlyContinue)) {
        $src = $cmd.Source
        if ($src -notmatch "conda" -and (Test-CleanPython $src)) {
            return $src
        }
    }
    return ""
}

$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    if (-not $PythonExe) {
        $PythonExe = Find-CleanBasePython
    }
    if ($PythonExe) {
        Write-Host "Creating clean isolated build venv at $VenvDir using $PythonExe..." -ForegroundColor Cyan
        & $PythonExe -m venv $VenvDir
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPython)) {
            Write-Error "Failed to create build virtual environment at $VenvDir."
        }
    } else {
        # Last-resort fallback: isolated minimal conda env (never base)
        $condaExe = Get-Command conda -ErrorAction SilentlyContinue
        if (-not $condaExe -and (Test-Path "$env:USERPROFILE\miniconda3\Scripts\conda.exe")) {
            $condaExe = Get-Item "$env:USERPROFILE\miniconda3\Scripts\conda.exe"
        }
        if (-not $condaExe) {
            Write-Error "No clean Python 3.10+ interpreter found. Pass -PythonExe <path\to\python.exe>."
        }
        Write-Host "Creating minimal isolated conda build env at $VenvDir..." -ForegroundColor Cyan
        & $condaExe.FullName create -y -p $VenvDir python=3.11 pip
        $VenvPython = Join-Path $VenvDir "python.exe"
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPython)) {
            Write-Error "Failed to create minimal conda build environment at $VenvDir."
        }
    }
}

Write-Host "Using isolated build Python: $VenvPython" -ForegroundColor Cyan
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $VenvPython -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)" 2>$null
$hasPyi = ($LASTEXITCODE -eq 0)
if (-not $hasPyi) {
    Write-Host "Installing PyInstaller inside $VenvDir..." -ForegroundColor Cyan
    & $VenvPython -m pip install --disable-pip-version-check --upgrade pip setuptools wheel pyinstaller
    $pipRc = $LASTEXITCODE
    $ErrorActionPreference = $prevEap
    if ($pipRc -ne 0) {
        Write-Error "Failed to install PyInstaller into $VenvDir (exit code $pipRc)."
    }
}

$ErrorActionPreference = "Continue"
$pyiOut = & $VenvPython -m PyInstaller --version 2>&1
$verRc = $LASTEXITCODE
$ErrorActionPreference = $prevEap
if ($verRc -ne 0) {
    Write-Error "PyInstaller check failed in $VenvPython (exit code $verRc): $pyiOut"
}
$pyiVer = ($pyiOut | Select-Object -First 1)
Write-Host "PyInstaller version: $pyiVer" -ForegroundColor Cyan

if ($UseSpec -and (Test-Path $SpecFile)) {
    $PyArgs = @(
        "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--distpath", $DistDir,
        "--workpath", $WorkDir,
        $SpecFile
    )
} else {
    $PyArgs = @(
        "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name", "FFXV_Ani_Converter",
        "--paths", $ScriptDir,
        "--hidden-import", "assets",
        "--hidden-import", "assets.ani_cross_build",
        "--hidden-import", "assets.gmdl_to_gltf",
        "--hidden-import", "assets.license_guardrails",
        "--hidden-import", "assets.msgpack_lite",
        "--distpath", $DistDir,
        "--workpath", $WorkDir,
        "--specpath", $ScriptDir,
        $SourcePy
    )
}

Write-Host "Building standalone FFXV_Ani_Converter.exe..." -ForegroundColor Cyan
$ErrorActionPreference = "Continue"
& $VenvPython @PyArgs
$buildRc = $LASTEXITCODE
$ErrorActionPreference = $prevEap
if ($buildRc -ne 0) {
    Write-Error "PyInstaller build failed with exit code $buildRc."
}

$OutExe = Join-Path $DistDir "FFXV_Ani_Converter.exe"
if (-not (Test-Path $OutExe)) {
    Write-Error "Expected output executable not found: $OutExe"
}

Write-Host "Running headless smoke test (--self-test)..." -ForegroundColor Cyan
$proc = Start-Process -FilePath $OutExe -ArgumentList "--self-test" -Wait -PassThru -NoNewWindow
if ($proc.ExitCode -ne 0) {
    Write-Error "Standalone executable --self-test failed with exit code $($proc.ExitCode)."
}

$sizeMB = [math]::Round((Get-Item $OutExe).Length / 1MB, 2)
Write-Host "[OK] Built & verified standalone executable: $OutExe ($sizeMB MB)" -ForegroundColor Green
