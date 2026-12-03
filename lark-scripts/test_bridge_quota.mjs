import assert from 'node:assert/strict';
import { requestQuota } from './bridge_quota.mjs';

const sent = [];
const msg = { chatType: 'p2p', chatId: 'chat', senderId: 'other', messageId: 'message' };
const channel = { send: async (...args) => sent.push(args) };
await assert.rejects(requestQuota('', { msg, channel }, async () => { throw new Error('quota offline'); }), /quota offline/);
assert.equal(sent.length, 1);
assert.equal(sent[0][0], msg.chatId);
assert.match(sent[0][1].markdown, /暂时无法查询/);
console.log('OK: query failure receives a friendly reply in the requesting chat.');
