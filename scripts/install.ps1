<#
.SYNOPSIS
Installs or upgrades Buddy from this package. Uses no network and needs no administrator rights.

.DESCRIPTION
Every file of the package is checked against manifest.json before anything is copied. The new parts
are then built up beside the old ones, tried out, and put in place by renaming folders. If anything
fails, the old parts are put back. At every moment there is a launcher and a valid current.json. Settings, tasks and logs are in another folder
(%LOCALAPPDATA%\Buddy) and are never touched.

The folder then holds launcher, python and chromium, which only this installer replaces, and versions,
with every version of Buddy's own code: packaged ones and those that Buddy made itself. An upgrade
adds a version, selects it, and deletes none.

.PARAMETER InstallDir
Where the program goes. Default: %LOCALAPPDATA%\Programs\Buddy

.PARAMETER ShortcutFolder
Where the shortcuts go. Default: the Start Menu and the desktop. "Go back to the
previous Buddy" goes only into the first one.

.PARAMETER NoShortcut
Make no shortcut.

.PARAMETER StopBuddy
Close a running Buddy of this folder without asking.

.PARAMETER UseChrome
Let Buddy use the Chrome that is installed on this PC instead of the browser in the package. This works
only while Buddy has no settings yet. Later, change it on the Settings page. A package without a browser
does this by itself when it finds Chrome.

