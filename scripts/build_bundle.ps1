<#
.SYNOPSIS
Builds the offline package of Buddy: one zip with everything the offline PC needs.

.DESCRIPTION
Run this on a PC with internet access. It downloads pinned versions from python.org, pypi.org and
Playwright's own server, checks them, and writes Buddy-<version>-win64.zip and its SHA-256.
It installs nothing on this PC.

What is checked:
  Python     the hash that python.org publishes, when it can be read, and the digital signature of
             every program file, which must be there
  Wheels     the SHA-256 that pypi.org publishes, and the hashes in requirements.txt, if any
  Chromium   the publisher gives no hash
  Wheels and Chromium: a program file with a signature that is not valid stops the build. Files without
             a signature are reported.
Windows decides which certificates it trusts, also for the encrypted connections. A company network that
opens HTTPS with its own certificate could therefore change a download and its published hash together.
Only a valid signature protects against that.
The file manifest.json in the package says for each part what was checked.

.PARAMETER Source
A folder with files that are already downloaded: python-<version>-embed-amd64.zip, the wheels, and
chrome-win64.zip. Nothing is downloaded then.

.PARAMETER SkipChromium
Leave the browser out. Buddy then needs an installed Edge or Chrome for its browser tools.

.PARAMETER PythonSha256
The hash the Python download must have, for example copied from python.org by you.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File scripts\build_bundle.ps1
#>
[CmdletBinding()]
param(
    [string]$Output,
    [string]$Source,
    [switch]$SkipChromium,
    [ValidatePattern('^3\.13\.\d+$')][string]$PythonVersion = '3.13.12',
    [ValidatePattern('^([0-9a-fA-F]{64})?$')][string]$PythonSha256 = '',
    [string]$Project
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'  # the progress bar makes downloads many times slower
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem

# Buddy's browser tool uses two internal parts of Playwright, so it works with this version only.
# Whoever changes it must run tests\test_browser.py with the new version first.
$PlaywrightVersion = '1.66.1'
# From the release page of python.org. Its list of hashes for machines does not name this file.
$KnownPython = @{ '3.13.12' = '76f238f606250c87c6beac75dccd35ee99070a13490555936abb6cb64ecce3d0' }
$AllowedHosts = 'www.python.org', 'pypi.org', 'files.pythonhosted.org', 'cdn.playwright.dev'
$Components = New-Object Collections.ArrayList
$Files = New-Object Collections.ArrayList

function Get-Sha256([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($sha.ComputeHash($stream)) -replace '-', '').ToLowerInvariant() }
    finally { $sha.Dispose(); $stream.Dispose() }
}

function Save-Url([Uri]$Address, [string]$Path, [string]$ForwardTo) {
    # The only forwarding that is followed is the one to $ForwardTo, letter for letter.
    $request = [Net.HttpWebRequest]::Create($Address)
    $request.AllowAutoRedirect = $false
    $request.Timeout = 60000
    $request.ReadWriteTimeout = 120000
    $answer = $request.GetResponse()
    try {
        $status = [int]$answer.StatusCode
        if ($status -ge 300 -and $status -lt 400) {
            $to = $answer.Headers['Location']
            if (-not $ForwardTo -or $to -cne $ForwardTo) { throw "$Address forwards to an address that is not expected: $to" }
        }
        elseif ($status -ne 200) { throw "$Address answered with status $status." }
        else {
            $length = $answer.ContentLength
            $from = $answer.GetResponseStream()
            $file = [IO.File]::Create($Path)
            try { $from.CopyTo($file, 1MB) } finally { $file.Dispose(); $from.Dispose() }
            $size = (New-Object IO.FileInfo $Path).Length
            if ($size -eq 0 -or ($length -ge 0 -and $size -ne $length)) { throw "The download of $Address is not complete: $size of $length bytes arrived." }
            # Google's storage names the MD5 of a file. It shows a damaged download, not a forged one.
            if ("$($answer.Headers['x-goog-hash'])" -match 'md5=([A-Za-z0-9+/]{22}==)') {
                $named = $Matches[1]
                $md5 = [Security.Cryptography.MD5]::Create()
                $stream = [IO.File]::OpenRead($Path)
                try { $found = [Convert]::ToBase64String($md5.ComputeHash($stream)) } finally { $stream.Dispose(); $md5.Dispose() }
                if ($found -cne $named) { throw "The download of $Address is damaged: its checksum is not the one that the server names." }
            }
            return
        }
    }
    finally { $answer.Close() }
    Save-Url ([Uri]$ForwardTo) $Path ''
}

