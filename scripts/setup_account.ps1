<#
.SYNOPSIS
Optional. Gives Buddy its own limited Windows account and starts it with the PC.

.DESCRIPTION
Why: a command that Buddy runs can do whatever the Windows account of Buddy can do. With its own
standard account, that is much less than what your account can do.

READ THIS SCRIPT BEFORE YOU RUN IT. It needs administrator rights. It first prints every change, then
asks. It makes:
  1. a local standard account. Windows itself asks you for its password, twice.
  2. the right for that account to run start-up tasks ("Log on as a batch job")
  3. permission to read and start the Buddy program, and to add and select versions of Buddy's own code:
     it may write in versions\ and current.json, but not in launcher\, python\ or chromium\
  4. permission to change files in the folders you name, and in no others
  5. a start-up task that runs Buddy as that account. Windows asks for the password again.
This script never sees, prints or stores the password.

What it does not do: the account can still read what every user of this PC may read, and it can use the
network. Buddy's desktop control and visible browser windows do not work from a start-up task.

THE API KEY: Windows encrypts it for the account that saved it, so a key you entered under your own
account cannot be used by the new one. The script ends by printing how to enter it as the new account.

THE PAGE: Buddy's shortcut opens the page without a password, but only under the account that runs Buddy.
Your own browser runs under your account, so it needs the optional password. The last text of the script
says where to set it.

.PARAMETER Folder
The folders Buddy may work in. They must exist.

.PARAMETER WhatIf
Only print the changes.

.PARAMETER Undo
Take everything back. Name the same folders again. The account's profile folder in C:\Users stays.

.EXAMPLE
Set-ExecutionPolicy -Scope Process Bypass
.\setup_account.ps1 -Folder 'C:\Work', 'D:\Reports' -WhatIf
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string[]]$Folder = @(),
    [ValidatePattern('^[A-Za-z0-9_-]{1,20}$')][string]$AccountName = 'BuddyAgent',
    [ValidatePattern('^[A-Za-z0-9_ -]{1,60}$')][string]$TaskName = 'Buddy',
    [string]$InstallDir,
    [switch]$Undo
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$OnlyShow = [bool]$WhatIfPreference
$WhatIfPreference = $false  # the plan below replaces PowerShell's own messages
$Mark = 'Runs Buddy (made by setup_account.ps1)'
$Plan = New-Object Collections.ArrayList
$Done = New-Object Collections.ArrayList

function Add-Step([string]$Text, [scriptblock]$Action, [string]$Path) { [void]$Plan.Add([pscustomobject]@{ Text = $Text; Action = $Action; Path = $Path }) }

function Invoke-Tool([string]$Program, [string[]]$Arguments) {
    & "$env:SystemRoot\System32\$Program" @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program ended with error $LASTEXITCODE." }
}

function Get-Account { return Get-LocalUser | Where-Object { $_.Name -eq $AccountName } }

