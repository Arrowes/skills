function Invoke-BoundLarkBot {
    param([string[]]$Arguments, [switch]$Probe)
    if (-not $Probe) {
        $output = & $larkCli @Arguments 2>&1
        $nativeExit = $LASTEXITCODE
        if ($nativeExit -eq 0) { $global:LASTEXITCODE = 0; return $output }
        try { $failure = ($output -join "`n") | ConvertFrom-Json -ErrorAction Stop } catch { $global:LASTEXITCODE = $nativeExit; return $output }
        if ($failure.error.subtype -ne 'invalid_client' -or $failure.error.code -ne 20140 -or $Arguments -contains '--dry-run') {
            $global:LASTEXITCODE = $nativeExit
            return $output
        }
    }
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = 'D:\Apps\Miniconda\python.exe'
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.StandardOutputEncoding = [Text.Encoding]::UTF8
    $start.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
    $start.Environment['PYTHONIOENCODING'] = 'utf-8'
    $start.ArgumentList.Add((Join-Path $PSScriptRoot 'lark_bot_compat.py'))
    $child = [Diagnostics.Process]::Start($start)
    $errors = $child.StandardError.ReadToEndAsync()
    $child.StandardInput.WriteLine((@{arguments=@($Arguments);probe=[bool]$Probe;runtime=@{node=[string]$config.node;larkCli=$larkCli}} | ConvertTo-Json -Depth 6 -Compress))
    $child.StandardInput.Close()
    $text = $child.StandardOutput.ReadToEnd()
    $child.WaitForExit()
    $global:LASTEXITCODE = $child.ExitCode
    $child.Dispose()
    if (-not $Probe -and $LASTEXITCODE -eq 0) { Write-Warning 'Recovered bot token authentication using the same bridge application.' }
    return $text
}