function Get-Download([string]$Url, [string]$Path, [string]$ForwardTo) {
    $address = [Uri]$Url
    if ($address.Scheme -ne 'https' -or $AllowedHosts -notcontains $address.Host) {
        throw "Refused to download from an address that is not on the list: $Url"
    }
    if ($Path -and [IO.File]::Exists($Path)) { Write-Host "  already here: $(Split-Path -Leaf $Path)"; return }
    if (-not $Path) {
        return (Invoke-WebRequest -Uri $address -UseBasicParsing -MaximumRedirection 0).Content
    }
    Write-Host "  downloading $Url"
    $part = "$Path.part"
    try { Save-Url $address $part $ForwardTo }
    catch { [IO.File]::Delete($part); throw }
    [IO.File]::Move($part, $Path)
}

function Expand-Archive2([string]$Zip, [string]$Target, [scriptblock]$Rename) {
    # Rename gets each entry name and returns the path below Target, or nothing to leave it out.
    $archive = [IO.Compression.ZipFile]::OpenRead($Zip)
    try {
        foreach ($entry in $archive.Entries) {
            $name = $entry.FullName -replace '\\', '/'
            if ($name.EndsWith('/')) { continue }
            if ($name -match '(^|/)\.\.?(/|$)|^/|[:*?"<>|]|[ .](/|$)') { throw "$Zip contains an unsafe name: $name" }
            $relative = & $Rename $name
            if (-not $relative) { continue }
            $path = [IO.Path]::Combine($Target, ($relative -replace '/', '\'))
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path))
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $path, $false)
        }
    }
    finally { $archive.Dispose() }
}

function Read-ZipText([string]$Zip, [string]$Pattern) {
    $archive = [IO.Compression.ZipFile]::OpenRead($Zip)
    try {
        foreach ($entry in $archive.Entries) {
            if ($entry.FullName -notmatch $Pattern) { continue }
            $reader = New-Object IO.StreamReader($entry.Open(), [Text.Encoding]::UTF8)
            try { return $reader.ReadToEnd() } finally { $reader.Dispose() }
        }
    }
    finally { $archive.Dispose() }
    throw "$Zip does not contain $Pattern"
}

function Add-Component([string]$Id, [string]$Version, [string]$Licence, [string]$From, [string]$Hash, [string]$Checked) {
    [void]$Components.Add([ordered]@{
        id = $Id; version = $Version; licence = $Licence; source = $From; sha256 = $Hash; checked = $Checked })
    Write-Host "  $Id $Version ($Checked)"
}

function Add-Tree([string]$Folder, [string]$Component) {
    # Record every file below a folder of the package.
    foreach ($path in [IO.Directory]::GetFiles($Folder, '*', 'AllDirectories')) {
        [void]$Files.Add([ordered]@{
            path = ($path.Substring($Stage.Length + 1) -replace '\\', '/'); size = ([IO.FileInfo]$path).Length
            sha256 = Get-Sha256 $path; component = $Component })
    }
}