function Get-FullFolder([string]$Path) {
    $full = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
    if (-not [IO.Directory]::Exists($full)) { throw "This folder does not exist: $full" }
    $full = [IO.Path]::GetFullPath($full).TrimEnd('\')
    if (([IO.DirectoryInfo]$full).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "This folder is a link. Name the real folder: $full" }
    return $full
}

function Test-WorkFolder([string]$Path) {
    $slash = "$Path\"
    $inside = { param($outer) $outer -and $slash.StartsWith($outer.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase) }
    $users = Split-Path -Parent $env:USERPROFILE
    if ($Path -match '^[A-Za-z]:$' -or $Path -match '^\\\\') { throw "Name a folder on this PC, not a whole drive or a network place: $Path" }
    foreach ($system in $env:SystemRoot, $env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:ProgramData, $InstallDir) {
        if (& $inside $system) { throw "Buddy must not change files in $system" }
    }
    if ("$InstallDir\".StartsWith($slash, [StringComparison]::OrdinalIgnoreCase)) { throw "$Path contains the Buddy program itself. Choose another folder." }
    if ($Path -eq $users -or (Split-Path -Parent $Path) -eq $users) { throw "$Path is a whole user profile. Name a folder inside it." }
}

function Set-BatchRight([string]$Sid, [bool]$Grant) {
    if (-not ('BuddySetup.Rights' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;

namespace BuddySetup
{
    public static class Rights
    {
        [StructLayout(LayoutKind.Sequential)]
        struct ObjectAttributes { public int Length; public IntPtr Root, Name; public int Attributes; public IntPtr Security, Quality; }

        [StructLayout(LayoutKind.Sequential)]
        struct UnicodeString { public ushort Length, MaximumLength; public IntPtr Buffer; }

        [DllImport("advapi32.dll")] static extern uint LsaOpenPolicy(IntPtr system, ref ObjectAttributes attributes, uint access, out IntPtr policy);
        [DllImport("advapi32.dll")] static extern uint LsaAddAccountRights(IntPtr policy, byte[] sid, UnicodeString[] rights, uint count);
        [DllImport("advapi32.dll")] static extern uint LsaRemoveAccountRights(IntPtr policy, byte[] sid, [MarshalAs(UnmanagedType.U1)] bool all, UnicodeString[] rights, uint count);
        [DllImport("advapi32.dll")] static extern uint LsaClose(IntPtr policy);
        [DllImport("advapi32.dll")] static extern int LsaNtStatusToWinError(uint status);

        const uint NotFound = 0xC0000034;

        public static void Change(string account, string right, bool grant)
        {
            SecurityIdentifier id = new SecurityIdentifier(account);
            byte[] sid = new byte[id.BinaryLength];
            id.GetBinaryForm(sid, 0);
            ObjectAttributes attributes = new ObjectAttributes();
            IntPtr policy;
            Check(LsaOpenPolicy(IntPtr.Zero, ref attributes, 0x810, out policy)); // create account, look up names
            IntPtr text = Marshal.StringToHGlobalUni(right);
            try
            {
                UnicodeString[] rights = new UnicodeString[1];
                rights[0].Buffer = text;
                rights[0].Length = (ushort)(right.Length * 2);
                rights[0].MaximumLength = (ushort)(right.Length * 2 + 2);
                uint status = grant ? LsaAddAccountRights(policy, sid, rights, 1) : LsaRemoveAccountRights(policy, sid, false, rights, 1);
                if (grant || status != NotFound) Check(status);
            }
            finally { Marshal.FreeHGlobal(text); LsaClose(policy); }
        }

        static void Check(uint status) { if (status != 0) throw new Win32Exception(LsaNtStatusToWinError(status)); }
    }
}
'@
    }
    [BuddySetup.Rights]::Change($Sid, 'SeBatchLogonRight', $Grant)
}

function Get-TaskXml([string]$Python, [string]$Launcher) {
    $escape = { param($text) [Security.SecurityElement]::Escape($text) }
    return @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>$(& $escape $Mark)</Description></RegistrationInfo>
  <Triggers><BootTrigger><Enabled>true</Enabled><Delay>PT30S</Delay></BootTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>$(& $escape "$env:COMPUTERNAME\$AccountName")</UserId><LogonType>Password</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>5</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>$(& $escape $Python)</Command><Arguments>$(& $escape "`"$Launcher`" run")</Arguments><WorkingDirectory>$(& $escape (Split-Path -Parent $Launcher))</WorkingDirectory></Exec></Actions>
</Task>
"@
}

function Test-TaskXml([string]$Xml) {
    # Windows checks the text here. Nothing is registered.
    $service = New-Object -ComObject Schedule.Service
    $service.Connect()
    $service.NewTask(0).XmlText = $Xml
}

try {
    if (-not $InstallDir) {
        if ([IO.Path]::GetFileName($PSScriptRoot) -eq 'launcher') { $InstallDir = Split-Path -Parent $PSScriptRoot }
        else { $InstallDir = [IO.Path]::Combine($env:LOCALAPPDATA, 'Programs', 'Buddy') }
    }
    $InstallDir = Get-FullFolder $InstallDir
    $python = [IO.Path]::Combine($InstallDir, 'python', 'pythonw.exe')
    $launcher = [IO.Path]::Combine($InstallDir, 'launcher', 'launcher.py')
    $versions = [IO.Path]::Combine($InstallDir, 'versions')
    $selection = [IO.Path]::Combine($InstallDir, 'current.json')
    if (-not $Undo -and @($python, $launcher, $selection | Where-Object { -not [IO.File]::Exists($_) }).Count) { throw "Buddy is not installed in $InstallDir. Install it first, or use -InstallDir." }
    $Folder = @($Folder | Where-Object { $_ } | ForEach-Object { Get-FullFolder $_ } | Select-Object -Unique)
    foreach ($path in $Folder) { Test-WorkFolder $path }

    $account = Get-Account
    if ($account -and $account.Description -ne $Mark) { throw "The account $AccountName exists, but this script did not make it. Use -AccountName with another name." }
    $task = Get-ScheduledTask | Where-Object { $_.TaskName -eq $TaskName -and $_.TaskPath -eq '\' }
    if ($task -and $task.Description -ne $Mark) { throw "The start-up task $TaskName exists, but this script did not make it. Use -TaskName with another name." }
    $script:sid = if ($account) { $account.SID.Value }

    if ($Undo) {
        if ($task) { Add-Step "Stop and delete the start-up task '$TaskName'" {
            Stop-ScheduledTask -TaskName $TaskName -TaskPath '\'
            Unregister-ScheduledTask -TaskName $TaskName -TaskPath '\' -Confirm:$false } }
        if ($account) {
            foreach ($path in @($selection, $versions | Where-Object { Test-Path -LiteralPath $_ }) + @($InstallDir) + $Folder) {
                Add-Step "Remove the permissions of $AccountName from $path" { param($to) Invoke-Tool 'icacls.exe' @($to, '/remove:g', "*$script:sid", '/Q') } $path
            }
            Add-Step "Take back the right 'Log on as a batch job' from $AccountName" { Set-BatchRight $script:sid $false }
            Add-Step "Delete the Windows account $AccountName" { Remove-LocalUser -SID $script:sid }
        }
        if (-not $Plan.Count) { Write-Host 'There is nothing to undo.'; exit 0 }
    }
    else {
        if (-not $Folder.Count) { throw "Name the folders Buddy may work in, for example: -Folder 'C:\Work'" }
        $xml = Get-TaskXml $python $launcher
        Test-TaskXml $xml
        if ($account) { Write-Host "The account $AccountName already exists and is kept." }
        else {
            Add-Step "Make the local standard account $AccountName. Its password does not expire. Windows asks you for the password." {
                Invoke-Tool 'net.exe' @('user', $AccountName, '*', '/add', "/comment:$Mark", '/expires:never')
                $made = Get-Account
                if (-not $made) { throw 'Windows did not make the account.' }
                $script:sid = $made.SID.Value
                Set-LocalUser -SID $script:sid -PasswordNeverExpires $true
            }
        }
        Add-Step "Give $AccountName the right 'Log on as a batch job', which a start-up task needs" { Set-BatchRight $script:sid $true }
        Add-Step "Let $AccountName read and start programs in $InstallDir" { Invoke-Tool 'icacls.exe' @($InstallDir, '/grant', "*$($script:sid):(OI)(CI)RX", '/Q') }
        Add-Step "Let $AccountName add new files directly in $InstallDir, which replacing current.json needs. It cannot change the files that are there." {
            Invoke-Tool 'icacls.exe' @($InstallDir, '/grant', "*$($script:sid):(WD)", '/Q') }
        Add-Step "Let $AccountName change $versions, where versions of Buddy's own code are" { Invoke-Tool 'icacls.exe' @($versions, '/grant', "*$($script:sid):(OI)(CI)M", '/Q') }
        Add-Step "Let $AccountName change $selection, which names the version to start" { Invoke-Tool 'icacls.exe' @($selection, '/grant', "*$($script:sid):M", '/Q') }
        foreach ($path in $Folder) {
            Add-Step "Let $AccountName read, change and delete everything in $path" { param($to) Invoke-Tool 'icacls.exe' @($to, '/grant', "*$($script:sid):(OI)(CI)M", '/Q') } $path
        }
        Add-Step "Make the start-up task '$TaskName': run Buddy as $AccountName when the PC starts, without a window and without administrator rights. Windows asks for the password again." {
            $file = [IO.Path]::GetTempFileName()
            try {
                [IO.File]::WriteAllText($file, $xml, [Text.Encoding]::Unicode)
                Invoke-Tool 'schtasks.exe' @('/create', '/tn', $TaskName, '/xml', $file, '/ru', "$env:COMPUTERNAME\$AccountName", '/rp', '*', '/f')
            }
            finally { [IO.File]::Delete($file) }
        }
    }

    Write-Host ''
    Write-Host 'These changes will be made to this PC:'
    for ($i = 0; $i -lt $Plan.Count; $i++) { Write-Host "  $($i + 1). $($Plan[$i].Text)" }
    Write-Host ''
    if ($OnlyShow) { Write-Host 'Nothing was changed, because of -WhatIf.'; exit 0 }

    $me = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'This needs a PowerShell window that was opened with "Run as administrator". Nothing was changed.' }
    if ((Read-Host 'Type YES to make these changes') -cne 'YES') { throw 'Nothing was changed.' }

    foreach ($step in $Plan) {
        Write-Host "> $($step.Text)"
        & $step.Action $step.Path
        [void]$Done.Add($step.Text)
    }
    Write-Host ''
    if ($Undo) {
        Write-Host 'Everything was taken back.' -ForegroundColor Green
        Write-Host "The profile folder of the account may still be in $(Split-Path -Parent $env:USERPROFILE). It holds Buddy's data for that account."
        Write-Host 'To delete it: Control Panel, System, Advanced system settings, User Profiles.'
        exit 0
    }
    $names = @($Folder | ForEach-Object { "'" + ($_ -replace "'", "''") + "'" }) -join ', '
    Write-Host 'Done. Now set Buddy up once as the new account:' -ForegroundColor Green
    Write-Host '  1. Press the Windows key and R, and paste this line. Windows asks for the password of the new account.'
    Write-Host "     runas /user:$env:COMPUTERNAME\$AccountName `"\`"$python\`" \`"$launcher\`" start`""
    Write-Host '  2. The setup page opens. Enter the API address, the model, the API key and the folders there. The key is'
    Write-Host '     encrypted for this account, which is why it must be entered here and not under your own account.'
    Write-Host '  3. On the same page: Settings, "Open from another computer or Windows account", Set password. Your own browser'
    Write-Host '     needs it, because it runs under another Windows account than Buddy.'
    Write-Host '  4. Restart the PC. Buddy now starts by itself. Open http://127.0.0.1:8765 in your browser and choose'
    Write-Host '     "Open with a password instead".'
    Write-Host '     Always open this address in a new private window, and enter the password only there. Never enter it after'
    Write-Host '     a certificate warning.'
    Write-Host 'Do not use the Buddy entries in your own Start Menu any more. They belong to your account, not to the new one.'
    Write-Host 'For a new password of the page, or to go back to the version before, use the line of step 1 with this at its end'
    Write-Host 'instead of start, and restart the PC afterwards:  start --reset-password   or   go-back'
    Write-Host ''
    Write-Host "To take all of this back: .\setup_account.ps1 -Undo -AccountName $AccountName -TaskName '$TaskName' -Folder $names"
    exit 0
}
catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    if ($Done.Count) {
        Write-Host 'These steps were already done. Run the script again, or use -Undo with the same folders:'
        foreach ($text in $Done) { Write-Host "  $text" }
    }
    exit 1
}
