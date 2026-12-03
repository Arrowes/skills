import { readFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';

const commands = new Map([
  ['codex.quota', 'quota.refresh'],
  ['codex.config', 'config'],
  ['codex.help', 'help'],
]);

export function createMenuHandler({ appId, loadConfig, dispatch }) {
  const seen = new Set();
  return async raw => {
    const event = raw.event || raw;
    const command = commands.get(event.event_key);
    const operator = event.operator?.operator_id?.open_id;
    const eventId = raw.header?.event_id || raw.event_id || raw.uuid;
    if (!command || !operator || !eventId || seen.has(eventId)) return;
    if ((event.app_id || raw.header?.app_id) !== appId) return;
    const config = await loadConfig();
    if (operator !== config.recipientOpenId || !config.recipientChatId) return;
    // Check again after the asynchronous config read, before reserving the ID.
    if (seen.has(eventId)) return;
    seen.add(eventId);
    if (seen.size > 512) seen.delete(seen.values().next().value);
    await dispatch({
      chatId: config.recipientChatId,
      operator: { openId: operator, name: event.operator?.operator_name },
      action: { value: { cmd: command } },
      raw: {},
      // Menu clicks have no message to reply to or recall.
    });
  };
}

export function attachMenu({ channel, appId, profile, dispatch, log }) {
  if (typeof channel.dispatcher?.register !== 'function') {
    throw new Error('Bot menu dispatcher unavailable; bridge version changed');
  }
  const handler = createMenuHandler({
    appId, dispatch,
    loadConfig: async () => {
      const config = JSON.parse(await readFile(join(
        process.env.LARK_CHANNEL_HOME || join(homedir(), '.lark-channel'),
        'automation', 'config.json'), 'utf8'));
      return config.profile === profile ? config : {};
    },
  });
  channel.dispatcher.register({
    'application.bot.menu_v6': data => handler(data).catch(error => {
      log.fail('botMenu', error);
    }),
  });
  log.info('botMenu', 'hooked', { keys: [...commands.keys()] });
}
