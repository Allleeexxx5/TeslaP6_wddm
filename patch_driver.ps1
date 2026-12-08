<#
.SYNOPSIS
    Interactive, few-clicks patcher for NVIDIA Tesla WDDM + power limit on
    driver 582.99 (Tesla P6 / GP104 and Tesla P40 / GP102).

    It takes an extracted driver folder, makes a patched copy, applies the WDDM
    gate patch and the power-limit driver patch, signs it, and optionally installs
    it. The physical vBIOS is never touched.

.DESCRIPTION
    Steps, each confirmed:
      1. locate Python and the source driver folder (an extracted Display.Driver),
      2. choose the card and target wattage,
      3. copy the folder and patch its nvlddmkm.sys (WDDM gates + power limit),
      4. sign the .sys and .cat with a trusted test certificate,
      5. optionally install the package and enable WDDM.

    Requires Windows Test Mode (bcdedit /set testsigning on; reboot) and
    Secure Boot / HVCI off before a patched driver will load.

    Run it from the repo folder (double-click or: right-click > Run with PowerShell).
    It self-elevates because signing and installing need Administrator.
#>

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
if (-not $Root) { $Root = Split-Path -Parent $MyInvocation.MyCommand.Definition }

# ------------------------------------------------------------- elevate ---
$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "Signing and installing need Administrator - relaunching elevated..." -ForegroundColor Yellow
    $self = $MyInvocation.MyCommand.Definition
    Start-Process powershell -Verb RunAs -ArgumentList @(
        "-NoExit", "-ExecutionPolicy", "Bypass", "-File", "`"$self`"")
    return
}

function Write-Head($t) { Write-Host "`n=== $t ===" -ForegroundColor Cyan }

function Select-Option($title, $items) {
    # $items: array of @{Label=..; Value=..}; returns the chosen Value
    Write-Host "`n$title" -ForegroundColor Cyan
    for ($i = 0; $i -lt $items.Count; $i++) {
        Write-Host ("  [{0}] {1}" -f ($i + 1), $items[$i].Label)
    }
    while ($true) {
        $r = Read-Host "Choice"
        if ($r -match '^\d+$' -and [int]$r -ge 1 -and [int]$r -le $items.Count) {
            return $items[[int]$r - 1].Value
        }
        Write-Host "Enter a number 1..$($items.Count)." -ForegroundColor Red
    }
}
function Confirm-Yes($q, $defaultYes = $true) {
    $hint = if ($defaultYes) { "[Y/n]" } else { "[y/N]" }
    $r = (Read-Host "$q $hint").Trim().ToLower()
    if ($r -eq "") { return $defaultYes }
    return ($r -eq "y" -or $r -eq "yes")
}

# ------------------------------------------------------------- python ---
function Find-Python {
    $c = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $known = Join-Path $env:LOCALAPPDATA "Programs\Python\Python315\python.exe"
    if (Test-Path $known) { return $known }
    $f = Get-ChildItem (Join-Path $env:LOCALAPPDATA "Programs\Python") -Filter python.exe -Recurse -ErrorAction SilentlyContinue |
         Select-Object -First 1
    if ($f) { return $f.FullName }
    $c = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }   # py launcher
    return $null
}
function Invoke-Py([string[]]$ScriptArgs) {
    & $PY @ScriptArgs
    if ($LASTEXITCODE -ne 0) { throw "Python step failed (exit $LASTEXITCODE): $($ScriptArgs -join ' ')" }
}

