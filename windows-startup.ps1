# Windows PowerShell 5.1+. Build the task definition only unless -Install is supplied.
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][string]$AstrBotRoot,
    [Parameter(Mandatory)][string]$PythonExe,
    [string]$TaskName = 'AstrBot-Netease',
    [switch]$Install
)
$ErrorActionPreference = 'Stop'
$rootPath = (Resolve-Path -LiteralPath $AstrBotRoot).Path
$pythonPath = (Resolve-Path -LiteralPath $PythonExe).Path
if (-not (Test-Path -LiteralPath (Join-Path $rootPath 'main.py') -PathType Leaf) -or
    -not (Test-Path -LiteralPath (Join-Path $rootPath 'astrbot') -PathType Container)) {
    throw 'Use the AstrBot source directory, not a plugin folder.'
}
if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf) -or
    [IO.Path]::GetFileName($pythonPath) -ne 'python.exe') {
    throw 'Use python.exe from the AstrBot virtual environment.'
}
$action = New-ScheduledTaskAction -Execute $pythonPath -Argument '-X utf8 main.py' -WorkingDirectory $rootPath
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -RestartCount 10 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
$principal = New-ScheduledTaskPrincipal -UserId 'S-1-5-19' -LogonType ServiceAccount -RunLevel Limited
$definition = New-ScheduledTask -Action $action -Trigger $trigger -Settings $settings -Principal $principal
if (-not $Install) {
    $definition
    return
}
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    throw 'This task name is already in use. Review the existing task before continuing.'
}
if ($PSCmdlet.ShouldProcess($TaskName, 'Register startup task as Local Service')) {
    Register-ScheduledTask -TaskName $TaskName -InputObject $definition
}
