import { createHmac, randomBytes } from "node:crypto";
const ACK_NAMES = ["PENDING", "SERVER_ACK", "DELIVERY_ACK", "READ", "PLAYED"];
const PRESENCE_STATES = new Set(["available", "unavailable", "composing", "paused", "recording"]);
const timestamp = (value) => {
  if (value == null) return null;
  const seconds = Number(value);
  return Number.isFinite(seconds) && seconds > 0 && seconds < 1e12 ? seconds * 1000 : null;
};

/** Ephemeral metadata only: never retain content, raw IDs, credentials or errors. */
export function createDeliveryDiagnostics({
  statuses, now = Date.now, maxMessages = 128, maxPresence = 128,
  ttlMs = 30 * 60 * 1000, aliases = (chat) => [chat],
} = {}) {
  if (!statuses || !["ERROR", ...ACK_NAMES].every(name => Number.isInteger(statuses[name]))) {
    throw new TypeError("SDK WebMessageInfo.Status is required");
  }
  const limit = (value, fallback, maximum) => Number.isFinite(value)
    ? Math.max(1, Math.min(Math.floor(value), maximum)) : fallback;
  maxMessages = limit(maxMessages, 128, 512);
  maxPresence = limit(maxPresence, 128, 512);
  ttlMs = limit(ttlMs, 30 * 60 * 1000, 60 * 60 * 1000);
  const messages = new Map();
  const presence = [];
  let secret = randomBytes(32);
  const hash = (kind, value) => createHmac("sha256", secret)
    .update(`${kind}:${value}`).digest("hex").slice(0, 20);
  const names = new Map(["ERROR", ...ACK_NAMES].map(name => [statuses[name], name]));
  function chats(chat) {
    if (typeof chat !== "string" || !chat || chat.length > 256) return [];
    let values;
    try { values = aliases(chat); } catch { values = []; }
    return [...new Set([chat, ...(Array.isArray(values) ? values : [])])]
      .filter(value => typeof value === "string" && value && value.length <= 256)
      .slice(0, 8).map(value => hash("chat", value));
  }
  function prune() {
    const cutoff = now() - ttlMs;
    for (const [key, value] of messages) if (value.sentAt < cutoff) messages.delete(key);
    while (messages.size > maxMessages) messages.delete(messages.keys().next().value);
    while (presence.length && presence[0].completedAt < cutoff) presence.shift();
    if (presence.length > maxPresence) presence.splice(0, presence.length - maxPresence);
  }
  function lookup(key) {
    prune();
    if (!key || key.fromMe === false || typeof key.id !== "string" || !key.id || key.id.length > 256) return null;
    const id = hash("message", key.id);
    const candidates = chats(key.remoteJid);
    // Message IDs are scoped to the chat; foreign or inbound events cannot
    // create a record or update another conversation with the same ID.
    for (const entry of messages.values()) {
      if (entry.messageHash === id && candidates.some(chat => entry.chatAliases.includes(chat))) return entry;
    }
    return null;
  }
  function acknowledge(entry, name, at) {
    if (name === "ERROR") { entry.sdkErrorAt = at; return; }
    const rank = ACK_NAMES.indexOf(name);
    if (rank >= ACK_NAMES.indexOf(entry.sdkStatus)) entry.sdkStatus = name;
    entry.updatedAt = at;
    if (name === "SERVER_ACK") entry.serverAckAt ??= at;
    if (name === "DELIVERY_ACK") entry.deliveryAckAt ??= at;
    if (name === "READ") entry.readAckAt ??= at;
    if (name === "PLAYED") entry.playedAckAt ??= at;
  }
  return {
    rememberSent(key) {
      prune();
      if (!key || key.fromMe === false || typeof key.id !== "string" || !key.id || key.id.length > 256) return false;
      const chatAliases = chats(key.remoteJid);
      if (!chatAliases.length) return false;
      const id = hash("message", key.id), index = `${chatAliases[0]}:${id}`;
      if (!lookup(key)) messages.set(index, {
        messageHash: id, chatHash: chatAliases[0], chatAliases,
        isGroup: key.remoteJid.endsWith("@g.us"), sentAt: now(), updatedAt: now(),
        sdkStatus: null, sdkErrorAt: null, serverAckAt: null,
        deliveryAckAt: null, readAckAt: null, playedAckAt: null, recipients: new Map(),
      });
      prune();
      return true;
    },
    messageUpdates(updates) {
      if (!Array.isArray(updates)) return;
      for (const item of updates) {
        const entry = lookup(item?.key), name = names.get(item?.update?.status);
        if (entry && name) acknowledge(entry, name, now());
      }
    },
    receiptUpdates(updates) {
      if (!Array.isArray(updates)) return;
      for (const item of updates) {
        const entry = lookup(item?.key), receipt = item?.receipt;
        if (!entry || typeof receipt?.userJid !== "string" || !receipt.userJid || receipt.userJid.length > 256) continue;
        const user = hash("recipient", receipt.userJid);
        if (!entry.recipients.has(user) && entry.recipients.size >= 64) continue;
        const old = entry.recipients.get(user) || { deliveryAt: null, readAt: null, playedAt: null };
        const next = { ...old };
        for (const [target, source] of [["deliveryAt", "receiptTimestamp"], ["readAt", "readTimestamp"], ["playedAt", "playedTimestamp"]]) {
          const at = timestamp(receipt[source]);
          if (at !== null) next[target] = Math.max(next[target] || 0, at);
        }
        if (!next.deliveryAt && !next.readAt && !next.playedAt) continue;
        entry.recipients.set(user, next);
        entry.updatedAt = now();
      }
    },
    recordPresence(chat, state, { startedAt, success, errorType = null } = {}) {
      prune();
      const chatHashes = chats(chat);
      if (!chatHashes.length || !PRESENCE_STATES.has(state)) return;
      presence.push({ chatHash: chatHashes[0], state,
        startedAt: Number.isFinite(startedAt) ? startedAt : now(), completedAt: now(),
        success: success === true,
        errorType: typeof errorType === "string" && /^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(errorType) ? errorType : null,
        evidenceScope: "local_socket_submit_only", recipientTypingUi: "unknown" });
      prune();
    },
    clear() {
      messages.clear();
      presence.length = 0;
      secret = randomBytes(32);
    },
    snapshot() {
      prune();
      return { schema: 1, capturedAt: now(), retention: { ttlMs, maxMessages, maxPresence, maxRecipientsPerMessage: 64 },
        messageEvidence: "Only successful local socket.sendMessage/relayMessage returns are tracked. Missing recipient ACK is unknown.",
        presenceEvidence: "Promise completion means local socket submission, not recipient typing UI or delivery acknowledgement.",
        messages: [...messages.values()].map(entry => {
          const receipts = [...entry.recipients.values()];
          const recipientPlayed = Boolean(entry.playedAckAt || receipts.some(r => r.playedAt));
          const recipientRead = Boolean(entry.readAckAt || receipts.some(r => r.readAt));
          const recipientDelivered = Boolean(entry.deliveryAckAt || receipts.some(r => r.deliveryAt));
          return { messageHash: entry.messageHash, chatHash: entry.chatHash, isGroup: entry.isGroup,
            sentAt: entry.sentAt, updatedAt: entry.updatedAt, localSend: "socket_send_returned", sdkStatus: entry.sdkStatus || "unknown",
            sdkErrorAt: entry.sdkErrorAt, serverAckAt: entry.serverAckAt, deliveryAckAt: entry.deliveryAckAt,
            readAckAt: entry.readAckAt, playedAckAt: entry.playedAckAt,
            recipientStatus: recipientPlayed ? "played" : recipientRead ? "read" : recipientDelivered ? "delivered" : "unknown",
            recipientCounts: { delivery: receipts.filter(r => r.deliveryAt).length,
              read: receipts.filter(r => r.readAt).length, played: receipts.filter(r => r.playedAt).length },
            groupReceiptScope: entry.isGroup ? "observed recipients only; not all group members" : null };
        }), presence: presence.map(entry => ({ ...entry })) };
    },
  };
}

export function observeDeliveryEvents(socket, journal, isCurrent = () => true) {
  const updates = value => { if (isCurrent()) journal.messageUpdates(value); };
  const receipts = value => { if (isCurrent()) journal.receiptUpdates(value); };
  socket.ev.on("messages.update", updates);
  socket.ev.on("message-receipt.update", receipts);
  return () => {
    socket.ev.off("messages.update", updates);
    socket.ev.off("message-receipt.update", receipts);
  };
}

export async function submitObservedPresence(socket, journal, state, chat, isCurrent = () => true) {
  const startedAt = Date.now();
  try {
    if (state === "available" || state === "unavailable") await socket.sendPresenceUpdate(state);
    else await socket.sendPresenceUpdate(state, chat);
    if (isCurrent()) journal.recordPresence(chat, state, { startedAt, success: true });
  } catch (error) {
    if (isCurrent()) journal.recordPresence(chat, state, { startedAt, success: false, errorType: error?.name });
    throw error;
  }
}
