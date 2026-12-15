import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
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

const sent = (id, text, chat = "test-dm@s.whatsapp.net") => ({
  key: { remoteJid: chat, id, fromMe: true }, message: { conversation: text },
});
const bodyLength = (text) => Buffer.from(options.encode({ conversation: text })).toString("base64").length;

test("retry cache evicts the least recently remembered entries by count and by bytes", async (t) => {
  const directory = await mkdtemp(path.join(tmpdir(), "wa-retry-limit-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const byCount = await createOutboundRetryStore({ ...options, filename: path.join(directory, "count.json"), maxEntries: 2 });
  for (const id of ["a", "b", "c"]) await byCount.remember(sent(id, id));
  assert.equal(byCount.get("test-dm@s.whatsapp.net", "a"), undefined);
  await byCount.remember(sent("b", "b again")); // re-sending refreshes recency
  await byCount.remember(sent("d", "d"));
  assert.equal(byCount.get("test-dm@s.whatsapp.net", "c"), undefined);
  assert.equal(byCount.get("test-dm@s.whatsapp.net", "b")?.conversation, "b again");
  assert.equal(byCount.get("test-dm@s.whatsapp.net", "d")?.conversation, "d");

  const text = "x".repeat(30);
  const maxBytes = bodyLength(text) * 2;
  const byBytes = await createOutboundRetryStore({ ...options, filename: path.join(directory, "bytes.json"), maxBytes });
  assert.equal(await byBytes.remember(sent("huge", "y".repeat(100))), false);
  for (const id of ["1", "2", "3"]) assert.equal(await byBytes.remember(sent(id, text)), true);
  assert.equal(byBytes.get("test-dm@s.whatsapp.net", "1"), undefined);
  assert.equal(byBytes.get("test-dm@s.whatsapp.net", "2")?.conversation, text);
  assert.equal(byBytes.get("test-dm@s.whatsapp.net", "3")?.conversation, text);
  await byBytes.flush();
  const saved = JSON.parse(await readFile(path.join(directory, "bytes.json"), "utf8"));
  assert.deepEqual(saved.entries.map((entry) => entry.id), ["2", "3"]);
});

test("retry cache loads only valid, unexpired entries and reports unusable files", async (t) => {
  const directory = await mkdtemp(path.join(tmpdir(), "wa-retry-load-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const filename = path.join(directory, "retry.json");
  const errors = [];
  const config = { ...options, filename, now: () => 1000, maxAgeMs: 100, onError: (error) => errors.push(error.message) };
  const body = Buffer.from(options.encode({ conversation: "kept" })).toString("base64");

  await createOutboundRetryStore(config);
  assert.deepEqual(errors, [], "a missing file is a fresh cache, not an error");

  await writeFile(filename, JSON.stringify({ schema: 1, entries: [
    { chat: "c@s.whatsapp.net", id: "fresh", body, at: 950 },
    { chat: "c@s.whatsapp.net", id: "expired", body, at: 899 },
    { chat: "c@s.whatsapp.net", id: "no-time", body },
    { chat: "", id: "no-chat", body, at: 950 },
    { chat: "c@s.whatsapp.net", id: 7, body, at: 950 },
    { chat: "c@s.whatsapp.net", id: "corrupt", body: "!!not-protobuf!!", at: 950 },
    null,
  ] }));
  const store = await createOutboundRetryStore(config);
  assert.equal(store.get("c@s.whatsapp.net", "fresh")?.conversation, "kept");
  for (const id of ["expired", "no-time", "no-chat"]) assert.equal(store.get("c@s.whatsapp.net", id), undefined, id);
  assert.deepEqual(errors, []);
  assert.equal(store.get("c@s.whatsapp.net", "corrupt"), undefined);
  assert.equal(errors.length, 1, "an undecodable payload is reported once and dropped");
  assert.equal(store.get("c@s.whatsapp.net", "corrupt"), undefined);
  assert.equal(errors.length, 1);

  errors.length = 0;
  await writeFile(filename, JSON.stringify({ schema: 2, entries: [{ chat: "c@s.whatsapp.net", id: "fresh", body, at: 950 }] }));
  const wrongSchema = await createOutboundRetryStore(config);
  assert.equal(wrongSchema.get("c@s.whatsapp.net", "fresh"), undefined);
  assert.deepEqual(errors, ["invalid retry cache schema"]);

  errors.length = 0;
  await writeFile(filename, "x".repeat(41));
  const oversized = await createOutboundRetryStore({ ...config, maxBytes: 20 });
  assert.equal(oversized.get("c@s.whatsapp.net", "fresh"), undefined);
  assert.deepEqual(errors, ["retry cache exceeds limit"]);

  // A file written under a larger limit is trimmed oldest-first on load.
  await writeFile(filename, JSON.stringify({ schema: 1, entries: ["old", "mid", "new"].map((id) => (
    { chat: "c@s.whatsapp.net", id, body, at: 950 }
  )) }));
  const trimmed = await createOutboundRetryStore({ ...config, maxEntries: 2 });
  assert.deepEqual(["old", "mid", "new"].map((id) => trimmed.get("c@s.whatsapp.net", id)?.conversation),
    [undefined, "kept", "kept"]);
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
