import json
import unittest
from lark_bot_compat import build_request


class BotRecoveryTest(unittest.TestCase):
    def test_send_keeps_content_and_retry_identity(self):
        args = ['im', '+messages-send', '--as', 'bot', '--chat-id', 'chat', '--msg-type', 'interactive',
                '--content', '{"body":"测试"}', '--idempotency-key', 'stable']
        method, path, body = build_request(args)
        self.assertEqual((method, path), ('POST', '/open-apis/im/v1/messages?receive_id_type=chat_id'))
        self.assertEqual(body['content'], '{"body":"测试"}')
        self.assertEqual(body['uuid'], build_request(args)[2]['uuid'])

    def test_patch_and_text(self):
        method, path, body = build_request(['im', 'messages', 'patch', '--as', 'bot', '--message-id', 'om_id', '--data', '{"content":"x"}'])
        self.assertEqual((method, path, body), ('PATCH', '/open-apis/im/v1/messages/om_id', {'content': 'x'}))
        body = build_request(['im', '+messages-send', '--as', 'bot', '--user-id', 'ou_id', '--text', '中文'])[2]
        self.assertEqual(json.loads(body['content']), {'text': '中文'})

    def test_reject_other_identities_and_operations(self):
        for args in [['im', '+messages-send', '--as', 'user'], ['drive', '+delete', '--as', 'bot'], ['im', '+messages-send', '--as', 'bot', '--dry-run']]:
            with self.assertRaises(ValueError):
                build_request(args)


if __name__ == '__main__':
    unittest.main()
