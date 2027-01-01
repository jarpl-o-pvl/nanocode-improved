# NanoCode installer for Windows (PowerShell 5.1+ and PowerShell 7).
# Usage (PowerShell): irm https://raw.githubusercontent.com/jarpl-o-pvl/nanocode-improved/main/install.ps1 | iex
# Or double-click install.bat.
$ErrorActionPreference = "Stop"
try {
    $Repo = if ($env:NANOCODE_REPO) { $env:NANOCODE_REPO } else { "jarpl-o-pvl/nanocode-improved" }
    $Prefix = if ($env:NANOCODE_PREFIX) { $env:NANOCODE_PREFIX } else { Join-Path $env:LOCALAPPDATA "NanoCode" }
    $LibDir = Join-Path $Prefix "lib"
    $BinDir = Join-Path $Prefix "bin"
    $DepsDir = Join-Path $LibDir "pydeps"
    $Tmp = Join-Path $env:TEMP ("nanocode-" + [guid]::NewGuid().ToString())

    function Say([string]$Text) { Write-Host $Text }

    # ------------------------------------------------------------ find Python 3.10+
    function Test-Python([string]$Exe, [string[]]$PreArgs) {
        try {
            $out = & $Exe @PreArgs -c "import sys; print(sys.executable); raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) {
                $exePath = ($out | Select-Object -First 1).ToString().Trim()
                if ($exePath -and (Test-Path $exePath)) { return $exePath }
            }
        } catch { }
        return $null
    }

    $Py = $null
    $Candidates = @()
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $Candidates += ,@("py.exe", @("-3"))
    }
    foreach ($name in @("python.exe", "python3.exe")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { $Candidates += ,@($cmd.Source, @()) }
    }
    foreach ($ver in @("312", "313", "311", "310", "314")) {
        $p = Join-Path $env:LOCALAPPDATA "Programs\Python\Python$ver\python.exe"
        if (Test-Path $p) { $Candidates += ,@($p, @()) }
        $p = Join-Path $env:ProgramFiles "Python$ver\python.exe"
        if (Test-Path $p) { $Candidates += ,@($p, @()) }
    }
    foreach ($c in $Candidates) {
        $found = Test-Python $c[0] $c[1]
        if ($found) { $Py = $found; break }
    }

    if (-not $Py) {
        Say "Python 3.10+ not found. Trying to install Python 3.12 with winget..."
        if (Get-Command winget.exe -ErrorAction SilentlyContinue) {
            try {
                & winget.exe install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements | Out-Null
            } catch { }
            foreach ($ver in @("312", "313")) {
                $p = Join-Path $env:LOCALAPPDATA "Programs\Python\Python$ver\python.exe"
                if (Test-Path $p) {
                    $found = Test-Python $p @()
                    if ($found) { $Py = $found; break }
                }
            }
        }
    }
    if (-not $Py) {
        throw "Python 3.10 or newer is required. Install it from https://www.python.org/downloads/windows/ (check 'Add python.exe to PATH') and run the installer again."
    }
    Say "Using Python: $Py"
    $PyVersion = (& $Py -c "import sys; print('%d.%d.%d' % sys.version_info[:3])").Trim()
    Say "Python version: $PyVersion"

    New-Item -ItemType Directory -Path $Tmp -Force | Out-Null
    try {
        # -------------------------------------------------------------- download
        function Save-Url([string]$Url, [string]$Dest) {
            try {
                [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
            } catch { }
            try {
                Invoke-WebRequest -Uri $Url -OutFile $Dest -UseBasicParsing -TimeoutSec 120
                if ((Test-Path $Dest) -and ((Get-Item $Dest).Length -gt 0)) { return $true }
            } catch { }
            try {
                & curl.exe -fsSL --retry 2 -o $Dest $Url 2>$null
                if ((Test-Path $Dest) -and ((Get-Item $Dest).Length -gt 0)) { return $true }
            } catch { }
            try {
                & $Py -c "import sys, urllib.request; req=urllib.request.Request(sys.argv[1], headers={'User-Agent':'NanoCode-installer'}); open(sys.argv[2],'wb').write(urllib.request.urlopen(req, timeout=120).read())" $Url $Dest 2>$null
                if ((Test-Path $Dest) -and ((Get-Item $Dest).Length -gt 0)) { return $true }
            } catch { }
            return $false
        }

        $ZipUrls = @(
            "https://github.com/$Repo/archive/refs/heads/main.zip",
            "https://github.com/$Repo/releases/download/v1.0.1/nanocode-1.0.1.zip"
        )
        $Src = $null
        $n = 0
        foreach ($url in $ZipUrls) {
            $n += 1
            $Zip = Join-Path $Tmp "nanocode-$n.zip"
            Say "Downloading sources: $url"
            if (-not (Save-Url $url $Zip)) { continue }
            $Dest = Join-Path $Tmp "src-$n"
            New-Item -ItemType Directory -Path $Dest -Force | Out-Null
            $ok = $false
            try {
                Expand-Archive -Path $Zip -DestinationPath $Dest -Force
                $ok = $true
            } catch {
                try {
                    & $Py -c "import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" $Zip $Dest 2>$null
                    if ($LASTEXITCODE -eq 0) { $ok = $true }
                } catch { }
            }
            if (-not $ok) { continue }
            if (Test-Path (Join-Path $Dest "nanocode")) {
                $Src = $Dest
            } else {
                $dirs = Get-ChildItem -Path $Dest -Directory
                foreach ($d in $dirs) {
                    if (Test-Path (Join-Path $d.FullName "nanocode")) { $Src = $d.FullName; break }
                }
            }
            if ($Src) { break }
        }
        if (-not $Src) {
            throw "Could not download NanoCode sources. Check the network and the repository $Repo."
        }

        # --------------------------------------------------------------- install
        Say "Installing to $LibDir ..."
        New-Item -ItemType Directory -Path $LibDir -Force | Out-Null
        New-Item -ItemType Directory -Path $BinDir -Force | Out-Null
        $TargetPkg = Join-Path $LibDir "nanocode"
        if (Test-Path $TargetPkg) { Remove-Item $TargetPkg -Recurse -Force }
        Copy-Item (Join-Path $Src "nanocode") $TargetPkg -Recurse

        function Invoke-Patcher([string]$ScriptRel, [string[]]$ScriptArgs) {
            $script = Join-Path $Src $ScriptRel
            if (-not (Test-Path $script)) { return }
            try {
                $output = & $Py $script @ScriptArgs 2>&1
                if ($output) { Say ($output | Out-String).Trim() }
            } catch {
                Say "Patch warning ($ScriptRel): $($_.Exception.Message)"
            }
        }
        $TuiPath = Join-Path $TargetPkg "tui.py"
        Invoke-Patcher "scripts\patch_tui_install.py" @($TuiPath)
        Invoke-Patcher "scripts\patch_reasoning_toggle.py" @($TuiPath)
        Invoke-Patcher "scripts\patch_smart_edit.py" @($TuiPath)
        Invoke-Patcher "scripts\patch_windows.py" @($LibDir)

        # remove stale bytecode
        Get-ChildItem -Path $LibDir -Directory -Recurse -Filter "__pycache__" -ErrorAction SilentlyContinue |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

        # ------------------------------------------------- windows-curses for TUI
        $cursesOk = $false
        try {
            & $Py -c "import curses" 2>$null
            if ($LASTEXITCODE -eq 0) { $cursesOk = $true }
        } catch { }
        if (-not $cursesOk) {
            Say "Installing windows-curses (full-screen interface support)..."
            if (Test-Path $DepsDir) { Remove-Item $DepsDir -Recurse -Force -ErrorAction SilentlyContinue }
            New-Item -ItemType Directory -Path $DepsDir -Force | Out-Null
            try {
                & $Py -m pip --version 2>$null | Out-Null
                if ($LASTEXITCODE -ne 0) { & $Py -m ensurepip --upgrade 2>$null | Out-Null }
            } catch { }
            try {
                $pipOut = & $Py -m pip install --disable-pip-version-check --no-input --only-binary=:all: --target $DepsDir windows-curses 2>&1
                if ($LASTEXITCODE -eq 0) { $cursesOk = $true }
                else { Say "pip: $((($pipOut | Out-String).Trim() -split "`r?`n" | Select-Object -Last 3) -join ' ')" }
            } catch { }
            if (-not $cursesOk) {
                Say "WARNING: windows-curses is not installed. The full-screen interface needs it."
                Say "Run: `"$Py`" -m pip install windows-curses"
                Say "Python 3.10-3.13 is recommended (there may be no windows-curses wheel for newer versions)."
            }
        }

        # ------------------------------------------------------------- entry file
        $Entry = Join-Path $LibDir "nanocode-entry.py"
        $EntryCode = @'
import os
import sys
_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)
_deps = os.path.join(_here, "pydeps")
if os.path.isdir(_deps):
    sys.path.insert(0, _deps)
from nanocode.cli import main
if __name__ == "__main__":
    raise SystemExit(main())
'@
        [System.IO.File]::WriteAllText($Entry, $EntryCode.Replace("`r`n", "`n"), (New-Object System.Text.UTF8Encoding($false)))

        # ------------------------------------------------------------- launchers
        $PyForCmd = $Py
        $pyLauncher = Join-Path $env:SystemRoot "py.exe"
        if (($Py -match "\\WindowsApps\\") -and (Test-Path $pyLauncher)) {
            # Store alias is unreliable in batch files; prefer the py launcher.
            $PyForCmd = $pyLauncher
        }
        $BatLines = @(
            "@echo off",
            "setlocal",
            "chcp 65001 >nul 2>nul",
            "set `"PYTHONUTF8=1`"",
            "set `"PYTHONIOENCODING=utf-8`"",
            "`"$PyForCmd`" -X utf8 `"$Entry`" %*",
            "exit /b %ERRORLEVEL%"
        )
        $BatText = ($BatLines -join "`r`n") + "`r`n"
        $Oem = [System.Text.Encoding]::GetEncoding([System.Globalization.CultureInfo]::CurrentCulture.TextInfo.OEMCodePage)
        [System.IO.File]::WriteAllText((Join-Path $BinDir "nanocode.cmd"), $BatText, $Oem)

        # PowerShell script launcher (works even when .CMD is blocked by policy).
        $Ps1Entry = @"
& "$Py" -X utf8 "$Entry" @args
exit `$LASTEXITCODE
"@
        [System.IO.File]::WriteAllText((Join-Path $BinDir "nanocode.ps1"), $Ps1Entry, (New-Object System.Text.UTF8Encoding($false)))

        # ------------------------------------------------------- PATH (user + now)
        $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
        if ($null -eq $userPath) { $userPath = "" }
        $parts = $userPath -split ";" | Where-Object { $_ -ne "" }
        if (-not ($parts | Where-Object { $_.TrimEnd("\") -ieq $BinDir.TrimEnd("\") })) {
            $newPath = if ($userPath.Trim()) { $userPath.TrimEnd(";") + ";" + $BinDir } else { $BinDir }
            [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
            try {
                if (-not ("Win32.NanoCodeNative" -as [type])) {
                    Add-Type -Name NanoCodeNative -Namespace Win32 -MemberDefinition '[DllImport("user32.dll", SetLastError=true, CharSet=CharSet.Auto)] public static extern IntPtr SendMessageTimeout(IntPtr hWnd, uint Msg, UIntPtr wParam, string lParam, uint fuFlags, uint uTimeout, out UIntPtr lpdwResult);'
                }
                $res = [UIntPtr]::Zero
                [Win32.NanoCodeNative]::SendMessageTimeout([IntPtr]0xffff, 0x1A, [UIntPtr]::Zero, "Environment", 2, 5000, [ref]$res) | Out-Null
            } catch { }
            Say "Added $BinDir to user PATH. Open a new terminal to use it there."
        }
        if ($env:Path -notlike "*$BinDir*") { $env:Path = "$env:Path;$BinDir" }

        # ------------------------------------------------------------- verify run
        $verOut = & $Py -X utf8 $Entry --version 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "NanoCode was installed, but does not start: $verOut"
        }
        Say "Checked: $(($verOut | Out-String).Trim())"
        Say "Done: NanoCode installed to $Prefix"
        Say "If the command is not found in a new terminal, run: `$env:Path += `";$BinDir`""
        if (-not $env:WT_SESSION) {
            Say "Tip: use Windows Terminal (wt.exe) for the best full-screen look (emoji, mouse, colors)."
        }
        If ($cursesOk) { Say "Full-screen interface is ready: just run  nanocode" }
        Else { Say "Run  nanocode  (basic mode works; install windows-curses to get the full-screen interface)" }
        Say "No need to download again: nanocode is installed."
    } finally {
        Remove-Item $Tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
} catch {
    Write-Host ""
    Write-Host ("ERROR: " + $_.Exception.Message) -ForegroundColor Red
    Write-Host "Nothing was changed, or the old version stayed. Fix the problem and run the command again."
}