function Test-Signatures([string]$Folder, [string]$Publisher) {
    # A wrong signature stops the build. With Publisher, every file must be signed by one that matches.
    $signed = 0; $unsigned = @()
    foreach ($path in [IO.Directory]::GetFiles($Folder, '*', 'AllDirectories') -match '\.(exe|dll|pyd)$') {
        $name = [IO.Path]::GetFileName($path)
        $signature = Get-AuthenticodeSignature -LiteralPath $path
        if ($signature.Status -eq 'NotSigned' -and -not $Publisher) { $unsigned += $name; continue }
        if ($signature.Status -ne 'Valid') { throw "$name does not have a valid signature ($($signature.Status)). It may have been changed. Do not use this download." }
        $subject = $signature.SignerCertificate.Subject
        if ($Publisher -and $subject -notmatch $Publisher) { throw "$name is signed by somebody unexpected: $subject" }
        if ($name -eq 'chrome.exe' -and $subject -notmatch 'O=Google LLC(,|$)') { throw "chrome.exe is not signed by Google but by: $subject" }
        $signed++
    }
    if ($unsigned.Count) { Write-Host "  Without a signature: $($unsigned -join ', ')" }
    if ($signed + $unsigned.Count -eq 0) { return '' }
    return "; signatures: $signed valid, $($unsigned.Count) files without one"
}

function Find-Source([string]$Pattern, [string]$What) {
    $found = @(Get-ChildItem -LiteralPath $Downloads -File | Where-Object { $_.Name -match $Pattern })
    if ($found.Count -ne 1) { throw "$Downloads must contain exactly one file for $What. Found: $($found.Count)." }
    return $found[0].FullName
}

function Read-Requirements([string]$Path) {
    $text = [IO.File]::ReadAllText($Path) -replace '\\\r?\n', ' '
    foreach ($line in $text -split '\r?\n') {
        $line = ($line -replace '(^|\s)#.*$', '').Trim()
        if (-not $line) { continue }
        if ($line -notmatch '^([A-Za-z0-9._-]+)\s*==\s*([A-Za-z0-9.!+]+)((\s+--hash=sha256:[0-9a-fA-F]{64})*)$') {
            throw "requirements.txt may only contain pinned versions (name==1.2.3): $line"
        }
        [pscustomobject]@{
            Name = ($Matches[1] -replace '[-_.]+', '-').ToLowerInvariant(); Version = $Matches[2]
            Hashes = @([regex]::Matches($Matches[3], '[0-9a-fA-F]{64}') | ForEach-Object { $_.Value.ToLowerInvariant() })
        }
    }
}

function Add-Python {
    $name = "python-$PythonVersion-embed-amd64.zip"
    $url = "https://www.python.org/ftp/python/$PythonVersion/$name"
    $checked = 'file signatures'
    if ($Source) { $zip = Find-Source '^python-3\.13\.\d+-embed-amd64\.zip$' 'embeddable Python 3.13' }
    else {
        $zip = [IO.Path]::Combine($Downloads, $name)
        Get-Download $url $zip
    }
    $hash = Get-Sha256 $zip
    $expected = $PythonSha256.ToLowerInvariant()
    if (-not $expected -and [IO.Path]::GetFileName($zip) -eq $name) { $expected = "$($KnownPython[$PythonVersion])" }
    if (-not $expected -and -not $Source) {
        try {
            $index = Get-Download "https://www.python.org/ftp/python/$PythonVersion/windows-$PythonVersion.json" ''
            if ($index -is [byte[]]) { $index = [Text.Encoding]::UTF8.GetString($index) }
            $entry = @((ConvertFrom-Json $index).versions | Where-Object { $_.url -eq $url })
            if ($entry.Count) { $expected = $entry[0].hash.sha256.ToLowerInvariant() }
        }
        catch { Write-Warning "python.org gave no list of hashes: $($_.Exception.Message)" }
        if (-not $expected) { Write-Warning 'The hash of Python could not be compared with python.org. Its signatures are still checked.' }
    }
    if ($expected) {
        if ($hash -ne $expected) { throw "$zip has the wrong hash. Expected $expected, found $hash. Delete the file and try again." }
        $checked = 'hash and file signatures'
    }
    $target = [IO.Path]::Combine($Stage, 'files', 'python')
    Expand-Archive2 $zip $target { param($entry) $entry }
    foreach ($needed in 'python.exe', 'pythonw.exe', 'python313.dll', 'python313.zip', 'python313._pth') {
        if (-not [IO.File]::Exists([IO.Path]::Combine($target, $needed))) { throw "$zip is not the embeddable Python 3.13: $needed is missing." }
    }
    [void](Test-Signatures $target 'O=(Python Software Foundation|Microsoft Corporation)(,|$)')
    $version = if ([IO.Path]::GetFileName($zip) -match '^python-([\d.]+)-') { $Matches[1] }
    Add-Component 'python' $version 'PSF-2.0' $url.Replace($PythonVersion, $version) $hash $checked
    Add-Tree $target 'python'
}

