param([switch]$SendTestCard, [string]$ConfigPath = (Join-Path $HOME '.lark-channel\automation\config.json'))
$ErrorActionPreference = 'Stop'
$config = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
$larkCli = [string]$config.larkCli
$env:LARK_CHANNEL = '1'
$env:LARK_CHANNEL_HOME = [string]$config.larkChannelHome
$env:LARK_CHANNEL_PROFILE = [string]$config.profile
$env:LARK_CHANNEL_CONFIG = [string]$config.larkChannelConfig
$env:LARKSUITE_CLI_CONFIG_DIR = [string]$config.larkCliConfigDir
$env:HTTP_PROXY = [string]$config.proxy
$env:HTTPS_PROXY = [string]$config.proxy
$env:NO_PROXY = 'localhost,127.0.0.1,::1'
. (Join-Path $PSScriptRoot 'Lark-Bot.ps1')
$output = Invoke-BoundLarkBot -Probe
if ($LASTEXITCODE -ne 0) { throw ($output -join "`n") }
$result = ($output -join "`n") | ConvertFrom-Json
if (-not $result.ok -or -not $result.data.fresh_token_verified) { throw 'Fresh token verification failed' }
$output | Set-Content -LiteralPath (Join-Path ([string]$config.runtimeDir) 'bot-auth-probe.json') -Encoding utf8
Write-Output 'OK: fresh bridge application token obtained and verified; no message sent.'
if ($SendTestCard) {
    $card = @{schema='2.0';body=@{elements=@(
        @{tag='markdown';content='关机提醒认证验证：已通过兼容接口发送。本卡不会触发关机。'},
        @{tag='button';text=@{tag='plain_text';content='立即关机（测试禁用）'};disabled=$true;behaviors=@(@{type='callback';value=@{cmd='shutdown.test.now'}})}
    )}} | ConvertTo-Json -Depth 12 -Compress
    $payload = @{runtime=@{node=[string]$config.node;larkCli=$larkCli};arguments=@('im','+messages-send','--as','bot','--chat-id',[string]$config.recipientChatId,'--msg-type','interactive','--content',$card,'--idempotency-key','shutdown-auth-repair-20261117')}
    $env:PYTHONIOENCODING = 'utf-8'
    $response = ($payload | ConvertTo-Json -Depth 12 -Compress -EscapeHandling EscapeNonAscii) | & 'D:\Apps\Miniconda\python.exe' (Join-Path $PSScriptRoot 'lark_bot_compat.py')
    if ($LASTEXITCODE -ne 0) { throw ($response -join "`n") }
    $sent = ($response -join "`n") | ConvertFrom-Json
    if (-not $sent.ok -or -not $sent.data.message_id) { throw 'Compatibility test card delivery failed' }
    $response | Set-Content -LiteralPath (Join-Path ([string]$config.runtimeDir) 'bot-auth-card-result.json') -Encoding utf8
    Write-Output "OK: compatibility test card delivered, message_id=$($sent.data.message_id)"
}
