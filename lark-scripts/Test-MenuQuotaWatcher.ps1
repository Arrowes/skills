Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$scriptPath = Join-Path $PSScriptRoot 'Lark-Automation.ps1'
$ast = [Management.Automation.Language.Parser]::ParseFile($scriptPath, [ref]$null, [ref]$null)
$function = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Get-NewCardActions' }, $true)
Invoke-Expression $function.Extent.Text
$config = [pscustomobject]@{ bridgeLogDir = 'fixture'; recipientChatId = 'chat' }
$now = [DateTimeOffset]::Now
$fixture = @(
    @{ ts=$now.ToString('o'); phase='cardAction'; event='cmd'; scope='chat'; cmd='quota.refresh' },
    @{ ts=$now.AddSeconds(1).ToString('o'); phase='cardAction'; event='cmd'; scope='chat'; cmd='quota.refresh'; msgId='card' },
    @{ ts=$now.ToString('o'); phase='cardAction'; event='cmd'; scope='other'; cmd='quota.refresh' }
) | ForEach-Object { $_ | ConvertTo-Json -Compress }
function Get-ChildItem { param($LiteralPath, $Filter, [switch]$File, $ErrorAction) [pscustomobject]@{ LastWriteTime=(Get-Date); FullName='fixture' } }
function Get-Content { param($LiteralPath, $ErrorAction) $fixture }
$state = [pscustomobject]@{ eventKeys=@() }
$events = @(Get-NewCardActions $state $now.AddMinutes(-1))
if ($events.Count -ne 2 -or $events[0].messageId -ne '' -or $events[1].messageId -ne 'card') { throw 'Menu/card events were not both accepted.' }
$state.eventKeys = @($events[0].key)
$events = @(Get-NewCardActions $state $now.AddMinutes(-1))
if ($events.Count -ne 1 -or $events[0].messageId -ne 'card') { throw 'Event deduplication failed.' }
Write-Output 'OK: menu without msgId, original card, chat whitelist and deduplication.'