function Test-WheelName([string]$File, [string]$Name, [string]$Version) {
    if ($File -notmatch '^([^-]+)-([^-]+)(-\d[^-]*)?-([^-]+)-([^-]+)-([^-]+)\.whl$') { return $false }
    $tag = $Matches[4], $Matches[5], $Matches[6]
    return (($Matches[1] -replace '[-_.]+', '-') -eq $Name) -and ($Matches[2] -eq $Version) -and
        (($tag[0] -split '\.') -match '^(cp313|py3)$') -and (($tag[1] -split '\.') -match '^(cp313|abi3|none)$') -and
        (($tag[2] -split '\.') -match '^(win_amd64|any)$')
}

function Add-Wheels {
    $path = [IO.Path]::Combine($Project, 'requirements.txt')
    if (-not [IO.File]::Exists($path)) { throw "$path is missing. It lists the pinned Python packages." }
    $wanted = @(Read-Requirements $path)
    foreach ($package in $wanted | Where-Object { $_.Name -eq 'playwright' -and $_.Version -ne $PlaywrightVersion }) {
        throw "requirements.txt asks for Playwright $($package.Version), but Buddy was made for $PlaywrightVersion."
    }
    $target = [IO.Path]::Combine($Stage, 'files', 'python', 'lib')
    [void][IO.Directory]::CreateDirectory($target)
    foreach ($package in $wanted) {
        $url = ''; $published = ''
        if (-not $Source) {
            $data = Get-Download "https://pypi.org/pypi/$($package.Name)/$($package.Version)/json" ''
            $choices = @((ConvertFrom-Json $data).urls | Where-Object { Test-WheelName $_.filename $package.Name $package.Version } |
                Sort-Object { $_.filename -notmatch 'win_amd64' })
            if (-not $choices.Count) { throw "pypi.org has no wheel of $($package.Name) $($package.Version) for Python 3.13 on 64-bit Windows." }
            $url = $choices[0].url
            $published = $choices[0].digests.sha256.ToLowerInvariant()
            Get-Download $url ([IO.Path]::Combine($Downloads, $choices[0].filename))
            $wheel = [IO.Path]::Combine($Downloads, $choices[0].filename)
        }
        else {
            $found = @(Get-ChildItem -LiteralPath $Downloads -File | Where-Object { Test-WheelName $_.Name $package.Name $package.Version })
            if ($found.Count -ne 1) { throw "$Downloads must contain exactly one wheel of $($package.Name) $($package.Version). Found: $($found.Count)." }
            $wheel = $found[0].FullName
        }
        $hash = Get-Sha256 $wheel
        if ($published -and $hash -ne $published) { throw "$wheel has the wrong hash. pypi.org says $published. Delete the file and try again." }
        if ($package.Hashes.Count -and $package.Hashes -notcontains $hash) { throw "$wheel does not have a hash that requirements.txt allows." }
        $checked = if ($published) { 'hash from pypi.org' } elseif ($package.Hashes.Count) { 'hash from requirements.txt' } else { 'not checked: supplied file' }

        $info = Read-ZipText $wheel '^[^/]+\.dist-info/METADATA$'
        $head = ($info -split '\r?\n\r?\n', 2)[0]
        $licence = if ($head -match '(?m)^License-Expression:\s*(.+?)\s*$') { $Matches[1] }
            elseif ($head -match '(?m)^Classifier: License ::.*:: (.+?)\s*$') { $Matches[1] }
            elseif ($head -match '(?m)^License:\s*(\S.{0,80}?)\s*$') { $Matches[1] } else { 'see the files of the package' }
        foreach ($need in [regex]::Matches($head, '(?m)^Requires-Dist:\s*([A-Za-z0-9._-]+)([^\r\n]*)')) {
            $other = ($need.Groups[1].Value -replace '[-_.]+', '-').ToLowerInvariant()
            $rest = $need.Groups[2].Value
            # "; python_version < '3.11'" and the like: needed by older versions of Python only.
            if ($rest -match ';\s*\(?\s*python_(full_)?version\s*<\s*["'']3\.(\d+)["'']\s*\)?\s*$' -and [int]$Matches[2] -le 13) { continue }
            if ($rest -notmatch 'extra\s*==' -and @($wanted | Where-Object { $_.Name -eq $other }).Count -eq 0) {
                throw "$($package.Name) needs $other, which is not in requirements.txt."
            }
        }
        $own = [IO.Path]::Combine($Work, 'wheel')
        if ([IO.Directory]::Exists($own)) { [IO.Directory]::Delete($own, $true) }
        Expand-Archive2 $wheel $own {
            param($entry)
            if ($entry -match '^[^/]+\.data/(purelib|platlib)/(.+)$') { return $Matches[2] }
            if ($entry -notmatch '^[^/]+\.data/') { return $entry }
        }
        $checked += Test-Signatures $own ''
        foreach ($file in [IO.Directory]::GetFiles($own, '*', 'AllDirectories')) {
            $to = [IO.Path]::Combine($target, $file.Substring($own.Length + 1))
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($to))
            [IO.File]::Move($file, $to)
            [void]$Files.Add([ordered]@{
                path = ($to.Substring($Stage.Length + 1) -replace '\\', '/'); size = ([IO.FileInfo]$to).Length
                sha256 = Get-Sha256 $to; component = $package.Name })
        }
        Add-Component $package.Name $package.Version $licence $url $hash $checked
    }
}

