# Removes the orphaned "Google Chrome" MSI registration that Google's x64 enterprise MSI leaves on Windows on ARM.
#
# On ARM the x64 MSI never installs chrome.exe, but Windows Installer still records the product, so osquery's
# `programs` (and Fleet) list Google Chrome as installed, and Fleet's uninstall fails with 1603 every time.
# Seen on soak hosts 629, 863, 864 (2026-11-29): product {B3DB5E18-7FDA-3432-9931-2E60D41BD242} (157.0.8103.79),
# upgrade code {C1DFDF69-5945-32F2-A35E-EE94C99C7CF4}, empty InstallLocation, no Uninstall key.
#
# Touches only that product's Windows Installer keys and its cached .msi under C:\Windows\Installer. It never
# touches C:\Program Files\Google (Google Drive lives there), Google Updater, or any other product.
# Refuses to change anything if chrome.exe exists. Safe to run again: with nothing left it reports and exits 0.
# Run as SYSTEM (a Fleet script). $Apply = $false reports what it would remove and changes nothing.

$Apply = $true

$ErrorActionPreference = 'Stop'
$ProductCode = '{B3DB5E18-7FDA-3432-9931-2E60D41BD242}'
$UpgradeCode = '{C1DFDF69-5945-32F2-A35E-EE94C99C7CF4}'

function Pack-Guid([string]$g) {
    # Windows Installer's "packed" GUID: first three groups reversed, the rest byte-swapped in pairs
    $h = $g.Trim('{}').Replace('-', '')
    $rev = { param($s) -join ($s.ToCharArray()[($s.Length - 1)..0]) }
    $out = (& $rev $h.Substring(0, 8)) + (& $rev $h.Substring(8, 4)) + (& $rev $h.Substring(12, 4))
    for ($i = 16; $i -lt 32; $i += 2) { $out += [string]$h[$i + 1] + [string]$h[$i] }
    return $out.ToUpper()
}

$P = Pack-Guid $ProductCode
$U = Pack-Guid $UpgradeCode
if ($P -ne '81E5BD3BADF723439913E2064DB12D24') { Write-Output "packed GUID mismatch ($P); nothing changed"; exit 2 }

$chrome = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
            "$([Environment]::GetFolderPath('ProgramFilesX86'))\Google\Chrome\Application\chrome.exe") | Where-Object { Test-Path $_ }
if ($chrome) { Write-Output "chrome.exe is installed ($($chrome -join ', ')); not an orphan, nothing changed"; exit 3 }

$userData = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Installer\UserData\S-1-5-18\Products\$P"
$props = Get-ItemProperty "$userData\InstallProperties" -ErrorAction SilentlyContinue
if ($props -and $props.InstallLocation) {
    Write-Output "InstallLocation is '$($props.InstallLocation)'; not the empty orphan, nothing changed"; exit 3
}

$keys = @(
    "HKLM:\SOFTWARE\Classes\Installer\Products\$P",
    "HKLM:\SOFTWARE\Classes\Installer\Features\$P",
    $userData,
    "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\$ProductCode",
    "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\$ProductCode"
) | Where-Object { Test-Path $_ }
$upgradeKeys = @("HKLM:\SOFTWARE\Classes\Installer\UpgradeCodes\$U",
                 "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Installer\UpgradeCodes\$U") |
    Where-Object { (Test-Path $_) -and ((Get-Item $_).GetValueNames() -contains $P) }
$msi = $null
if ($props -and $props.LocalPackage -and ($props.LocalPackage -like "$env:windir\Installer\*.msi") -and (Test-Path $props.LocalPackage)) {
    $msi = $props.LocalPackage
}

if (-not ($keys -or $upgradeKeys -or $msi)) { Write-Output "no Google Chrome orphan registration found; nothing to do"; exit 0 }

$mode = if ($Apply) { 'removing' } else { 'DRY RUN, would remove' }
foreach ($k in $keys) { Write-Output "$mode key $k" }
foreach ($k in $upgradeKeys) { Write-Output "$mode value $P from $k" }
if ($msi) { Write-Output "$mode cached package $msi" }
if (-not $Apply) { exit 0 }

foreach ($k in $keys) { Remove-Item -Path $k -Recurse -Force }
foreach ($k in $upgradeKeys) {
    Remove-ItemProperty -Path $k -Name $P -Force
    if (-not (Get-Item $k).GetValueNames().Count -and -not (Get-ChildItem $k)) { Remove-Item -Path $k -Force }
}
if ($msi) { Remove-Item -Path $msi -Force }

$left = @($keys + $upgradeKeys) | Where-Object { Test-Path "$_" } |
    Where-Object { $_ -notlike '*UpgradeCodes*' -or ((Get-Item $_).GetValueNames() -contains $P) }
if ($left) { Write-Output "still present: $($left -join ', ')"; exit 1 }
Write-Output "done: Google Chrome $ProductCode registration removed"
exit 0
