"""Restart the exact bridge after its agent exits. Run once using pythonw."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import subprocess
import time

ROOT = Path(__file__).resolve().parent
RUNTIME = Path.home() / '.lark-channel' / 'automation'
CONFIG = json.loads((RUNTIME / 'config.json').read_text(encoding='utf-8-sig'))
STATUS_NAME = 'quota-command-activation.json'


def run(args, timeout=45):
    return subprocess.run(args, capture_output=True, text=True, encoding='utf-8',
                          errors='replace', creationflags=subprocess.CREATE_NO_WINDOW,
                          timeout=timeout, check=True)


def ps(script):
    return run([CONFIG['pwsh'], '-NoProfile', '-NonInteractive', '-Command', script]).stdout.strip()


def process(pid):
    raw = ps(f"Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' | Select-Object Name,ParentProcessId,CommandLine | ConvertTo-Json -Compress")
    return json.loads(raw) if raw else None


def save(state, **extra):
    (RUNTIME / STATUS_NAME).write_text(
        json.dumps({'state': state, 'time': time.time(), **extra}, indent=2), encoding='utf-8')


def activate(agent_pid, bridge_pid, menu=False, no_card=False):
    save('waiting_for_agent_exit')
    deadline = time.monotonic() + 1200
    agent = process(agent_pid)
    if agent and (agent['Name'] != 'codex.exe' or agent['ParentProcessId'] != bridge_pid):
        raise RuntimeError('Unexpected agent identity')
    while process(agent_pid):
        if time.monotonic() > deadline:
            raise RuntimeError('Agent still active; refusing restart')
        time.sleep(5)
    time.sleep(12)
    while ps(f"Get-CimInstance Win32_Process -Filter 'ParentProcessId={bridge_pid}' | Where-Object Name -eq 'codex.exe' | Select-Object -ExpandProperty ProcessId"):
        if time.monotonic() > deadline:
            raise RuntimeError('Another agent is active; refusing restart')
        time.sleep(5)
    bridge = process(bridge_pid)
    if bridge:
        command = bridge.get('CommandLine') or ''
        if bridge['Name'] != 'node.exe' or 'lark-channel-bridge' not in command or '--profile codex --agent codex' not in command:
            raise RuntimeError('Bridge identity changed; refusing restart')
        ps(f'Stop-Process -Id {bridge_pid} -ErrorAction Stop')
    save('restarting')
    restarted_at = time.time()
    run([CONFIG['pwsh'], '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-File', str(ROOT / 'Bridge-Startup.ps1')], timeout=400)
    raw = ps("Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { $_.CommandLine -match 'lark-channel-bridge' -and $_.CommandLine -match '--profile codex --agent codex' } | Select-Object -ExpandProperty ProcessId | ConvertTo-Json -Compress")
    pids = json.loads(raw) if raw else []
    if not isinstance(pids, list):
        pids = [pids]
    if len(pids) != 1 or pids[0] == bridge_pid:
        raise RuntimeError('Expected exactly one new bridge')
    if menu:
        hooked = False
        for path in Path(CONFIG['bridgeLogDir']).glob('bridge-*.jsonl'):
            if path.stat().st_mtime < restarted_at:
                continue
            for line in path.read_text(encoding='utf-8-sig').splitlines()[-500:]:
                try:
                    entry = json.loads(line)
                    if entry.get('phase') == 'botMenu' and entry.get('event') == 'hooked' and datetime.fromisoformat(entry['ts']).timestamp() >= restarted_at:
                        hooked = True
                except (ValueError, KeyError):
                    continue
        if not hooked:
            raise RuntimeError('Bridge started but menu hook was not verified')
    save('active', bridge_pid=pids[0])
    if no_card:
        return
    run([CONFIG['pwsh'], '-NoProfile', '-NonInteractive', '-File', str(ROOT / 'Quota.ps1'), '-Mode', 'Send'], timeout=180)
    save('active', bridge_pid=pids[0], quota_card_sent=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--agent-pid', type=int, required=True)
    parser.add_argument('--bridge-pid', type=int, required=True)
    parser.add_argument('--menu', action='store_true')
    parser.add_argument('--no-card', action='store_true')
    args = parser.parse_args()
    if args.menu:
        STATUS_NAME = 'menu-event-activation.json'
    try:
        activate(args.agent_pid, args.bridge_pid, args.menu, args.no_card)
    except Exception as exc:
        save('failed', error=f'{type(exc).__name__}: {exc}')
        raise