function Add-Chromium {
    $list = [IO.Path]::Combine($Stage, 'files', 'python', 'lib', 'playwright', 'driver', 'package', 'browsers.json')
    if (-not [IO.File]::Exists($list)) { throw 'Playwright is not in requirements.txt, so the matching Chromium is unknown. Use -SkipChromium.' }
    $entry = @((ConvertFrom-Json ([IO.File]::ReadAllText($list))).browsers | Where-Object { $_.name -eq 'chromium' })[0]
    $version = $entry.browserVersion
    if ($version -notmatch '^\d+(\.\d+){3}$') { throw "Playwright names an unexpected Chromium version: $version" }
    $url = "https://cdn.playwright.dev/builds/cft/$version/win64/chrome-win64.zip"
    if ($Source) { $zip = Find-Source '^chrome-win64\.zip$' 'Chromium'; $checked = 'not checked: supplied file' }
    else {
        $zip = [IO.Path]::Combine($Downloads, "chrome-win64-$version.zip")
        # Playwright's server forwards to the public storage of Chrome for Testing.
        Get-Download $url $zip "https://storage.googleapis.com/chrome-for-testing-public/$version/win64/chrome-win64.zip"
        $checked = 'encrypted connection only: the publisher gives no hash'
    }
    $target = [IO.Path]::Combine($Stage, 'files', 'chromium')
    Expand-Archive2 $zip $target { param($name) if ($name -like 'chrome-win64/*') { $name } }
    if (-not [IO.File]::Exists([IO.Path]::Combine($target, 'chrome-win64', 'chrome.exe'))) { throw "$zip does not contain chrome-win64/chrome.exe." }
    $about = [Diagnostics.FileVersionInfo]::GetVersionInfo([IO.Path]::Combine($target, 'chrome-win64', 'chrome.exe'))
    $found = $about.FileMajorPart, $about.FileMinorPart, $about.FileBuildPart, $about.FilePrivatePart -join '.'
    if ($found -ne $version) { throw "$zip holds Chromium $found, but this Playwright needs $version." }
    $checked += Test-Signatures $target ''
    Add-Component 'chromium' $version 'BSD-3-Clause and others: open chrome://credits in it' $url (Get-Sha256 $zip) $checked
    Add-Tree $target 'chromium'
}

