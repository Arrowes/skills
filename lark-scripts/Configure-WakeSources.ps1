[CmdletBinding()]
param(
    [ValidateSet('Status', 'Apply', 'Restore')]
    [string]$Mode = 'Status'
)

$ErrorActionPreference = 'Stop'
$stateDir = Join-Path $env:ProgramData 'Codex'
$statePath = Join-Path $stateDir 'wake-settings-backup.json'

function Get-WakeState {
    $pattern = Get-NetAdapterAdvancedProperty -Name 'WLAN' -RegistryKeyword '*WakeOnPattern'
    $magic = Get-NetAdapterAdvancedProperty -Name 'WLAN' -RegistryKeyword '*WakeOnMagicPacket'
    $gameViewer = @(
        Get-CimInstance -Namespace 'root\wmi' -ClassName 'MSPower_DeviceWakeEnable' |
            Where-Object InstanceName -Like 'HID\GVInput*' |
            Select-Object InstanceName, Enable
    )

    [pscustomobject]@{
        CapturedAt = (Get-Date).ToString('o')
        WakeOnPattern = [int]$pattern.RegistryValue[0]
        WakeOnMagicPacket = [int]$magic.RegistryValue[0]
        GameViewerWakeEntries = $gameViewer
    }
}

function Assert-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Apply and Restore must be run as administrator.'
    }
}

if ($Mode -eq 'Status') {
    Get-WakeState | ConvertTo-Json -Depth 4
    exit 0
}

Assert-Administrator

if ($Mode -eq 'Apply') {
    if (-not (Test-Path -LiteralPath $statePath)) {
        New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
        Get-WakeState | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statePath -Encoding UTF8
    }

    Get-CimInstance -Namespace 'root\wmi' -ClassName 'MSPower_DeviceWakeEnable' |
        Where-Object { $_.InstanceName -Like 'HID\GVInput*' -and $_.Enable } |
        Set-CimInstance -Property @{ Enable = $false }

    Set-NetAdapterAdvancedProperty -Name 'WLAN' -RegistryKeyword '*WakeOnPattern' -RegistryValue 0 -NoRestart
}
else {
    if (-not (Test-Path -LiteralPath $statePath)) {
        throw "Backup not found: $statePath"
    }

    $backup = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
    Set-NetAdapterAdvancedProperty -Name 'WLAN' -RegistryKeyword '*WakeOnPattern' -RegistryValue ([int]$backup.WakeOnPattern) -NoRestart

    foreach ($saved in @($backup.GameViewerWakeEntries)) {
        $current = Get-CimInstance -Namespace 'root\wmi' -ClassName 'MSPower_DeviceWakeEnable' |
            Where-Object InstanceName -EQ $saved.InstanceName
        if ($null -ne $current) {
            $current | Set-CimInstance -Property @{ Enable = [bool]$saved.Enable }
        }
    }
}

Get-WakeState | ConvertTo-Json -Depth 4
