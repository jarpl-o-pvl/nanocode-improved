# NanoCode installer for Windows (PowerShell).
# Usage: irm https://raw.githubusercontent.com/jarpl-o-pvl/nanocode-improved/main/install.ps1 | iex
$ErrorActionPreference = "Stop"
$Repo = if ($env:NANOCODE_REPO) { $env:NANOCODE_REPO } else { "jarpl-o-pvl/nanocode-improved" }
$Prefix = if ($env:NANOCODE_PREFIX) { $env:NANOCODE_PREFIX } else { Join-Path $env:LOCALAPPDATA "NanoCode" }
$LibDir = Join-Path $Prefix "lib"
$BinDir = Join-Path $Prefix "bin"
$Tmp = Join-Path $env:TEMP ("nanocode-" + [guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $Tmp -Force | Out-Null
try {
    $Url = "https://github.com/$Repo/archive/refs/heads/main.zip"
    $Zip = Join-Path $Tmp "nanocode.zip"
    Write-Host "Downloading NanoCode..."
    Invoke-WebRequest -Uri $Url -OutFile $Zip -UseBasicParsing
    Expand-Archive -Path $Zip -DestinationPath $Tmp -Force
    $Src = Get-ChildItem -Path $Tmp -Directory | Where-Object { Test-Path (Join-Path $_.FullName "nanocode") } | Select-Object -First 1
    if (-not $Src) { throw "source folder not found" }
    $Src = $Src.FullName
    New-Item -ItemType Directory -Path $LibDir -Force | Out-Null
    New-Item -ItemType Directory -Path $BinDir -Force | Out-Null
    if (Test-Path (Join-Path $LibDir "nanocode")) { Remove-Item (Join-Path $LibDir "nanocode") -Recurse -Force }
    Copy-Item (Join-Path $Src "nanocode") (Join-Path $LibDir "nanocode") -Recurse
    $Entry = Join-Path $LibDir "nanocode-entry.py"
    @"
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from nanocode.cli import main
if __name__ == "__main__":
    raise SystemExit(main())
"@ | Set-Content -Path $Entry -Encoding UTF8
    $Launcher = Join-Path $BinDir "nanocode.cmd"
    @"
@echo off
python "$Entry" %*
"@ | Set-Content -Path $Launcher -Encoding ASCII
    # Add bin dir to user PATH if missing, and to the current session too.
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($userPath -notlike "*$BinDir*") {
        [Environment]::SetEnvironmentVariable("Path", "$userPath;$BinDir", "User")
        Write-Host "Added $BinDir to user PATH. Restart terminal."
    }
    if ($env:Path -notlike "*$BinDir*") { $env:Path = "$env:Path;$BinDir" }
    Write-Host "NanoCode installed to $Prefix"
    Write-Host "Run: nanocode"
    Write-Host "No need to download again: nanocode is installed."
} finally {
    Remove-Item $Tmp -Recurse -Force -ErrorAction SilentlyContinue
}
