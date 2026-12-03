import assert from 'node:assert/strict';
import { createMenuHandler } from './bridge_menu.mjs';

const sent = [];
const handler = createMenuHandler({
  appId: 'app',
  loadConfig: async () => ({ recipientOpenId: 'owner', recipientChatId: 'chat' }),
  dispatch: async event => sent.push(event),
});
const event = (key, id = key) => ({ app_id: 'app', event_id: id,
  event_key: key, operator: { operator_id: { open_id: 'owner' } } });
for (const key of ['codex.quota', 'codex.config', 'codex.help']) await handler(event(key));
assert.deepEqual(sent.map(e => e.action.value.cmd), ['quota.refresh', 'config', 'help']);
assert.ok(sent.every(e => e.chatId === 'chat' && e.messageId === undefined));
await handler(event('codex.help'));
await handler({ ...event('codex.help', 'other-user'), operator: { operator_id: { open_id: 'other' } } });
await handler({ ...event('codex.help', 'other-app'), app_id: 'other' });
await handler(event('config.submit'));
await handler({ ...event('codex.help'), event_id: undefined });
assert.equal(sent.length, 3);
await Promise.all([handler(event('codex.help', 'concurrent')), handler(event('codex.help', 'concurrent'))]);
assert.equal(sent.length, 4);
await handler({ header: { app_id: 'app', event_id: 'envelope' }, event: {
  event_key: 'codex.config', operator: { operator_id: { open_id: 'owner' } },
} });
assert.equal(sent.at(-1).action.value.cmd, 'config');
console.log('OK: three menu routes, operator/app validation, deduplication, no synthetic message.');
