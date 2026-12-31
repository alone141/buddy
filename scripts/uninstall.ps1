<#
.SYNOPSIS
Removes Buddy, but keeps its settings, tasks, notes, logs and the versions it made of itself.

.DESCRIPTION
Removes the files that the installer copied, what Python wrote beside them, and shortcuts that point
to this copy of Buddy. Files that you added to the folder stay, and so do versions of Buddy's code that
Buddy made itself: a later installation finds them again. If you made a Windows account for
Buddy with setup_account.ps1, undo that first.

.PARAMETER RemoveData
Also delete %LOCALAPPDATA%\Buddy of the current user: settings, saved API key, tasks, notes and logs,
and the versions that Buddy made of itself. This cannot be undone.

.PARAMETER StartupFolder
Where the link of "Start Buddy with Windows" is. Default: the Startup folder of the current user.

.PARAMETER Force
Do not ask before removing the program.
#>
[CmdletBinding()]
param([string]$InstallDir, [switch]$RemoveData, [switch]$Force, [string]$StartupFolder)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

function Remove-Tree([string]$Path) {
    # Deletes links themselves and never what they point to.
    $folder = [IO.DirectoryInfo]$Path
    if (-not $folder.Exists) { return }
    if (-not ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        foreach ($child in $folder.GetFileSystemInfos()) {
            if ($child -is [IO.DirectoryInfo]) { Remove-Tree $child.FullName }
            else { $child.Attributes = 'Normal'; $child.Delete() }
        }
    }
    $folder.Delete()
}

function Remove-EmptyFolders([string]$Path) {
    foreach ($child in ([IO.DirectoryInfo]$Path).GetDirectories()) {
        if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        if ($child.Name -eq '__pycache__') { Remove-Tree $child.FullName } else { Remove-EmptyFolders $child.FullName }
    }
    if ([IO.Directory]::GetFileSystemEntries($Path).Length -eq 0) { [IO.Directory]::Delete($Path) }
}

function Get-ShortcutTarget([string]$Path) {
    $shell = New-Object -ComObject Shell.Application
    $item = $shell.NameSpace([IO.Path]::GetDirectoryName($Path)).ParseName([IO.Path]::GetFileName($Path))
    if ($item -and $item.IsLink) { return $item.GetLink.Path }
}

