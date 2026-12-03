"""Recover only bot message operations rejected with token auth-method code 20140."""
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid


def build_request(args):
    def flag(name, default=None):
        return args[args.index(name) + 1] if name in args else default
    if flag('--as') != 'bot' or '--dry-run' in args:
        raise ValueError('Only explicit bot writes are supported')
    if args[:2] == ['im', '+messages-send']:
        recipient_type = 'chat_id' if '--chat-id' in args else 'open_id'
        recipient = flag('--chat-id') or flag('--user-id')
        if not recipient:
            raise ValueError('Missing recipient')
        msg_type = flag('--msg-type', 'text')
        content = flag('--content') if '--content' in args else json.dumps({'text': flag('--text', '')}, ensure_ascii=False)
        body = dict(receive_id=recipient, msg_type=msg_type, content=content)
        if flag('--idempotency-key'):
            body['uuid'] = str(uuid.uuid5(uuid.NAMESPACE_URL, flag('--idempotency-key')))
        return 'POST', '/open-apis/im/v1/messages?receive_id_type=' + recipient_type, body
    if args[:3] == ['im', 'messages', 'patch'] and flag('--message-id'):
        return 'PATCH', '/open-apis/im/v1/messages/' + urllib.parse.quote(flag('--message-id'), safe=''), json.loads(flag('--data'))
    raise ValueError('Unsupported recovery operation')


def main(request):
    if os.environ.get('LARK_CHANNEL') != '1' or not os.environ.get('LARK_CHANNEL_PROFILE'):
        raise RuntimeError('Bound bridge environment required')
    config = request['runtime']
    def command(args, payload=None):
        result = subprocess.run([config['node']] + args, input=payload,
                                capture_output=True, text=True, encoding='utf-8',
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=45)
        if result.returncode:
            raise RuntimeError('Bound credential provider failed; no alternate profile was used')
        return json.loads(result.stdout)
    cli_script = str(Path(config['larkCli']).parent / 'node_modules/@larksuite/cli/scripts/run.js')
    identity = command([cli_script, 'whoami', '--as', 'bot', '--json'])
    if not identity.get('available') or not identity.get('appId'):
        raise RuntimeError('Current bridge profile has no available bot identity')
    app_id = identity['appId']
    secret_id = 'app-' + app_id
    bridge_script = str(Path(config['larkCli']).parent / 'node_modules/lark-channel-bridge/bin/lark-channel-bridge.mjs')
    credential = command([bridge_script, 'secrets', 'get'], json.dumps({'protocolVersion': 1, 'ids': [secret_id]}))
    secret = credential.get('values', {}).get(secret_id)
    if not secret:
        raise RuntimeError('Current bridge application secret unavailable')
    base = 'https://open.larksuite.com' if identity.get('brand') == 'lark' else 'https://open.feishu.cn'
    def api(method, path, body=None, token=None):
        headers = {'Content-Type': 'application/json; charset=utf-8'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        req = urllib.request.Request(base + path, method=method, headers=headers,
                                     data=json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=35) as response:
                value = json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f'Official bot endpoint returned HTTP {error.code}') from None
        if value.get('code') != 0:
            raise RuntimeError(f"Official bot endpoint returned code {value.get('code')}")
        return value
    issued = api('POST', '/open-apis/auth/v3/tenant_access_token/internal', {'app_id': app_id, 'app_secret': secret})
    token = issued['tenant_access_token']
    if request.get('probe'):
        api('GET', '/open-apis/bot/v3/info', token=token)
        return {'ok': True, 'identity': 'bot', 'data': {'fresh_token_verified': True}}
    method, path, body = build_request(request['arguments'])
    result = api(method, path, body, token)
    return {'ok': True, 'identity': 'bot', 'data': result.get('data', {}), 'auth_recovery': 'bridge_legacy_tenant_token'}


if __name__ == '__main__':
    try:
        print(json.dumps(main(json.load(sys.stdin)), ensure_ascii=False))
    except Exception as error:
        print(json.dumps({'ok': False, 'error': {'type': 'authentication', 'message': str(error)}}))
        sys.exit(1)