function Copy-Source([string]$Name, [string]$Target) {
    # Only kinds of files that a source folder of Buddy has. Anything else is something private in the wrong place.
    $from = [IO.Path]::Combine($Project, $Name)
    if (-not [IO.Directory]::Exists($from)) { throw "$from is missing. This is not a complete copy of Buddy." }
    foreach ($path in [IO.Directory]::GetFiles($from, '*', 'AllDirectories')) {
        $relative = $path.Substring($from.Length + 1)
        if ($relative -match '(^|\\)(__pycache__|buddy-workshop|\.[^\\]*)(\\|$)|\.pyc$') { continue }
        if ($relative -notmatch '\.(py|html|css|js|json|svg|png|ico|webmanifest|md|txt|woff2)$') {
            throw "$Name\$relative is not a kind of file that belongs in the package. Move it away."
        }
        $to = [IO.Path]::Combine($Target, $relative)
        [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($to))
        [IO.File]::Copy($path, $to)
    }
}

function Add-Buddy {
    $all = [IO.Path]::Combine($Stage, 'files')
    $launcher = [IO.Path]::Combine($all, 'launcher')
    foreach ($name in 'buddy', 'tests', 'docs') { Copy-Source $name ([IO.Path]::Combine($all, 'version', $name)) }
    Copy-Source 'launcher' $launcher
    foreach ($needed in 'version\buddy\__main__.py', 'launcher\launcher.py') {
        if (-not [IO.File]::Exists([IO.Path]::Combine($all, $needed))) { throw "$Project is not a complete copy of Buddy: $needed is missing." }
    }
    foreach ($name in 'scripts\uninstall.ps1', 'scripts\setup_account.ps1', 'README.md', 'docs\NEWS.md') {
        [IO.File]::Copy([IO.Path]::Combine($Project, $name), [IO.Path]::Combine($launcher, [IO.Path]::GetFileName($name)))
    }
    foreach ($name in 'scripts\install.ps1', 'README.md', 'docs\NEWS.md') {
        [IO.File]::Copy([IO.Path]::Combine($Project, $name), [IO.Path]::Combine($Stage, [IO.Path]::GetFileName($name)))
    }
    # A double click on a .ps1 file opens an editor, so these start the scripts.
    $run = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File'
    $commands = @{
        "$Stage\Install Buddy.cmd" = "@echo off`r`n$run `"%~dp0install.ps1`" %*`r`npause`r`n"
        # One line, because this file deletes itself and its folder while it runs.
        "$launcher\Uninstall Buddy.cmd" = "@cd /d `"%TEMP%`" & $run `"%~dp0uninstall.ps1`" %* & pause & exit /b`r`n"
        "$launcher\buddy.cmd" = "@`"%~dp0..\python\python.exe`" `"%~dp0launcher.py`" %*`r`n"
    }
    foreach ($path in $commands.Keys) { [IO.File]::WriteAllText($path, $commands[$path], [Text.Encoding]::ASCII) }
    Add-Tree $Stage 'buddy'
    Add-Component 'buddy' $Version 'not stated' '' '' 'local copy'
}