try {
    if (-not $InstallDir) {
        if ([IO.Path]::GetFileName($PSScriptRoot) -eq 'launcher') { $InstallDir = Split-Path -Parent $PSScriptRoot }
        else { $InstallDir = [IO.Path]::Combine($env:LOCALAPPDATA, 'Programs', 'Buddy') }
    }
    $InstallDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir).TrimEnd('\')
    $launcher = [IO.Path]::Combine($InstallDir, 'launcher')
    $record = [IO.Path]::Combine($launcher, 'install.json')
    $list = [IO.Path]::Combine($launcher, 'manifest.json')
    $versions = [IO.Path]::Combine($InstallDir, 'versions')
    if (-not [IO.File]::Exists($record) -or -not [IO.File]::Exists($list)) { throw "Buddy is not installed in $InstallDir" }
    $installed = ConvertFrom-Json ([IO.File]::ReadAllText($record))
    $manifest = ConvertFrom-Json ([IO.File]::ReadAllText($list))
    if ($installed.product -ne 'Buddy' -or $manifest.product -ne 'Buddy') { throw "$InstallDir does not belong to Buddy." }

    function Get-RunningBuddy {
        Get-Process | Where-Object {
            try { $_.Path -and $_.Path.StartsWith("$InstallDir\", [StringComparison]::OrdinalIgnoreCase) } catch { $false } }
    }
    $running = @(Get-RunningBuddy)
    $question = "Remove Buddy $($manifest.version) from $InstallDir"
    if ($running.Count) { $question += ' and close it, because it is running' }
    if ($RemoveData) { $question += ", and delete all of its data for good" }
    if (-not $Force) {
        $answer = ''
        try { $answer = Read-Host "$question`? (y/n)" } catch { }
        if ($answer -notmatch '^\s*y') { throw 'Nothing was removed.' }
    }
    # The launcher starts a Buddy that ended unexpectedly again, so look until nothing is left.
    for ($try = 1; $running.Count -and $try -le 10; $try++) {
        foreach ($process in $running) { try { $process.Kill(); [void]$process.WaitForExit(10000) } catch { } }
        Start-Sleep -Milliseconds 300
        $running = @(Get-RunningBuddy)
    }

    $parts = @(foreach ($file in $manifest.files) {
        if ($file.path -match '(^|/)\.\.(/|$)|^/|[\\:]') { throw "The list of installed files is damaged: $($file.path)" }
        if ($file.path -match '^files/((launcher|python|chromium)/.+)$') { [IO.Path]::Combine($InstallDir, ($Matches[1] -replace '/', '\')) }
    })
    foreach ($path in $parts -match '\.(exe|dll|pyd)$') {
        if (-not [IO.File]::Exists($path)) { continue }
        try { [IO.File]::Open($path, 'Open', 'Read', 'None').Dispose() }
        catch { throw "Nothing was removed, because this file is in use: $path. Close Buddy and try again." }
    }

    # The page can make shortcuts too, always with this name and in these places. Earlier packages also made
    # "Reset Buddy password". The switch "Start Buddy with Windows" makes a link in the Startup folder.
    if (-not $StartupFolder) { $StartupFolder = [Environment]::GetFolderPath('Startup') }
    $places = @($installed.shortcuts) + @('Programs', 'Desktop' | ForEach-Object { [IO.Path]::Combine([Environment]::GetFolderPath($_), 'Buddy.lnk') }) +
        @('Reset Buddy password.lnk', 'Go back to the previous Buddy.lnk' | ForEach-Object { [IO.Path]::Combine([Environment]::GetFolderPath('Programs'), $_) })
    if ($StartupFolder) { $places += [IO.Path]::Combine($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($StartupFolder), 'Buddy.lnk') }
    foreach ($path in $places | Where-Object { $_ } | Select-Object -Unique) {
        if (-not [IO.File]::Exists($path) -or [IO.Path]::GetExtension($path) -ne '.lnk') { continue }
        $target = Get-ShortcutTarget $path
        if ($target -and $target.StartsWith("$InstallDir\", [StringComparison]::OrdinalIgnoreCase)) { [IO.File]::Delete($path); Write-Host "Removed $path" }
        else { Write-Host "Kept $path, because it points somewhere else." }
    }

    # Packaged versions can be installed again. A version that Buddy made is the user's work.
    $kept = @()
    if ([IO.Directory]::Exists($versions)) {
        [IO.File]::Delete("$versions\launcher.json")  # written by the launcher; the other .json files describe versions
        foreach ($about in [IO.Directory]::GetFiles($versions, '*.json')) {
            $id = [IO.Path]::GetFileNameWithoutExtension($about)
            $source = try { (ConvertFrom-Json ([IO.File]::ReadAllText($about))).source } catch { 'unknown' }
            if ($source -ne 'package' -and -not $RemoveData) { $kept += $id; continue }
            Remove-Tree "$versions\$id"
            [IO.File]::Delete("$versions\$id.diff")
            [IO.File]::Delete($about)
        }
        foreach ($path in [IO.Directory]::GetFileSystemEntries($versions)) {
            $name = [IO.Path]::GetFileName($path)
            if ($name -match '^(launcher\.lock|state\.lock|go-back\.lock|stop\.request|launcher\.log(\.1)?|\.(new|status)-[0-9a-f]+)$') { [IO.File]::Delete($path) }
            elseif ($name -match '^\.(building-[0-9a-f]+|no-cache)$') { Remove-Tree $path }
        }
    }
    [IO.File]::Delete([IO.Path]::Combine($InstallDir, 'current.json'))

    $inUse = @()
    foreach ($path in $parts) {
        if (-not [IO.File]::Exists($path)) { continue }
        try { [IO.File]::SetAttributes($path, 'Normal'); [IO.File]::Delete($path) } catch { $inUse += $path }
    }
    if ($inUse.Count) { throw "Some files are in use, for example $($inUse[0]). Close Buddy and run this again." }
    foreach ($name in 'staging', 'previous', 'replaced') { Remove-Tree "$InstallDir\$name" }
    # The two lists that a second attempt needs go last.
    [IO.File]::Delete($list)
    [IO.File]::Delete($record)
    foreach ($name in 'launcher', 'python', 'chromium') { if ([IO.Directory]::Exists("$InstallDir\$name")) { Remove-EmptyFolders "$InstallDir\$name" } }
    if ([IO.Directory]::Exists($versions) -and [IO.Directory]::GetFileSystemEntries($versions).Length -eq 0) { [IO.Directory]::Delete($versions) }
    if ([IO.Directory]::Exists($InstallDir)) {
        if ([IO.Directory]::GetFileSystemEntries($InstallDir).Length -eq 0) { [IO.Directory]::Delete($InstallDir) }
        elseif ($kept.Count) { Write-Host "Kept the versions that Buddy made of itself, in ${versions}: $($kept -join ', ')" }
        else { Write-Host "Kept files that the installer did not put there: $InstallDir" }
    }
    Write-Host 'Buddy was removed.' -ForegroundColor Green

    $data = [IO.Path]::Combine($env:LOCALAPPDATA, 'Buddy')
    if ([IO.Directory]::Exists($data)) {
        $settings = [IO.Path]::Combine($data, 'config.toml')
        $elsewhere = if ([IO.File]::Exists($settings)) {
            [IO.File]::ReadAllLines($settings) | Where-Object { $_ -match '^\s*data_dir\s*=\s*(.+)$' } | ForEach-Object { $Matches[1] }
        }
        if ($RemoveData) { Remove-Tree $data; Write-Host "Deleted $data" }
        else { Write-Host "Your settings, tasks and logs are still in $data" }
        if ($elsewhere) { Write-Host "The settings name this data folder. If it is another one, it was not touched: $elsewhere" }
    }
    exit 0
}
catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
}
