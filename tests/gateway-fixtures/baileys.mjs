// The real protocol library/auth serializer runs; only the remote socket is fake.
export * from '../../node_modules/@whiskeysockets/baileys/lib/index.js';
import { proto } from '../../node_modules/@whiskeysockets/baileys/lib/index.js';
import { EventEmitter } from 'node:events';
import { appendFile, mkdir } from 'node:fs/promises';
import path from 'node:path';
import { appendFileSync } from 'node:fs';
let socketCount = 0;
// After { op: 'hold' }, new sockets never finish connecting.
let hold = false;
if (process.env.WA_TEST_CONTROL === 'ipc') process.on('message', ({ op }) => { hold ||= op === 'hold'; });
const deliveryKey = { id: 'fixture-send', remoteJid: '15550001@s.whatsapp.net', fromMe: true };
let groupMetadataReply = { subject: 'Fixture Group', owner: '15550001@s.whatsapp.net',
  participants: [{ id: '15550001@s.whatsapp.net', admin: 'superadmin' }] };
let current = null;
// WA_TEST_CONTROL=ipc lets a test drive the newest fake socket over the IPC
// channel: emit socket events, change what groupMetadata returns, or change
// in-memory credentials without a creds.update event.
if (process.env.WA_TEST_CONTROL === 'ipc' && process.send) {
  process.on('message', async ({ id, op, event, payload, metadata, creds, key }) => {
    let result;
    if (op === 'emit') current?.socket.ev.emit(event, payload);
    else if (op === 'group') groupMetadataReply = metadata;
    else if (op === 'creds') Object.assign(current.auth.creds, creds);
    else if (op === 'lookup') result = (await current?.getMessage?.(key)) ?? null;
    process.send({ id, ok: Boolean(current), result });
  });
  process.channel?.unref();
}
export default function makeSocket({ auth, getMessage }) {
  const instance = ++socketCount;
  if (process.env.WA_TEST_SOCKET_LOG) appendFileSync(process.env.WA_TEST_SOCKET_LOG, `${instance}\n`);
  if (process.env.WA_TEST_LOGIN_FLOW === 'linked-connecting') auth.creds.me = { id: '15550000:1@s.whatsapp.net' };
  const ev = new EventEmitter();
  const socket = {
    ev, authState: auth, user: { id: '15550000@s.whatsapp.net' },
    end() {}, sendPresenceUpdate: async () => {}, readMessages: async () => {},
    groupMetadata: async (id) => ({ id, ...groupMetadataReply }),
    sendMessage: async (to, payload, options) => {
      await appendFile(process.env.WA_TEST_SEND_LOG, JSON.stringify({ to, payload, options }) + '\n');
      if (process.env.WA_TEST_RETRY_LOG && payload.text) {
        const key = { ...deliveryKey, remoteJid: to };
        setImmediate(() => ev.emit('messages.update', [
          { key, update: { status: proto.WebMessageInfo.Status.DELIVERY_ACK } },
        ]));
        return { key, message: { conversation: payload.text } };
      }
      return { key: { id: 'fixture-send', remoteJid: to, fromMe: true }, message: payload };
    },
  };
  current = { socket, auth, getMessage };
  setImmediate(async () => {
    if (hold) return;
    if (process.env.WA_TEST_LOGIN_FLOW === 'qr-pairing') {
      ev.emit('connection.update', { isNewLogin: true });
    } else if (process.env.WA_TEST_LOGIN_FLOW?.startsWith('qr-expiry')) {
      if (process.env.WA_TEST_LOGIN_FLOW === 'qr-expiry-save-error' && instance === 1) {
        await mkdir(path.join(process.env.WA_AUTH_DIR, 'creds.json.tmp'));
        ev.emit('creds.update', {});
      }
      ev.emit('connection.update', { qr: `fixture-qr-${instance}` });
      if (instance === 1) setTimeout(() => ev.emit('connection.update', {
        connection: 'close', lastDisconnect: { error: { message: 'QR refs attempts ended', output: { statusCode: 408 } } },
      }), 40);
    } else if (process.env.WA_TEST_LOGIN_FLOW === 'qr-transient-close') {
      ev.emit('connection.update', { qr: 'fixture-qr-before-close' });
      setTimeout(() => ev.emit('connection.update', {
        connection: 'close',
        lastDisconnect: { error: { message: 'Connection Closed', output: { statusCode: 428 } } },
      }), 40);
    } else if (process.env.WA_TEST_LOGIN_FLOW === 'linked-connecting') {
      ev.emit('connection.update', { connection: 'connecting' });
    } else {
      if (process.env.WA_TEST_LOGIN_FLOW === 'linked-web') auth.creds.me = { id: '15550000:1@s.whatsapp.net' };
      if (process.env.WA_TEST_RETRY_LOG && instance > 1) {
        const prior = await getMessage?.(deliveryKey);
        const wrongChat = await getMessage?.({ ...deliveryKey, remoteJid: '15550002@s.whatsapp.net' });
        const notOurs = await getMessage?.({ ...deliveryKey, fromMe: false });
        await appendFile(process.env.WA_TEST_RETRY_LOG, JSON.stringify({
          retryText: prior?.conversation ?? null,
          wrongChat: wrongChat?.conversation ?? null,
          notOurs: notOurs?.conversation ?? null,
        }) + '\n');
      }
      ev.emit('connection.update', { connection: 'open' });
      ev.emit('creds.update', {});
    }
  });
  return socket;
}
