$ErrorActionPreference = 'Stop'
$npmRoot = (& npm root -g).Trim()
$target = Join-Path $npmRoot 'lark-channel-bridge\dist\cli.js'
$source = [IO.File]::ReadAllText($target)
$marker = '// lark-scripts native bot menu events v1'
if ($source.Contains($marker)) { Write-Output 'Menu events already installed.'; exit 0 }
$anchor = '  await channel.connect();'
if (($source.Split($anchor).Count - 1) -ne 1) { throw 'Unrecognized bridge startup; no changes made.' }
$module = ([Uri](Join-Path $PSScriptRoot 'bridge_menu.mjs')).AbsoluteUri
$insert = @"
  $marker
  const { attachMenu } = await import("$module");
  attachMenu({
    channel, appId: cfg.accounts.app.id, profile: deps.appPaths.profile, log,
    dispatch: (evt) => handleCardAction({
      channel, evt, sessions: sessions2, sessionCatalog, workspaces,
      activeRuns, agent, processPool: pool, runExecutor: executor,
      controls, pending, chatModeCache, callbackAuth,
      callbackPolicyFingerprintForScope: (scope) => activePolicyFingerprints.get(scope)
    })
  });
  await channel.connect();
"@
$backupDir = Join-Path $HOME '.lark-channel\automation\menu-event-backups'
New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
$backup = Join-Path $backupDir ('cli-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.js')
Copy-Item -LiteralPath $target -Destination $backup
[IO.File]::WriteAllText($target, $source.Replace($anchor, $insert), [Text.UTF8Encoding]::new($false))
& node --check $target
if ($LASTEXITCODE -ne 0) { Copy-Item -LiteralPath $backup -Destination $target -Force; throw 'Syntax check failed; restored original.' }
Write-Output 'Installed bot menu event handlers; bridge restart required.'