.PARAMETER AllowNoBrowser
Go on when this package has no browser although the installed version has one.
#>
[CmdletBinding()]
param(
    [string]$InstallDir,
    [string[]]$ShortcutFolder,
    [switch]$NoShortcut,
    [switch]$StopBuddy,
    [switch]$AllowNoBrowser,
    [switch]$UseChrome
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$Utf8 = New-Object Text.UTF8Encoding($false)

function Join-Parts([string]$Folder, [string]$Relative) { return [IO.Path]::Combine($Folder, ($Relative -replace '/', '\')) }

# Every file and folder is read, written, renamed and deleted through Use-File. It waits for one that another program holds,
# such as a virus scanner that reads new files. Only [IO.File]::Exists and [IO.Directory]::Exists stand alone: they open nothing.

function Test-Held([Exception]$Problem) {
    # Access denied, in use, locked, or a folder whose deleted files are not quite gone. Anything else counts at once.
    $base = $Problem.GetBaseException()
    $code = if ($base -is [ComponentModel.Win32Exception]) { $base.NativeErrorCode } else { $base.HResult -band 0xFFFF }
    return $code -in 5, 32, 33, 145
}

function Use-File([string]$UseName, [scriptblock]$UseWork, [int]$UseLimit = 60) {
    # These names are unusual on purpose: $UseWork sees them instead of the same names of the function that made it.
    # $UseWork must be able to begin again after it was interrupted.
    $useBegin = [DateTime]::UtcNow
    for ($useTold = $false; ; ) {
        try { return (& $UseWork) }
        catch {
            $useWaited = ([DateTime]::UtcNow - $useBegin).TotalSeconds
            if ($useWaited -ge $UseLimit -or -not (Test-Held $_.Exception)) { throw }
            if (-not $useTold -and $useWaited -ge 5) { $useTold = $true; Write-Host "Waiting for another program, perhaps the virus scanner, to let go of $UseName" }
            Start-Sleep -Milliseconds 250
        }
    }
}

function Copy-Hashed([string]$From, [string]$To) {
    # Returns the hash of what was read. With To, writes the same bytes there.
    return (Use-File $From {
        $sha = [Security.Cryptography.SHA256]::Create()
        $in = $null; $out = $null
        try {
            $in = [IO.File]::Open($From, 'Open', 'Read', 'ReadWrite, Delete')
            if (-not $To) { $hash = $sha.ComputeHash($in) }
            else {
                $out = [IO.File]::Open($To, 'Create')
                $through = New-Object Security.Cryptography.CryptoStream($out, $sha, 'Write')
                $in.CopyTo($through)
                $through.FlushFinalBlock()
                $out.Flush($true)
                $hash = $sha.Hash
            }
            ([BitConverter]::ToString($hash) -replace '-', '').ToLowerInvariant()
        }
        finally { if ($out) { $out.Dispose() }; if ($in) { $in.Dispose() }; $sha.Dispose() }
    })
}

function Read-Text([string]$Path) { return (Use-File $Path { [IO.File]::ReadAllText($Path) }) }

function New-Folder([string]$Path) { Use-File $Path { [void][IO.Directory]::CreateDirectory($Path) } }

function Set-File([string]$Path, [string]$From) {
    # Put a copy of From in place in one step. Until then the old file stays. After a power cut the next run uses the same name again.
    $new = "$Path.new"
    try {
        New-Folder ([IO.Path]::GetDirectoryName($Path))
        [void](Copy-Hashed $From $new)
        Use-File $Path { if ([IO.File]::Exists($Path)) { [IO.File]::Replace($new, $Path, [NullString]::Value) } else { [IO.File]::Move($new, $Path) } }
    }
    finally { if ([IO.File]::Exists($new)) { try { Use-File $new { [IO.File]::Delete($new) } 2 } catch { } } }
}

function Write-Text([string]$Path, [string]$Text) { Use-File $Path { [IO.File]::WriteAllText($Path, $Text, $Utf8) } }

function Remove-File([string]$Path) { Use-File $Path { [IO.File]::Delete($Path) } }

function Remove-Tree([string]$Path, [int]$Seconds = 30) {
    # Deletes links themselves and never what they point to.
    function Remove-Level([string]$Level) {
        $folder = [IO.DirectoryInfo]$Level
        if (-not $folder.Exists) { return }
        if (-not ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            foreach ($child in $folder.GetFileSystemInfos()) {
                if ($child -is [IO.DirectoryInfo]) { Remove-Level $child.FullName }
                else { $child.Attributes = 'Normal'; $child.Delete() }
            }
        }
        $folder.Delete()
    }
    Use-File $Path { Remove-Level $Path } $Seconds
}

function Move-Folder([string]$From, [string]$To, [int]$Seconds = 60) { Use-File $From { [IO.Directory]::Move($From, $To) } $Seconds }

function Switch-Folder([string]$New, [string]$Place, [string]$Old) {
    # New takes the place, and what was there goes to Old. Between the two steps nothing is waited for: if the second one does not
    # work at once, the first is taken back. So the place is empty for a moment only, and never while a scanner reads.
    Use-File $New {
        $had = [IO.Directory]::Exists($Place)
        if ($had) { [IO.Directory]::Move($Place, $Old) }
        try { [IO.Directory]::Move($New, $Place) }
        catch { if ($had) { Move-Folder $Old $Place }; throw }
    }
}

function Get-RelativeFiles([string]$Folder) {
    return @(Use-File $Folder { [IO.Directory]::GetFiles($Folder, '*', 'AllDirectories') } | ForEach-Object { $_.Substring($Folder.Length + 1) })
}

function Invoke-Python([string]$Python, [string[]]$Arguments, [int]$Pause = 5) {
    # No argument may contain a double quote or end in a backslash. What is run must be able to run twice: when Python fails without
    # an answer, it may have met a file that was held in that moment. A real mistake comes again.
    $start = New-Object Diagnostics.ProcessStartInfo($Python)
    $start.Arguments = (@('-B', '-X', 'utf8') + $Arguments | ForEach-Object { '"' + $_ + '"' }) -join ' '
    $start.UseShellExecute = $false; $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true; $start.RedirectStandardError = $true
    $start.StandardOutputEncoding = $Utf8; $start.StandardErrorEncoding = $Utf8
    $process = Use-File $Python { [Diagnostics.Process]::Start($start) }
    $errors = $process.StandardError.ReadToEndAsync()
    $text = $process.StandardOutput.ReadToEnd()
    if (-not $process.WaitForExit(120000)) { $process.Kill(); throw 'Python did not finish within two minutes.' }
    if ($process.ExitCode -ne 0 -and -not $text.Trim() -and $Pause) {
        Start-Sleep -Seconds $Pause
        return (Invoke-Python $Python $Arguments 0)
    }
    return [pscustomobject]@{ Code = $process.ExitCode; Out = $text.Trim(); Err = $errors.Result.Trim() }
}

function Get-ShortcutTarget([string]$Path) {
    $shell = New-Object -ComObject Shell.Application
    $item = $shell.NameSpace([IO.Path]::GetDirectoryName($Path)).ParseName([IO.Path]::GetFileName($Path))
    if ($item -and $item.IsLink) { return $item.GetLink.Path }
}

function Read-Package {
    $path = Join-Parts $PSScriptRoot 'manifest.json'
    if (-not [IO.File]::Exists($path)) { throw 'manifest.json is missing. Unpack the whole zip first, then start the installer from the unpacked folder.' }
    $manifest = ConvertFrom-Json (Read-Text $path)
    if ($manifest.product -ne 'Buddy' -or $manifest.platform -ne 'win64') { throw 'This is not a Buddy package for 64-bit Windows.' }
    return $manifest
}

function Test-Package($Manifest) {
    Write-Host "Checking $($Manifest.files.Count) files"
    $listed = New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    $problems = New-Object Collections.ArrayList
    foreach ($file in $Manifest.files) {
        if ($file.path -match '(^|/)\.\.?(/|$)|^/|[\\:*?"<>|]|[ .](/|$)' -or -not $listed.Add($file.path)) {
            throw "manifest.json contains an unsafe or repeated name: $($file.path)"
        }
        $path = Join-Parts $PSScriptRoot $file.path
        if (-not [IO.File]::Exists($path)) { [void]$problems.Add("missing: $($file.path)") }
        elseif ((Copy-Hashed $path '') -ne $file.sha256) { [void]$problems.Add("changed: $($file.path)") }
    }
    foreach ($path in Get-RelativeFiles (Join-Parts $PSScriptRoot 'files')) {
        $relative = "files/$path" -replace '\\', '/'
        if (-not $listed.Contains($relative)) { [void]$problems.Add("not part of the package: $relative") }
    }
    if ($problems.Count) {
        $shown = @($problems | Select-Object -First 10) -join "`n  "
        throw "The package is damaged or was changed. Copy it again from the original.`n  $shown`n  ($($problems.Count) in total)"
    }
}

function Get-RunningBuddy {
    Get-Process | Where-Object {
        try { $_.Path -and $_.Path.StartsWith("$InstallDir\", [StringComparison]::OrdinalIgnoreCase) } catch { $false } }
}

function Stop-RunningBuddy {
    $running = @(Get-RunningBuddy)
    if (-not $running.Count) { return }
    if (-not $StopBuddy) {
        Write-Host 'Buddy is running. It must be closed for the upgrade. A task that is working now continues later.'
        $answer = ''
        try { $answer = Read-Host 'Close Buddy now? (y/n)' } catch { }
        if ($answer -notmatch '^\s*y') { throw 'Buddy is still running. Close it and start the installer again.' }
    }
    # The launcher starts a Buddy that ended unexpectedly again, so look until nothing is left.
    for ($try = 1; $running.Count -and $try -le 10; $try++) {
        foreach ($process in $running) { try { $process.Kill(); [void]$process.WaitForExit(10000) } catch { } }
        Start-Sleep -Milliseconds 300
        $running = @(Get-RunningBuddy)
    }
    if ($running.Count) { throw 'Buddy could not be closed.' }
}

function Test-NewVersion {
    $python = Join-Parts $Staging 'python/python.exe'
    $path = 'import sys; sys.path.insert(0, sys.argv[1]); '
    $version = Join-Parts $Staging 'version'
    $result = Invoke-Python $python @('-c', ($path + 'import ssl, sqlite3, ctypes, buddy, buddy.config, buddy.web.launch, buddy.__main__; ' +
        'print(buddy.__version__)'), $version)
    if ($result.Code -ne 0 -or $result.Out -ne $Manifest.version) {
        throw "The new version does not start on this PC (exit code $($result.Code)).$(Get-MissingPieces)`n$($result.Err)"
    }
    if ([IO.Directory]::Exists((Join-Parts $Staging 'python/lib/playwright'))) {
        $result = Invoke-Python $python @('-c', 'import playwright.sync_api')
        if ($result.Code -ne 0) {
            [void]$Notes.Add("The browser tools do not work on this PC. Everything else does.$(Get-MissingPieces)`n$($result.Err)")
        }
    }
}

function Get-MissingPieces {
    # Only asked after something failed to load. Buddy brings its own copy of vcruntime140.dll.
    $system = [Environment]::SystemDirectory
    $text = ''
    $missing = @('msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll' | Where-Object { -not [IO.File]::Exists("$system\$_") })
    if ($missing.Count) { $text += " Missing: Microsoft Visual C++ 2015-2022 Redistributable (x64), version 14 ($($missing -join ', '))." }
    if (-not [IO.File]::Exists("$system\ucrtbase.dll")) { $text += ' Missing: Universal C Runtime (part of Windows 10, version 10.0).' }
    return $text
}

# While the folder "previous" exists, a change is not finished. The file "previous\change" says that something may have been changed,
# and names what was not there before. Only that is ever deleted. Installers before 0.4.0 wrote an empty file "previous\moved".
# The launcher is never moved away: its files are replaced one by one, and "previous" holds copies of the old ones. Python and the
# browser change places as whole folders, and only when they are different.
$WholeParts = 'python', 'chromium'

function Copy-Launcher([string]$From) {
    # Makes the launcher folder the same as From. launcher.py comes last, when all that it needs is there.
    $target = Join-Parts $InstallDir 'launcher'
    $wanted = @(Get-RelativeFiles $From | Sort-Object { $_ -eq 'launcher.py' })
    foreach ($name in $wanted) { Set-File "$target\$name" "$From\$name" }
    foreach ($name in Get-RelativeFiles $target) { if ($wanted -notcontains $name) { Remove-File "$target\$name" } }
}

function Write-Change([string]$Folder) {
    # Names every part that this folder does not have. The file is complete on the disk before it gets its name.
    $missing = @(@('current.json', 'launcher') + $WholeParts | Where-Object {
        $part = Join-Parts $Folder $_; -not [IO.File]::Exists($part) -and -not [IO.Directory]::Exists($part) })
    # An older installer made no list. If there was a Buddy before it, a part that is missing here proves nothing.
    if ($Folder -eq $Previous -and $missing -notcontains 'launcher') { $missing = @($missing | ForEach-Object { "$_ (perhaps)" }) }
    $draft = Join-Parts $Previous 'change.draft'
    Write-Text $draft ((@('Not there before:') + $missing + @('End')) -join "`n")
    Set-File (Join-Parts $Previous 'change') $draft
    Remove-File $draft
}

function Read-Change {
    # What was not there before. Nothing when the file is not whole.
    $lines = @((Read-Text (Join-Parts $Previous 'change')) -split "`n")
    if ($lines.Count -lt 2 -or $lines[0] -ne 'Not there before:' -or $lines[-1] -ne 'End') { return $null }
    return ($lines -join '|') + '|'
}

function Undo-Swap {
    if (-not [IO.Directory]::Exists($Previous)) { return }
    $change = Join-Parts $Previous 'change'
    $moved = Join-Parts $Previous 'moved'
    $selection = Join-Parts $InstallDir 'current.json'
    # After an older installer the list is made here, before the first part goes back: then it is not in "previous" any more.
    if ([IO.File]::Exists($moved) -and -not [IO.File]::Exists($change)) { Write-Change $Previous }
    if ([IO.File]::Exists($change)) {
        $added = Read-Change
        $unsure = @()
        if ([IO.File]::Exists((Join-Parts $Previous 'current.json'))) { Set-File $selection (Join-Parts $Previous 'current.json') }
        elseif ("$added".Contains('|current.json|')) { Remove-File $selection }
        if ([IO.Directory]::Exists((Join-Parts $Previous 'launcher'))) { Copy-Launcher (Join-Parts $Previous 'launcher') }
        elseif ("$added".Contains('|launcher|')) { Remove-Tree (Join-Parts $InstallDir 'launcher') }
        foreach ($part in $WholeParts) {
            $place = Join-Parts $InstallDir $part
            if ([IO.Directory]::Exists((Join-Parts $Previous $part))) {
                $away = Join-Parts $Previous "$part.away"
                Remove-Tree $away
                Switch-Folder (Join-Parts $Previous $part) $place $away
            }
            elseif ("$added".Contains("|$part|")) { Remove-Tree $place }
            elseif ((-not $added -or $added.Contains("|$part (perhaps)|")) -and [IO.Directory]::Exists($place)) { $unsure += $place }
        }
        if ($unsure.Count) { [void]$Notes.Add("An interrupted upgrade left no clear list of what was new, so this was kept: $($unsure -join ', ')") }
        Remove-File $moved  # first, else the next run would make the list again
        Remove-File $change
    }
    foreach ($part in @('launcher') + $WholeParts) {  # an older installer that was stopped while it moved them away or back
        $place = Join-Parts $InstallDir $part
        if ([IO.Directory]::Exists((Join-Parts $Previous $part)) -and -not [IO.Directory]::Exists($place)) { Move-Folder (Join-Parts $Previous $part) $place }
    }
    try { Remove-Tree $Previous } catch { [void]$Notes.Add("This folder is not needed. The next installer deletes it: $Previous") }
}

function Test-Same([string]$Part) {
    # Whether the installed folder already holds exactly the files of this package. Python's caches do not count.
    $place = Join-Parts $InstallDir $Part
    if (-not [IO.Directory]::Exists($place)) { return $false }
    $there = @(Get-RelativeFiles $place | Where-Object { $_ -notmatch '(^|\\)__pycache__\\' })
    $new = Join-Parts $Staging $Part
    $wanted = @(Get-RelativeFiles $new)
    if (($there | Sort-Object) -join '|' -ne (($wanted | Sort-Object) -join '|')) { return $false }
    foreach ($name in $wanted) { if ((Copy-Hashed "$place\$name" '') -ne (Copy-Hashed "$new\$name" '')) { return $false } }
    return $true
}

function Invoke-Swap {
    New-Folder $Previous
    $selection = Join-Parts $InstallDir 'current.json'
    $launcher = Join-Parts $InstallDir 'launcher'
    if ([IO.File]::Exists($selection)) { [void](Copy-Hashed $selection (Join-Parts $Previous 'current.json')) }
    if ([IO.Directory]::Exists($launcher)) {
        foreach ($name in Get-RelativeFiles $launcher) {
            New-Folder ([IO.Path]::GetDirectoryName("$Previous\launcher\$name"))
            [void](Copy-Hashed "$launcher\$name" "$Previous\launcher\$name")
        }
    }
    Write-Change $InstallDir
    foreach ($part in $WholeParts) {
        $place = Join-Parts $InstallDir $part
        $new = Join-Parts $Staging $part
        if ([IO.Directory]::Exists($new)) {
            if (Test-Same $part) { continue }
            try { Switch-Folder $new $place (Join-Parts $Previous $part) }
            catch { throw "The installed version is in use, perhaps by another user or an open window. Close it and try again. ($($_.Exception.Message))" }
        }
        elseif ([IO.Directory]::Exists($place)) { Move-Folder $place (Join-Parts $Previous $part) }
    }
    Copy-Launcher (Join-Parts $Staging 'launcher')
    Register-Version
    Move-Folder $Previous $Replaced  # from here on the new version counts
}

function Register-Version {
    # The launcher alone knows how versions are hashed, recorded and selected.
    $result = Invoke-Python (Join-Parts $InstallDir 'python/python.exe') @(
        (Join-Parts $InstallDir 'launcher/launcher.py'), 'install', '--root', $InstallDir,
        '--staged', (Join-Parts $Staging 'version'), '--version', $Manifest.version)
    $answer = $null
    try { $answer = ConvertFrom-Json @($result.Out -split '\r?\n')[-1] } catch { }
    if ($result.Code -ne 0 -or -not $answer -or -not $answer.ok) {
        $reason = if ($answer -and $answer.PSObject.Properties['error']) { $answer.error } else { $result.Err }
        throw "The new version could not be added. $reason"
    }
    $script:Registered = $answer
}

function Find-Chrome {
    $places = @(foreach ($hive in 'HKCU:', 'HKLM:') {
        $key = Get-Item -LiteralPath "$hive\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe" -ErrorAction SilentlyContinue
        if ($key) { "$($key.GetValue(''))".Trim('"') }
    })
    $places += @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA | Where-Object { $_ } | ForEach-Object { "$_\Google\Chrome\Application\chrome.exe" })
    return $places | Where-Object { $_ -and [IO.File]::Exists($_) } | Select-Object -First 1
}

function Select-Chrome {
    $chrome = Find-Chrome
    if (-not $chrome) {
        [void]$Notes.Add('No installed Chrome was found, so the browser setting was left alone.')
        return
    }
    $version = [Diagnostics.FileVersionInfo]::GetVersionInfo($chrome).ProductVersion
    $code = 'import sys; sys.path.insert(0, sys.argv[1]); from buddy.config import default_config_path, write_config; p = default_config_path(); ' +
        'print(''kept'' if p.exists() else ''chosen''); p.exists() or write_config(p, {''browser'': {''channel'': ''chrome''}})'
    $result = Invoke-Python (Join-Parts $InstallDir 'python/python.exe') @('-c', $code, (Join-Parts $InstallDir "versions/$($Registered.id)"))
    if ($result.Code -eq 0 -and $result.Out -eq 'chosen') { Write-Host "Buddy will use the installed Chrome $version for its browser tools." }
    elseif ($result.Code -eq 0) { [void]$Notes.Add("Your settings were not changed. To use the installed Chrome ${version}: Settings, Browser to use, Chrome.") }
    else { [void]$Notes.Add("Chrome could not be chosen: $($result.Err)") }
}

$Notes = New-Object Collections.ArrayList
$Registered = $null
$lock = $null; $swapped = $false; $InstalledBefore = $false
try {
    if (-not [Environment]::Is64BitOperatingSystem -or $env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { throw 'Buddy needs 64-bit Windows on an Intel or AMD processor (x64).' }
    $build = [Environment]::OSVersion.Version.Build
    if ($build -lt 17763) { [void]$Notes.Add("This Windows is older than Windows 10 version 1809 (build 17763). It has build $build. Buddy was not made for it.") }

    if (-not $InstallDir) {
        if (-not $env:LOCALAPPDATA) { throw 'LOCALAPPDATA is not set. Use -InstallDir.' }
        $InstallDir = Join-Parts $env:LOCALAPPDATA 'Programs/Buddy'
    }
    $InstallDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir).TrimEnd('\')
    $Staging = Join-Parts $InstallDir 'staging'
    $Previous = Join-Parts $InstallDir 'previous'
    $Replaced = Join-Parts $InstallDir 'replaced'
    $record = Join-Parts $InstallDir 'launcher/install.json'

    $Manifest = Read-Package
    Write-Host "Buddy $($Manifest.version)"
    Test-Package $Manifest

    if ($InstallDir.Length -lt 4) { throw "Buddy needs its own folder, not $InstallDir" }
    if ($env:LOCALAPPDATA -and $InstallDir -eq (Join-Parts $env:LOCALAPPDATA 'Buddy')) { throw "$InstallDir holds Buddy's data. Choose another folder for the program." }
    if (("$InstallDir\").StartsWith($PSScriptRoot.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Choose a folder outside the package.' }
    $known = @($record, $Previous, $Staging, (Join-Parts $InstallDir 'versions') | Where-Object { Test-Path -LiteralPath $_ }).Count
    if (-not $known -and [IO.Directory]::Exists($InstallDir) -and [IO.Directory]::GetFileSystemEntries($InstallDir).Length) {
        throw "$InstallDir already contains other files. Choose an empty folder."
    }
    $longest = ($Manifest.files | ForEach-Object { $_.path.Length } | Measure-Object -Maximum).Maximum
    # "versions\<id>" may be longer than "staging\version", so some room is left.
    if ($InstallDir.Length + 40 + $longest -gt 259) { throw "The name of the folder $InstallDir is too long for Windows. Choose a shorter one." }

    New-Folder $InstallDir
    try { $lock = Use-File (Join-Parts $InstallDir '.install.lock') { [IO.File]::Open((Join-Parts $InstallDir '.install.lock'), 'OpenOrCreate', 'ReadWrite', 'None') } 3 }
    catch { throw 'Another Buddy installer is running.' }

    # Clean up after an installer that was interrupted.
    if ([IO.Directory]::Exists($Previous)) {
        Write-Host 'An earlier upgrade was interrupted. Putting the previous version back first.'
        Undo-Swap
    }
    Remove-Tree $Staging
    Remove-Tree $Replaced

    $shortcuts = @()
    $InstalledBefore = [IO.File]::Exists($record)
    if ($InstalledBefore) {
        $installed = ConvertFrom-Json (Read-Text $record)
        $shortcuts = @($installed.shortcuts)
        Write-Host "Installed now: package $($installed.version)"
        if ([IO.Directory]::Exists((Join-Parts $InstallDir 'chromium')) -and -not $Manifest.browser -and -not $AllowNoBrowser) {
            throw 'The installed version has its own browser, but this package has none. Use -AllowNoBrowser to go on.'
        }
    }
    $size = ($Manifest.files | Measure-Object -Property size -Sum).Sum
    try { $free = ([IO.DriveInfo][IO.Path]::GetPathRoot($InstallDir)).AvailableFreeSpace } catch { $free = $null }
    if ($null -ne $free -and $free -lt $size + 100MB) { throw "Not enough free space. Buddy needs $([Math]::Ceiling($size / 1MB) + 100) MB." }

    Write-Host 'Copying'
    foreach ($file in $Manifest.files) {
        if ($file.path -notlike 'files/*') { continue }
        $to = Join-Parts $Staging $file.path.Substring(6)
        New-Folder ([IO.Path]::GetDirectoryName($to))
        if ((Copy-Hashed (Join-Parts $PSScriptRoot $file.path) $to) -ne $file.sha256) { throw "$($file.path) changed while it was copied." }
    }
    Write-Text (Join-Parts $Staging 'launcher/manifest.json') (Read-Text (Join-Parts $PSScriptRoot 'manifest.json'))
    # This file alone decides where Python looks for code. PYTHONPATH and the current folder no longer count.
    # The launcher adds the selected version.
    Write-Text (Join-Parts $Staging 'python/python313._pth') "python313.zip`r`n.`r`nlib`r`n"
    $folders = @()
    if (-not $NoShortcut) {
        $folders = @($ShortcutFolder | Where-Object { $_ } | ForEach-Object {
            $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($_).TrimEnd('\') })
        if (-not $folders.Count) { $folders = @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop')) }
    }
    $made = @($folders | ForEach-Object { Join-Parts $_ 'Buddy.lnk' })
    if ($folders.Count) { $made += Join-Parts $folders[0] 'Go back to the previous Buddy.lnk' }
    # Earlier packages made this one. Buddy's page needs no password any more.
    $outdated = @($shortcuts | Where-Object { $_ -and [IO.Path]::GetFileName($_) -eq 'Reset Buddy password.lnk' -and [IO.File]::Exists($_) })
    $shortcuts = @(@($shortcuts | Where-Object { $_ -and [IO.File]::Exists($_) }) + $made | Select-Object -Unique)
    Write-Text (Join-Parts $Staging 'launcher/install.json') (ConvertTo-Json ([ordered]@{
        product = 'Buddy'; version = $Manifest.version; installed = [DateTime]::Now.ToString('s'); shortcuts = $shortcuts }))

    Write-Host 'Trying the new version'
    Test-NewVersion

    Stop-RunningBuddy
    Invoke-Swap
    $swapped = $true

    if ($folders.Count) {
        $code = 'import sys, pathlib; root, version, *folders = map(pathlib.Path, sys.argv[1:]); sys.path.insert(0, str(version)); ' +
            'from buddy.web import launch; launch.create_shortcut(folders, root); ' +
            'launch._write_link(folders[0] / ''Go back to the previous Buddy.lnk'', root / ''python'' / ''pythonw.exe'', ' +
            'chr(34) + str(root / ''launcher'' / ''launcher.py'') + chr(34) + '' go-back'', root, ' +
            '''For a version of Buddy that does not work'', launch.ICON)'
        $result = Invoke-Python (Join-Parts $InstallDir 'python/python.exe') (@('-c', $code, $InstallDir, (Join-Parts $InstallDir "versions/$($Registered.id)")) + $folders)
        if ($result.Code -ne 0) { [void]$Notes.Add("The shortcuts could not be made. Start Buddy with $InstallDir\launcher\buddy.cmd start`n$($result.Err)") }
    }
    foreach ($path in $outdated) {
        try {
            $target = Get-ShortcutTarget $path
            if ($target -and $target.StartsWith("$InstallDir\", [StringComparison]::OrdinalIgnoreCase)) { Remove-File $path; Write-Host "Removed $path, because Buddy needs no password any more." }
            else { [void]$Notes.Add("Kept $path, because it points somewhere else.") }
        }
        catch { [void]$Notes.Add("This shortcut is no longer needed, but it could not be deleted: $path") }
    }
    foreach ($path in $Replaced, $Staging) {
        try { Remove-Tree $path } catch { [void]$Notes.Add("This folder is no longer needed, but it could not be deleted: $path") }
    }

    Write-Host ''
    Write-Host "Buddy $($Manifest.version) is installed in $InstallDir" -ForegroundColor Green
    if ($folders.Count) { foreach ($path in $made) { if ([IO.File]::Exists($path)) { Write-Host "Shortcut: $path" } } }
    $own = @($Registered.self_made | Where-Object { $_ })
    if ($own.Count) {
        [void]$Notes.Add("Buddy changed its own code before: $($own -join ', '). These versions are kept, but their changes are NOT part of the version " +
            'that runs now. You can go back to one of them on the Updates page, or ask Buddy to make the change again.')
    }
    if ($UseChrome -or -not $Manifest.browser) { Select-Chrome }
    $exit = 0
}
catch {
    Write-Host ''
    Write-Host $_.Exception.Message -ForegroundColor Red
    $undone = $true
    if ($lock -and -not $swapped) {
        try { Undo-Swap }
        catch { $undone = $false; Write-Host "The previous version could not be put back yet: $($_.Exception.Message)" -ForegroundColor Red }
        try { Remove-Tree $Staging } catch { [void]$Notes.Add("This folder is not needed. The next installer deletes it: $Staging") }
    }
    if ($swapped) { Write-Host 'The new version is in place, but the installer did not finish. Run it again.' }
    elseif (-not $undone) { Write-Host 'Restart the PC and run this installer again. It puts the previous version back first.' }
    elseif ($InstalledBefore) { Write-Host 'Nothing was changed. The version that was installed before is still there.' }
    else { Write-Host 'Buddy was not installed.' }
    $exit = 1
}
finally {
    if ($lock) {
        $lock.Dispose()
        try { Use-File $InstallDir { [IO.File]::Delete((Join-Parts $InstallDir '.install.lock')) } 5 } catch { }
        if ([IO.Directory]::GetFileSystemEntries($InstallDir).Length -eq 0) { [IO.Directory]::Delete($InstallDir) }
    }
}
foreach ($note in $Notes) { Write-Host "Note: $note" -ForegroundColor Yellow }
exit $exit
