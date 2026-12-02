import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { proto } from "@whiskeysockets/baileys";
import { createOutboundRetryStore, installReliableOutbound, outgoingRetryMessage } from "./outbound-delivery.mjs";
import { createDeliveryDiagnostics, submitObservedPresence } from "./delivery-diagnostics.mjs";

const options = {
  encode: (message) => proto.Message.encode(message).finish(),
  decode: (bytes) => proto.Message.decode(bytes),
};

test("retry payloads survive process restart, remain chat scoped and expire", async (t) => {
  const directory = await mkdtemp(path.join(tmpdir(), "wa-retry-cache-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const filename = path.join(directory, "astrbot-outbound-retry-v1.json");
  let clock = 100;
  const config = { ...options, filename, now: () => clock, maxAgeMs: 30 };
  const key = { remoteJid: "test-dm@s.whatsapp.net", id: "id-1", fromMe: true };
  const other = { ...key, remoteJid: "test-group@g.us" };
  let journal = await createOutboundRetryStore(config);
  await Promise.all([
    journal.remember({ key, message: { conversation: "first" } }),
    journal.remember({ key: other, message: { conversation: "second" } }),
  ]);
  assert.equal(await journal.remember({ key: { ...key, id: "inbound", fromMe: false }, message: { conversation: "incoming" } }), false);
  await journal.flush();
  if (process.platform !== "win32") assert.equal((await stat(filename)).mode & 0o777, 0o600);
  assert.equal(JSON.parse(await readFile(filename, "utf8")).entries.length, 2);
  // Recreate the journal so this exercises reading the on-disk session format.
  journal = await createOutboundRetryStore(config);
  assert.equal(outgoingRetryMessage(journal, key)?.conversation, "first");
  assert.equal(outgoingRetryMessage(journal, other)?.conversation, "second");
  assert.equal(outgoingRetryMessage(journal, { ...key, remoteJid: "unknown@s.whatsapp.net" }), undefined);
  assert.equal(outgoingRetryMessage(journal, { ...key, remoteJid: "alias@lid" }, () => ["alias@lid", key.remoteJid])?.conversation, "first");
  clock += 31;
  assert.equal(outgoingRetryMessage(journal, key), undefined);
  assert.equal(outgoingRetryMessage(journal, other), undefined);
});

test("successful group sends keep their options and retry writes keep the edit target", async () => {
  const sent = [];
  const retained = [];
  const errors = [];
  const target = "test-group@g.us";
  const updated = { conversation: "updated" };
  const socket = { sendMessage: async (...args) => {
    sent.push(args);
    return {
      key: { remoteJid: target, id: "edit-event", fromMe: true },
      message: { protocolMessage: { editedMessage: updated } },
    };
  } };
  installReliableOutbound(socket, { remember: async (value) => retained.push(value) },
    { onError: (error) => errors.push(error) });
  const edit = { remoteJid: target, id: "original", fromMe: true };
  const content = { edit };
  const sendOptions = { useCachedGroupMetadata: true, ephemeralExpiration: 900 };
  const result = await socket.sendMessage(target, content, sendOptions);
  assert.deepEqual(sent, [[target, content, sendOptions]]);
  assert.deepEqual(retained, [result, { key: edit, message: updated }]);
  assert.deepEqual(errors, []);
});

test("delivery diagnostics distinguish submission from receipt and rotate private identifiers", async () => {
  const statuses = proto.WebMessageInfo.Status;
  const chat = "test-dm@s.whatsapp.net";
  const id = "outgoing-id";
  const key = { remoteJid: chat, id, fromMe: true };
  const journal = createDeliveryDiagnostics({
    statuses, aliases: (value) => value === chat || value === "alias@lid" ? [chat, "alias@lid"] : [value],
  });
  assert.equal(journal.rememberSent(key), true);
  journal.messageUpdates([{ key: { ...key, remoteJid: "other@s.whatsapp.net" }, update: { status: statuses.DELIVERY_ACK } }]);
  let [message] = journal.snapshot().messages;
  assert.equal(message.recipientStatus, "unknown");
  journal.messageUpdates([{ key: { ...key, remoteJid: "alias@lid" }, update: { status: statuses.SERVER_ACK } }]);
  journal.receiptUpdates([{ key, receipt: { userJid: "customer@s.whatsapp.net", readTimestamp: 1700000000 } }]);
  await submitObservedPresence({ sendPresenceUpdate: async () => {} }, journal, "composing", chat);
  const snapshot = journal.snapshot();
  [message] = snapshot.messages;
  assert.equal(message.recipientStatus, "read");
  assert.equal(message.recipientCounts.read, 1);
  assert.equal(snapshot.presence[0].recipientTypingUi, "unknown");
  assert.doesNotMatch(JSON.stringify(snapshot), /test-dm|customer@|outgoing-id|alias@/);
  journal.clear();
  await submitObservedPresence({ sendPresenceUpdate: async () => {} }, journal, "paused", chat, () => false);
  assert.deepEqual(journal.snapshot().presence, []);
  journal.rememberSent(key);
  assert.notEqual(journal.snapshot().messages[0].chatHash, message.chatHash);
});