# NVIDIA installers are 7-Zip self-extracting archives.
function Find-SevenZip {
    foreach ($p in @("$env:ProgramFiles\7-Zip\7z.exe", "${env:ProgramFiles(x86)}\7-Zip\7z.exe")) {
        if (Test-Path $p) { return $p }
    }
    $c = Get-Command 7z.exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    return $null
}
function Expand-NvidiaInstaller($exe, $dest) {
    $sz = Find-SevenZip
    if (-not $sz) {
        Write-Host "7-Zip not found. Install it (winget install 7zip.7zip), or extract the installer" -ForegroundColor Red
        Write-Host "manually, then re-run and pick the extracted Display.Driver folder." -ForegroundColor Red
        return $null
    }
    if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
    New-Item -ItemType Directory -Path $dest | Out-Null
    Write-Host "Extracting with 7-Zip ($sz) - this takes a minute and ~1.5 GB..." -ForegroundColor Cyan
    & $sz x "$exe" "-o$dest" -y | Out-Null
    if ($LASTEXITCODE -ne 0) { Write-Host "7-Zip extraction failed (exit $LASTEXITCODE)." -ForegroundColor Red; return $null }
    # prefer the nvlddmkm.sys that sits in a Display.Driver folder
    $sys = Get-ChildItem $dest -Filter nvlddmkm.sys -Recurse -ErrorAction SilentlyContinue |
           Sort-Object { $_.DirectoryName -notmatch 'Display\.Driver' } | Select-Object -First 1
    if (-not $sys) { Write-Host "No nvlddmkm.sys in the extracted files - not an NVIDIA driver installer?" -ForegroundColor Red; return $null }
    return $sys.DirectoryName
}

$PY = Find-Python
if (-not $PY) {
    Write-Host "Python was not found. Install Python 3 from https://www.python.org/downloads/ " -ForegroundColor Red
    Write-Host "(tick 'Add to PATH'), then re-run this script." -ForegroundColor Red
    Read-Host "Press Enter to exit"; return
}
Write-Head "NVIDIA Tesla WDDM + power-limit patcher (driver 582.99)"
Write-Host "Python: $PY"

# --------------------------------------------------- source driver folder ---
# The source is an extracted NVIDIA 582.99 'Display.Driver' (nvlddmkm.sys, *.inf, *.cat).
$howSrc = Select-Option "How do you want to provide the 582.99 driver?" @(
    @{Label = "I already have an extracted Display.Driver folder"; Value = "folder" },
    @{Label = "Extract it from the NVIDIA installer .exe (needs 7-Zip)"; Value = "exe" })
if ($howSrc -eq "exe") {
    $exe = (Read-Host "Path to the NVIDIA 582.99 installer .exe").Trim('"')
    if (-not (Test-Path $exe)) { Write-Host "File not found: $exe" -ForegroundColor Red; Read-Host "Enter to exit"; return }
    $src = Expand-NvidiaInstaller $exe (Join-Path $Root "_nvidia_extracted")
    if (-not $src) { Read-Host "Enter to exit"; return }
    Write-Host "Using extracted driver: $src" -ForegroundColor Green
} else {
    $defaultSrc = Join-Path $Root "Display.Driver"
    Write-Host "`n(Get 582.99 from nvidia.com; extract the installer with 7-Zip, or run setup and copy from"
    Write-Host " C:\NVIDIA\DisplayDriver\582.99\...\Display.Driver.)"
    $src = Read-Host "Path to source Display.Driver [Enter = $defaultSrc]"
    if ([string]::IsNullOrWhiteSpace($src)) { $src = $defaultSrc }
    $src = $src.Trim('"')
}
$sysSrc = Join-Path $src "nvlddmkm.sys"
if (-not (Test-Path $sysSrc)) { Write-Host "nvlddmkm.sys not found in $src" -ForegroundColor Red; Read-Host "Enter to exit"; return }
$catSrc = Get-ChildItem $src -Filter *.cat -ErrorAction SilentlyContinue | Select-Object -First 1
$infSrc = Get-ChildItem $src -Filter nv_dispwi.inf -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $catSrc) { Write-Host "Warning: no .cat in $src - install may complain." -ForegroundColor Yellow }

# ------------------------------------------------------------- choices ---
$card = Select-Option "Which card?" @(
    @{Label = "Tesla P6  (GP104, stock 90 W)";  Value = "p6" },
    @{Label = "Tesla P40 (GP102, stock 250 W)"; Value = "p40" })
