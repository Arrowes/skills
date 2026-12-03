import { readFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';

const quotaScript = fileURLToPath(new URL('./Quota.ps1', import.meta.url));
const runFile = promisify(execFile);

export async function requestQuota(args, ctx, render) {
  if (ctx.fromCardAction) return false;
  if (args.trim() || ctx.msg.chatType !== 'p2p') return false;

  const options = { replyTo: ctx.msg.messageId };
  try {
    const card = await render();
    await ctx.channel.send(ctx.msg.chatId, { card }, options);
  } catch (error) {
    await ctx.channel.send(ctx.msg.chatId, { markdown: '暂时无法查询 Codex 额度，请稍后再试。' }, options);
    throw error;
  }
  return true;
}

export async function handleQuota(args, ctx) {
  const configPath = join(
    process.env.LARK_CHANNEL_HOME || join(homedir(), '.lark-channel'),
    'automation', 'config.json');
  const config = JSON.parse(await readFile(configPath, 'utf8'));
  if ((ctx.controls?.profile ?? process.env.LARK_CHANNEL_PROFILE) !== config.profile) return;
  return requestQuota(args, ctx, async () => {
    const { stdout } = await runFile(config.pwsh, [
      '-NoLogo', '-NoProfile', '-NonInteractive', '-File', quotaScript,
      '-Mode', 'Render', '-ConfigPath', configPath,
    ], { windowsHide: true, timeout: 30_000 });
    return JSON.parse(stdout);
  });
}
