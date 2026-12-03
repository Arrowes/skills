param([Parameter(Mandatory)][int]$AgentPid, [Parameter(Mandatory)][int]$BridgePid, [string]$TaskName = 'Codex-ActivateQuotaCommand', [switch]$NoCard)
$ErrorActionPreference = 'Stop'
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) { throw 'Activation task already exists.' }
$agentProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$AgentPid"
$bridgeProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$BridgePid"
if ($agentProcess.ParentProcessId -ne $BridgePid -or $bridgeProcess.CommandLine -notmatch 'lark-channel-bridge.*run --profile codex --agent codex') { throw 'Unexpected process identity.' }
$pythonw = Join-Path (Split-Path $PSScriptRoot -Parent) 'body-fitness-coach\.private\.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw)) { throw 'pythonw missing.' }
$arguments = '"{0}" --agent-pid {1} --bridge-pid {2}' -f (Join-Path $PSScriptRoot 'activate_quota_command.py'), $AgentPid, $BridgePid
if ($TaskName -eq 'Codex-ActivateMenuEvents') { $arguments += ' --menu' }
if ($NoCard) { $arguments += ' --no-card' }
$action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1))
$trigger.EndBoundary = (Get-Date).AddDays(1).ToString('s')
$settings = New-ScheduledTaskSettingsSet -Hidden -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -DeleteExpiredTaskAfter (New-TimeSpan -Days 1)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Activate quota shortcut after agent exit and verify quota card delivery' | Select-Object TaskName,State
