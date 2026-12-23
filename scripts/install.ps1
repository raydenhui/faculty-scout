<#
.SYNOPSIS
    One-line installer for Faculty Scout on Windows PowerShell.

.EXAMPLE
    irm https://raw.githubusercontent.com/raydenhui/faculty-scout/main/scripts/install.ps1 | iex

.EXAMPLE
    .\scripts\install.ps1 -Extras all
#>
[CmdletBinding()]
param(
    [string]$Extras = "api,mcp",
    [string]$From = "git+https://github.com/raydenhui/faculty-scout.git",
    [string]$PythonVersion = "3.12",
    [switch]$SkipBrowser
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Ensure-Uv {
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        return
    }
    Write-Host "Installing uv (Python package manager)..."
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression

    $localBin = Join-Path $HOME ".local\bin"
    $cargoBin = Join-Path $HOME ".cargo\bin"
    $env:PATH = "$localBin;$cargoBin;$env:PATH"

    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw "uv was installed but is not on PATH yet. Open a new PowerShell window and re-run."
    }
}

function Build-InstallSpec {
    param([string]$Source, [string]$ExtraList)
    if ([string]::IsNullOrWhiteSpace($ExtraList) -or $ExtraList -eq "none") {
        return $Source
    }
    if ($Source -match '^(git\+|https?://)') {
        return "faculty-scout[$ExtraList] @ $Source"
    }
    return "${Source}[${ExtraList}]"
}

Ensure-Uv

$localBin = Join-Path $HOME ".local\bin"
$env:PATH = "$localBin;$env:PATH"

$spec = Build-InstallSpec -Source $From -ExtraList $Extras
Write-Host "Installing Faculty Scout ($spec)..."
uv tool install --upgrade --python $PythonVersion $spec

if (-not $SkipBrowser) {
    $fscoutCmd = Get-Command fscout -ErrorAction SilentlyContinue
    $fscoutExe = if ($fscoutCmd) { $fscoutCmd.Source } else { Join-Path $localBin "fscout.exe" }
    if (Test-Path $fscoutExe) {
        Write-Host "Installing Playwright Chromium..."
        & $fscoutExe install-browser
    } else {
        Write-Warning "fscout is not on PATH yet; restart PowerShell and run 'fscout install-browser'."
    }
}

Write-Host ""
Write-Host "Faculty Scout is installed!"
Write-Host ""
Write-Host "Next steps:"
Write-Host "  1. Open a new PowerShell window (if ~/.local/bin was just added to PATH)."
Write-Host "  2. Run guided setup in your workspace folder:"
Write-Host "       mkdir faculty-workspace; cd faculty-workspace"
Write-Host "       fscout setup"
Write-Host "  3. Add your first university and scrape:"
Write-Host '       fscout targets add "MIT" --department "Computer Science" --link "https://www.eecs.mit.edu/role/faculty/"'
Write-Host "       fscout run"
