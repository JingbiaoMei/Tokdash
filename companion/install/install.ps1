<#
.SYNOPSIS
Tokdash Companion installer for Windows (portable build).

.DESCRIPTION
    irm https://raw.githubusercontent.com/JingbiaoMei/Tokdash/main/companion/install/install.ps1 | iex

Pass options through a script block, for example a companion that reads a remote server:

    & ([scriptblock]::Create((irm https://raw.githubusercontent.com/JingbiaoMei/Tokdash/main/companion/install/install.ps1))) -Server https://host.tailnet.ts.net

Finds the newest companion release (or -Version), downloads the portable ZIP and its
detached signature, verifies the signature against the public key embedded below, and
installs into %LOCALAPPDATA%\Programs\TokdashCompanion through a staged swap that puts the
previous copy back on any failure. Re-running upgrades in place and keeps settings and
launch at login. No administrator rights are needed.

A Microsoft Store install is never touched or duplicated: the Store owns its updates.
The Tokdash server is not installed (its background service is Linux/macOS only); run it
where your agents run, for example in WSL, and point the companion at it.

Works in Windows PowerShell 5.1 and PowerShell 7.
#>
[CmdletBinding()]
param(
    [string]$Version = $env:TOKDASH_COMPANION_VERSION,
    [string]$InstallDir = $env:TOKDASH_COMPANION_DEST,
    [string]$Server = $env:TOKDASH_COMPANION_SERVER,
    [switch]$NoLaunch,
    [switch]$NoShortcut,
    [switch]$AllowUnverified,
    [switch]$DryRun,
    [switch]$Uninstall,
    [switch]$PurgeSettings
)

$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 renders the progress bar per chunk, which slows a 70 MB download
# to a crawl.
$ProgressPreference = 'SilentlyContinue'

$Repo = 'JingbiaoMei/Tokdash'
$ScriptUrl = "https://raw.githubusercontent.com/$Repo/main/companion/install/install.ps1"
$DefaultServer = 'http://127.0.0.1:55423'
$ExeName = 'TokdashCompanion.exe'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$RunValue = 'TokdashCompanion'

# BEGIN UPDATE-SIGNING KEYS - generated from companion/update-signing/public-keys.pem by companion/scripts/update_signing.py; do not edit by hand.
$TrustedPublicKeys = @(
    'MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE+1RYGuX1L2iEYTh+5heTHIbCA5g3LF8pZ+xs3n3kXWXtv6M/UDmIDg4fWuyOi1JjaxAOUBcMh9ut+JL1AOcbrA=='
)
# END UPDATE-SIGNING KEYS

if ($env:TOKDASH_COMPANION_ALLOW_UNVERIFIED -eq '1') { $AllowUnverified = $true }

$ApiUrl = "https://api.github.com/repos/$Repo/releases?per_page=100"
$DownloadBase = "https://github.com/$Repo/releases/download"
$Testing = $env:TOKDASH_COMPANION_INSTALLER_TESTING -eq '1'
$SkipExeVersion = $false
$FakeStorePackage = $null
if ($Testing) {
    # Test hooks. Honoured only in test mode, so an ordinary environment variable can never
    # redirect a real install or swap the trusted key.
    Write-Warning 'Installer test mode - download sources and trusted keys may be overridden.'
    if ($env:TOKDASH_COMPANION_API_URL) { $ApiUrl = $env:TOKDASH_COMPANION_API_URL }
    if ($env:TOKDASH_COMPANION_DOWNLOAD_BASE) { $DownloadBase = $env:TOKDASH_COMPANION_DOWNLOAD_BASE }
    if ($null -ne $env:TOKDASH_COMPANION_TEST_KEYS) {
        $TrustedPublicKeys = @($env:TOKDASH_COMPANION_TEST_KEYS -split '\s+' | Where-Object { $_ })
    }
    $SkipExeVersion = $env:TOKDASH_COMPANION_TEST_SKIP_EXE_VERSION -eq '1'
    $FakeStorePackage = $env:TOKDASH_COMPANION_TEST_STORE_PACKAGE
}

# $IsWindows only exists in PowerShell 6+; Windows PowerShell 5.1 runs only on Windows.
$OnWindows = ($PSVersionTable.PSEdition -eq 'Desktop') -or $IsWindows
# Registry, shortcuts, processes and Store packages are real-system state: never touched
# in test mode or off Windows.
$TouchSystem = $OnWindows -and -not $Testing

function Say([string]$Text) { Write-Host $Text }
function Fail([string]$Text) { throw "Tokdash Companion installer: $Text" }

if (-not $OnWindows -and -not $Testing) {
    Fail 'this installer is for Windows. On macOS use install.sh; on Linux use the dashboard (tokdash serve) or tokdash tui.'
}

$LocalAppData = $env:LOCALAPPDATA
if (-not $LocalAppData) { Fail 'LOCALAPPDATA is not set.' }
if (-not $InstallDir) { $InstallDir = Join-Path $LocalAppData 'Programs\TokdashCompanion' }
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)
$SettingsDir = Join-Path $LocalAppData 'TokdashCompanion'
$SettingsFile = Join-Path $SettingsDir 'settings.json'
$ExePath = Join-Path $InstallDir $ExeName
$StartMenu = if ($env:APPDATA) { Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs' } else { $null }
$ShortcutPath = if ($StartMenu) { Join-Path $StartMenu 'Tokdash Companion.lnk' } else { $null }

if ($Version -and $Version -notmatch '^\d+\.\d+\.\d+$') { Fail "-Version must look like 1.2.0, got '$Version'." }
if ($Server) {
    # Written into JSON verbatim, so keep it to a plain http(s) URL.
    if ($Server -notmatch '^https?://[A-Za-z0-9._~:@%-]+(/[A-Za-z0-9._~%/+-]*)?$') {
        Fail "-Server must be a plain http:// or https:// URL, got '$Server'."
    }
    $Server = $Server.TrimEnd('/')
}

function Get-StorePackage {
    if ($FakeStorePackage) { return $FakeStorePackage }
    if (-not $TouchSystem) { return $null }
    try {
        $pkg = Get-AppxPackage -ErrorAction SilentlyContinue | Where-Object { $_.Name -like '*TokdashCompanion*' } | Select-Object -First 1
        if ($pkg) { return $pkg.PackageFullName }
    } catch { }
    return $null
}

function Get-InstalledCompanionProcesses {
    if (-not $TouchSystem) { return @() }
    $prefix = $InstallDir.TrimEnd('\') + '\'
    return @(Get-Process -Name 'TokdashCompanion' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase) })
}

function Stop-InstalledCompanion {
    $procs = Get-InstalledCompanionProcesses
    if ($procs.Count -eq 0) { return $false }
    Say 'Stopping the running companion (settings are saved as you change them)...'
    if ($DryRun) { return $true }
    $procs | Stop-Process -Force
    $procs | ForEach-Object { try { $_.WaitForExit(10000) | Out-Null } catch { } }
    return $true
}

function Get-RunCommand {
    if (-not $TouchSystem) { return $null }
    try { return (Get-ItemProperty -Path $RunKey -Name $RunValue -ErrorAction Stop).$RunValue } catch { return $null }
}

# ------------------------------------------------------------------ uninstall
if ($Uninstall) {
    Stop-InstalledCompanion | Out-Null
    if (Test-Path -LiteralPath $InstallDir) {
        Say "Removing $InstallDir"
        if (-not $DryRun) { Remove-Item -LiteralPath $InstallDir -Recurse -Force }
    } else {
        Say "No companion found in $InstallDir"
    }
    if ($ShortcutPath -and (Test-Path -LiteralPath $ShortcutPath)) {
        Say "Removing $ShortcutPath"
        if (-not $DryRun) { Remove-Item -LiteralPath $ShortcutPath -Force }
    }
    $run = Get-RunCommand
    if ($run -and $run.IndexOf($InstallDir, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
        Say 'Removing the launch-at-login entry'
        if (-not $DryRun) { Remove-ItemProperty -Path $RunKey -Name $RunValue -ErrorAction SilentlyContinue }
    }
    if ($PurgeSettings) {
        Say "Removing settings in $SettingsDir"
        if (-not $DryRun -and (Test-Path -LiteralPath $SettingsDir)) { Remove-Item -LiteralPath $SettingsDir -Recurse -Force }
    } else {
        Say "Settings kept in $SettingsDir (add -PurgeSettings to remove them)"
    }
    $store = Get-StorePackage
    if ($store) { Say "The Microsoft Store copy ($store) is untouched; remove it from Settings > Apps." }
    Say 'The Tokdash server, if installed, is untouched; remove it with: tokdash uninstall'
    return
}

# ------------------------------------------------------------------ preflight
$store = Get-StorePackage
if ($store) {
    Fail ("Tokdash Companion from the Microsoft Store is installed ($store). It updates through the Store, " +
          'and this installer will not add a second copy beside it. Keep using the Store app, or uninstall it ' +
          'from Settings > Apps first if you want the GitHub build instead.')
}
if ($TouchSystem -and [System.Environment]::OSVersion.Version.Major -lt 10) { Fail 'Tokdash Companion needs Windows 10 or 11.' }
if ($TouchSystem -and -not [System.Environment]::Is64BitOperatingSystem) { Fail 'Tokdash Companion is built for 64-bit Windows (x64).' }

if ($PSVersionTable.PSEdition -eq 'Desktop') {
    # .NET Framework may still default to TLS 1.0/1.1, which GitHub refuses.
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
}
# -UserAgent, not -Headers: Windows PowerShell 5.1 rejects User-Agent in a header table.
$UserAgent = 'TokdashCompanionInstaller'

function Invoke-Download([string]$Url, [string]$OutFile) {
    if (-not $Testing -and -not $Url.StartsWith('https://')) { Fail "refusing a non-HTTPS download: $Url" }
    Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing -UserAgent $UserAgent
}

Say 'Looking up Tokdash Companion releases...'
try {
    $releases = @(Invoke-RestMethod -Uri $ApiUrl -UserAgent $UserAgent -UseBasicParsing)
} catch {
    Fail "could not reach the GitHub releases API ($ApiUrl): $($_.Exception.Message)"
}
# Windows PowerShell 5.1 hands back a JSON array as one object holding the array.
if ($releases.Count -eq 1 -and $releases[0] -is [System.Array]) { $releases = @($releases[0]) }

function Get-VersionKey([string]$Tag) {
    if ($Tag -match '^companion-v(\d+)\.(\d+)\.(\d+)$') {
        return [version]::new([int]$Matches[1], [int]$Matches[2], [int]$Matches[3])
    }
    return $null
}

$companion = @($releases | Where-Object { -not $_.draft -and (Get-VersionKey $_.tag_name) })
if (-not $Version) {
    $newest = $companion | Sort-Object { Get-VersionKey $_.tag_name } -Descending | Select-Object -First 1
    if (-not $newest) { Fail 'no companion release found.' }
    $Version = ($newest.tag_name -replace '^companion-v', '')
}
$release = $companion | Where-Object { $_.tag_name -eq "companion-v$Version" } | Select-Object -First 1
if (-not $release) { Fail "companion release $Version was not found." }

$assetPattern = '^Tokdash-Companion-' + [regex]::Escape($Version) + '-windows-x64(-[a-z]+)*\.zip$'
$assetNames = @($release.assets | ForEach-Object { $_.name })
$asset = $assetNames | Where-Object { $_ -cmatch $assetPattern } | Sort-Object | Select-Object -First 1
if (-not $asset) { Fail "release $Version has no Windows x64 ZIP." }
$hasSignature = $assetNames -contains "$asset.sig"
$keys = @($TrustedPublicKeys | Where-Object { $_ })

$verifyMode = 'signature'
if (-not $hasSignature -or $keys.Count -eq 0) {
    if (-not $AllowUnverified) {
        if ($keys.Count -eq 0) {
            Fail ("this installer carries no update-signing key yet, so it cannot verify a download. Use the ZIP from " +
                  "https://github.com/$Repo/releases, or re-run with -AllowUnverified to rely on SHA256SUMS alone.")
        }
        Fail "release $Version has no update signature ($asset.sig). Install a newer release, or re-run with -AllowUnverified to rely on SHA256SUMS alone."
    }
    $verifyMode = 'sha256sums'
}

Say "Tokdash Companion $Version"
Say "  asset:        $asset"
if ($verifyMode -eq 'signature') { Say "  verify with:  ECDSA P-256 signature ($asset.sig)" } else { Say '  verify with:  SHA256SUMS only (-AllowUnverified)' }
if (Test-Path -LiteralPath $ExePath) { Say "  install to:   $InstallDir (upgrade in place)" } else { Say "  install to:   $InstallDir" }
if (Test-Path -LiteralPath $SettingsFile) { Say "  settings:     kept ($SettingsFile)" }
elseif ($Server) { Say "  settings:     new, server $Server" }
else { Say "  settings:     new, default server $DefaultServer" }

# ------------------------------------------------------------------ signature check
function ConvertFrom-DerSignature([byte[]]$Der) {
    # DER SEQUENCE { INTEGER r, INTEGER s } -> r || s, 32 bytes each (IEEE P1363), which is
    # what Windows CNG verifies.
    if ($Der.Length -lt 8 -or $Der.Length -gt 80 -or $Der[0] -ne 0x30) { return $null }
    $pos = 2
    if ($Der[1] -band 0x80) { $pos = 2 + ($Der[1] -band 0x7f) }
    $out = New-Object byte[] 64
    for ($part = 0; $part -lt 2; $part++) {
        if ($pos + 2 -gt $Der.Length -or $Der[$pos] -ne 0x02) { return $null }
        $len = [int]$Der[$pos + 1]
        $start = $pos + 2
        if ($start + $len -gt $Der.Length) { return $null }
        while ($len -gt 32 -and $Der[$start] -eq 0) { $start++; $len-- }
        if ($len -gt 32) { return $null }
        [Array]::Copy($Der, $start, $out, ($part * 32) + (32 - $len), $len)
        $pos = $start + $len
    }
    return ,$out
}

function Test-UpdateSignature([string]$File, [string]$SignatureFile, [string[]]$Keys) {
    $prefix = [byte[]](0x30,0x59,0x30,0x13,0x06,0x07,0x2a,0x86,0x48,0xce,0x3d,0x02,0x01,0x06,0x08,0x2a,0x86,0x48,0xce,0x3d,0x03,0x01,0x07,0x03,0x42,0x00,0x04)
    $signature = [System.IO.File]::ReadAllBytes($SignatureFile)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($File)
    try { $digest = $sha.ComputeHash($stream) } finally { $stream.Dispose(); $sha.Dispose() }
    $modern = $null -ne [System.Security.Cryptography.ECDsa].GetMethod('ImportSubjectPublicKeyInfo')
    foreach ($key in $Keys) {
        try { $spki = [Convert]::FromBase64String($key.Trim()) } catch { continue }
        if ($spki.Length -ne 91) { continue }
        $match = $true
        for ($i = 0; $i -lt $prefix.Length; $i++) { if ($spki[$i] -ne $prefix[$i]) { $match = $false; break } }
        if (-not $match) { continue }
        try {
            if ($modern) {
                # PowerShell 7 (.NET 5+): DER signatures verify directly.
                $ecdsa = [System.Security.Cryptography.ECDsa]::Create()
                try {
                    $read = 0
                    $ecdsa.ImportSubjectPublicKeyInfo($spki, [ref]$read)
                    $format = [System.Security.Cryptography.DSASignatureFormat]::Rfc3279DerSequence
                    if ($ecdsa.VerifyHash($digest, $signature, $format)) { return $true }
                } finally { $ecdsa.Dispose() }
            } else {
                # Windows PowerShell 5.1 (.NET Framework): import X||Y as a CNG ECS1 blob
                # and verify the P1363 form of the signature.
                $p1363 = ConvertFrom-DerSignature $signature
                if (-not $p1363) { continue }
                $blob = New-Object byte[] 72
                [Array]::Copy([BitConverter]::GetBytes([int]0x31534345), 0, $blob, 0, 4)  # BCRYPT_ECDSA_PUBLIC_P256_MAGIC
                [Array]::Copy([BitConverter]::GetBytes([int]32), 0, $blob, 4, 4)
                [Array]::Copy($spki, 27, $blob, 8, 64)
                $cng = [System.Security.Cryptography.CngKey]::Import($blob, [System.Security.Cryptography.CngKeyBlobFormat]::EccPublicBlob)
                $ecdsa = New-Object System.Security.Cryptography.ECDsaCng($cng)
                try { if ($ecdsa.VerifyHash($digest, $p1363)) { return $true } } finally { $ecdsa.Dispose(); $cng.Dispose() }
            }
        } catch { continue }
    }
    return $false
}

if ($DryRun) {
    Say 'Dry run: nothing downloaded or changed.'
} else {
    $work = Join-Path ([System.IO.Path]::GetTempPath()) ('tokdash-companion-install-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $work | Out-Null
    $parent = Split-Path -Parent $InstallDir
    $staged = $InstallDir + '.installing'
    $previous = $InstallDir + '.previous'
    try {
        $zip = Join-Path $work $asset
        Say "Downloading $asset..."
        Invoke-Download "$DownloadBase/companion-v$Version/$asset" $zip
        if ($verifyMode -eq 'signature') {
            $sig = "$zip.sig"
            Invoke-Download "$DownloadBase/companion-v$Version/$asset.sig" $sig
            if (-not (Test-UpdateSignature $zip $sig $keys)) { Fail "the signature on $asset did not verify; nothing was installed." }
            Say 'Signature verified.'
        } else {
            $sums = Join-Path $work 'SHA256SUMS'
            Invoke-Download "$DownloadBase/companion-v$Version/SHA256SUMS" $sums
            $expected = $null
            foreach ($line in Get-Content -LiteralPath $sums) {
                $parts = $line -split '\s+', 2
                if ($parts.Count -eq 2 -and $parts[1].TrimStart('*') -eq $asset) { $expected = $parts[0].ToLowerInvariant() }
            }
            $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash.ToLowerInvariant()
            if (-not $expected -or $expected -ne $actual) { Fail "$asset does not match SHA256SUMS; nothing was installed." }
            Write-Warning 'Installed without a signature check; SHA256SUMS matched.'
        }

        # ---------------------------------------------------------- stage
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
        if (Test-Path -LiteralPath $staged) { Remove-Item -LiteralPath $staged -Recurse -Force }
        if (Test-Path -LiteralPath $previous) { Remove-Item -LiteralPath $previous -Recurse -Force }
        Expand-Archive -LiteralPath $zip -DestinationPath $staged
        $stagedExe = Join-Path $staged $ExeName
        if (-not (Test-Path -LiteralPath $stagedExe)) { Fail "the ZIP does not contain $ExeName." }
        if (-not $SkipExeVersion) {
            # "1.2.0+<commit>" as the SDK stamps it, or "1.2.0" / "1.2.0.<build>"; never a prefix match.
            $productVersion = (Get-Item -LiteralPath $stagedExe).VersionInfo.ProductVersion
            $coreVersion = if ($productVersion) { ($productVersion -split '\+')[0] } else { '' }
            if ($coreVersion -notmatch ('^' + [regex]::Escape($Version) + '(\.\d+)?$')) {
                Fail "the ZIP holds version '$productVersion', expected $Version."
            }
        }

        # ---------------------------------------------------------- swap
        $wasRunning = Stop-InstalledCompanion
        $movedAside = $false
        if (Test-Path -LiteralPath $InstallDir) {
            try { Rename-Item -LiteralPath $InstallDir -NewName (Split-Path -Leaf $previous) }
            catch { Fail "could not move the existing install aside (is a file in it open?); nothing changed. $($_.Exception.Message)" }
            $movedAside = $true
        }
        try {
            Rename-Item -LiteralPath $staged -NewName (Split-Path -Leaf $InstallDir)
        } catch {
            if ($movedAside) { Rename-Item -LiteralPath $previous -NewName (Split-Path -Leaf $InstallDir) }
            Fail "could not put the new version in place; the previous install was restored. $($_.Exception.Message)"
        }
        if ($movedAside) { Remove-Item -LiteralPath $previous -Recurse -Force -ErrorAction SilentlyContinue }
        Say "Installed $InstallDir"

        # ---------------------------------------------------------- settings
        if (-not (Test-Path -LiteralPath $SettingsFile) -and $Server) {
            $hostName = ([Uri]$Server).Host
            $label = if ($hostName -in @('localhost', '127.0.0.1', '::1')) { 'Local' }
                     elseif ($hostName -match '^[0-9.]+$') { $hostName }
                     else { ($hostName -split '\.')[0] }
            New-Item -ItemType Directory -Path $SettingsDir -Force | Out-Null
            $json = '{"version":3,"servers":[{"id":"' + [guid]::NewGuid().ToString('N') + '","label":"' + $label +
                    '","baseUrl":"' + $Server + '","enabled":true}]}'
            [System.IO.File]::WriteAllText($SettingsFile, $json, (New-Object System.Text.UTF8Encoding($false)))
            Say "Companion will connect to $Server"
        } elseif ($Server) {
            Say "Existing settings kept; add $Server under Settings > Servers if it is not listed."
        }

        # ---------------------------------------------------------- shortcut
        if (-not $NoShortcut -and $TouchSystem -and $ShortcutPath) {
            New-Item -ItemType Directory -Path $StartMenu -Force | Out-Null
            $shell = New-Object -ComObject WScript.Shell
            $link = $shell.CreateShortcut($ShortcutPath)
            $link.TargetPath = $ExePath
            $link.WorkingDirectory = $InstallDir
            $link.Description = 'Tokdash Companion'
            $link.Save()
        }

        if (-not $NoLaunch -and $TouchSystem) { Start-Process -FilePath $ExePath }
        elseif ($wasRunning) { Say "The companion was running before the upgrade; start it again from $ExePath." }
    } finally {
        if (Test-Path -LiteralPath $work) { Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue }
        if (Test-Path -LiteralPath $staged) { Remove-Item -LiteralPath $staged -Recurse -Force -ErrorAction SilentlyContinue }
    }
}

# ------------------------------------------------------------------ report
$run = Get-RunCommand
$loginNote = 'Settings > Launch at login (kept across reinstalls and updates)'
if ($run -and $run.IndexOf($ExePath, [System.StringComparison]::OrdinalIgnoreCase) -lt 0) {
    $loginNote = "currently starts another copy ($run); the companion removes that entry when it is moved, so re-enable Launch at login in this copy's Settings"
}
$serverNote = if ($Server) { $Server } else { $DefaultServer }
$reportTitle = if ($DryRun) { 'Planned components (dry run)' } else { 'Installed components' }
Write-Host @"

$reportTitle
  Companion:  $ExePath (version $Version)
              updates: Settings > Updates > Install and restart, or re-run this installer
  Server:     not installed by this script (companion-only); the companion connects to $serverNote.
              Run Tokdash where your agents run (for example in WSL: pipx install tokdash; tokdash setup)
              and update it there with: tokdash update
  Settings:   $SettingsFile (kept across reinstalls and updates)

Launch:       Start menu > Tokdash Companion, or $ExePath
Login item:   $loginNote
Uninstall:    & ([scriptblock]::Create((irm $ScriptUrl))) -Uninstall
              (add -PurgeSettings to delete settings)
"@