function Write-Zip([string]$Folder, [string]$Zip, [string]$Root) {
    $stream = [IO.File]::Open($Zip, 'CreateNew')
    $archive = New-Object IO.Compression.ZipArchive($stream, [IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($path in [IO.Directory]::GetFiles($Folder, '*', 'AllDirectories')) {
            $name = "$Root/" + ($path.Substring($Folder.Length + 1) -replace '\\', '/')
            [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $path, $name)
        }
    }
    finally { $archive.Dispose(); $stream.Dispose() }
}

$Work = $null
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    if (-not $Project) { $Project = Split-Path -Parent $PSScriptRoot }
    if (-not $Output) { $Output = [IO.Path]::Combine($Project, 'dist') }
    $shell = $ExecutionContext.SessionState.Path
    $Project = $shell.GetUnresolvedProviderPathFromPSPath($Project).TrimEnd('\')
    $Output = $shell.GetUnresolvedProviderPathFromPSPath($Output).TrimEnd('\')
    $about = [IO.File]::ReadAllText([IO.Path]::Combine($Project, 'buddy', '__init__.py'))
    if ($about -notmatch '__version__\s*=\s*"([0-9][0-9A-Za-z.]*)"') { throw 'buddy\__init__.py does not name a version.' }
    $Version = $Matches[1]
    $name = "Buddy-$Version-win64"
    $zip = [IO.Path]::Combine($Output, "$name.zip")
    if ([IO.File]::Exists($zip)) { throw "$zip already exists. Move it away first." }

    [void][IO.Directory]::CreateDirectory($Output)
    if ($Source) { $Downloads = $shell.GetUnresolvedProviderPathFromPSPath($Source).TrimEnd('\') }
    else { $Downloads = [IO.Path]::Combine($Output, 'downloads'); [void][IO.Directory]::CreateDirectory($Downloads) }
    if (-not [IO.Directory]::Exists($Downloads)) { throw "The folder $Downloads does not exist." }
    $Work = [IO.Path]::Combine($Output, 'work-' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
    $Stage = [IO.Path]::Combine($Work, 'p')
    [void][IO.Directory]::CreateDirectory($Stage)

    Write-Host "Building $name"
    Add-Buddy
    Add-Python
    Add-Wheels
    if (-not $SkipChromium) { Add-Chromium }

    $manifest = [ordered]@{
        product = 'Buddy'; version = $Version; platform = 'win64'; built = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
        browser = -not $SkipChromium; components = $Components; files = @($Files | Sort-Object { $_.path }) }
    [IO.File]::WriteAllText([IO.Path]::Combine($Stage, 'manifest.json'), (ConvertTo-Json $manifest -Depth 5),
        (New-Object Text.UTF8Encoding($false)))

    Write-Host "Packing $($Files.Count) files"
    $unfinished = [IO.Path]::Combine($Work, 'package.zip')
    Write-Zip $Stage $unfinished $name
    [IO.File]::Move($unfinished, $zip)
    $hash = Get-Sha256 $zip
    [IO.File]::WriteAllText("$zip.sha256", "$hash  $name.zip`r`n", [Text.Encoding]::ASCII)
    Write-Host ''
    Write-Host "Done: $zip ($([Math]::Round(([IO.FileInfo]$zip).Length / 1MB)) MB)"
    Write-Host "SHA-256: $hash"
    Write-Host 'Write this hash down on another way than the zip, and compare it on the offline PC.'
    foreach ($part in $Components) { if ($part.checked -like 'not checked*' -or $part.checked -like 'encrypted*') {
        Write-Host "Note: $($part.id): $($part.checked)." } }
    $code = 0
}
catch {
    Write-Host "The package was not built. $($_.Exception.Message)" -ForegroundColor Red
    $code = 1
}
finally {
    if ($Work -and [IO.Directory]::Exists($Work)) {
        # A virus scanner may hold a new file for a moment.
        for ($try = 1; [IO.Directory]::Exists($Work); $try++) {
            try { [IO.Directory]::Delete($Work, $true) }
            catch { if ($try -ge 12) { Write-Host "This temporary folder can be deleted: $Work"; break }; Start-Sleep -Milliseconds 400 }
        }
    }
}
exit $code