if ($card -eq "p6") {
    $watts = Select-Option "Target power limit?" @(
        @{Label = "100 W (factory-safe for this chassis)"; Value = 100 },
        @{Label = "110 W"; Value = 110 })
    $enableBat = Join-Path $Root "enable_wddm_p6.bat"
} else {
    $watts = Select-Option "Target power limit?" @(
        @{Label = "300 W (Linux host-RAM research target)"; Value = 300 })
    $enableBat = Join-Path $Root "enable_wddm.bat"
}
$doWddm = Confirm-Yes "Apply the WDDM gate patch too? (a Tesla needs WDDM)" $true

$outName = "Display.Driver_{0}_PL{1}" -f $card.ToUpper(), $watts
$out = Join-Path $Root $outName
$sysOut = Join-Path $out "nvlddmkm.sys"

Write-Head "Summary"
Write-Host "  Source : $src"
Write-Host "  Card   : $card    Target: $watts W    WDDM patch: $doWddm"
Write-Host "  Output : $out"
if (-not (Confirm-Yes "Proceed?" $true)) { Write-Host "Cancelled."; return }

# ------------------------------------------------------------- build ---
Write-Head "Copying driver folder"
if (Test-Path $out) {
    if (-not (Confirm-Yes "$outName exists - overwrite?" $false)) { Write-Host "Cancelled."; return }
    Remove-Item -Recurse -Force $out
}
Copy-Item -Recurse -Force $src $out
Write-Host "  -> $out"

if ($doWddm) {
    Write-Head "Applying WDDM gate patch"
    Invoke-Py @((Join-Path $Root "patch_p40_wddm.py"), $sysOut, $sysOut)
}

Write-Head "Applying power-limit patch ($card $watts W)"
Invoke-Py @((Join-Path $Root "patch_powerlimit.py"), $sysOut, $sysOut, $card, "$watts")

Write-Head "Signing"
& (Join-Path $Root "sign_driver.ps1") -DriverDir $out
if ($LASTEXITCODE -ne 0 -and $null -ne $LASTEXITCODE) { throw "Signing failed." }

Write-Host "`nPatched & signed driver is ready in:" -ForegroundColor Green
Write-Host "  $out" -ForegroundColor Green

# ------------------------------------------------------------- install ---
Write-Head "Install"
Write-Host "Requires Test Mode ON (bcdedit /set testsigning on; reboot) and Secure Boot/HVCI OFF."
$tm = (bcdedit | Select-String -SimpleMatch "testsigning") -join " "
if ($tm -notmatch "Yes") {
    Write-Host "Test Mode appears OFF. Enable it now with:  bcdedit /set testsigning on   then reboot." -ForegroundColor Yellow
    if (Confirm-Yes "Set testsigning on now (takes effect after reboot)?" $false) {
        bcdedit /set testsigning on | Out-Host
        Write-Host "Reboot, then re-run this script and install." -ForegroundColor Yellow
    }
}
if (Confirm-Yes "Install the patched driver now (pnputil /add-driver /install)?" $false) {
    if (-not $infSrc) { Write-Host "No nv_dispwi.inf found - cannot install automatically." -ForegroundColor Red }
    else {
        $infOut = Join-Path $out "nv_dispwi.inf"
        pnputil /add-driver "$infOut" /install | Out-Host
        Write-Host "`nEnabling WDDM..." -ForegroundColor Cyan
        if (Test-Path $enableBat) { & cmd /c "`"$enableBat`"" }
        Write-Host "`nVerify with:  nvidia-smi -q -d POWER   (Max/Default Power Limit should be $watts W)" -ForegroundColor Green
    }
} else {
    Write-Host "`nTo install later:" -ForegroundColor Cyan
    Write-Host "  pnputil /add-driver `"$($out)\nv_dispwi.inf`" /install"
    Write-Host "  then run $enableBat"
    Write-Host "  verify: nvidia-smi -q -d POWER"
}
Write-Host "`nDone. To roll back, reinstall the stock 582.99 driver from your source folder." -ForegroundColor Green
Read-Host "Press Enter to exit"
