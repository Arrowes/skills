$ErrorActionPreference = 'Stop'
$npmRoot = (& npm root -g).Trim()
$target = Join-Path $npmRoot 'lark-channel-bridge\dist\cli.js'
$source = [IO.File]::ReadAllText($target)
$marker = '// lark-scripts native quota command v1'
if ($source.Contains($marker)) { Write-Output 'Quota command already installed.'; exit 0 }
if ($source -match '(?m)^\s*"/quota"\s*:') {
    throw 'Another /quota handler is already installed; no changes made.'
}
$anchor = 'var handlers = {'
if (($source.Split($anchor).Count - 1) -ne 1) { throw 'Unrecognized bridge command registry; no changes made.' }
$module = ([Uri](Join-Path $PSScriptRoot 'bridge_quota.mjs')).AbsoluteUri
$insert = @"
var handlers = {
  $marker
  "/quota": async (args, ctx) => {
    const { handleQuota } = await import("$module");
    return handleQuota(args, ctx);
  },
"@
$backupDir = Join-Path $HOME '.lark-channel\automation\quota-command-backups'
New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
Copy-Item -LiteralPath $target -Destination (Join-Path $backupDir ('cli-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.js'))
$patched = $source.Replace($anchor, $insert)
[IO.File]::WriteAllText($target, $patched, [Text.UTF8Encoding]::new($false))
& node --check $target
if ($LASTEXITCODE -ne 0) {
    [IO.File]::WriteAllText($target, $source, [Text.UTF8Encoding]::new($false))
    throw 'Bridge syntax check failed; restored original.'
}
Write-Output 'Installed /quota; restart the codex bridge to activate.'
