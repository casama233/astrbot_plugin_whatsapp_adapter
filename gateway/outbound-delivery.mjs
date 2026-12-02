import { mkdir, readFile, rename, stat, writeFile } from "node:fs/promises";
import path from "node:path";

// Only our outgoing protobuf payloads are retained. Keep the file inside the
// active auth session so separate accounts never share retry plaintext.
export async function createOutboundRetryStore({
  filename, encode, decode, now = Date.now, maxEntries = 1000,
  maxAgeMs = 48 * 60 * 60 * 1000, maxBytes = 8 * 1024 * 1024,
  onError = () => {},
}) {
  const entries = new Map();
  let writes = Promise.resolve();
  const keyOf = (chat, id) => `${chat}:${id}`;
  function prune() {
    const cutoff = now() - maxAgeMs;
    let bytes = 0;
    for (const [key, entry] of entries) {
      if (entry.at < cutoff) entries.delete(key);
      else bytes += entry.body.length;
    }
    while (entries.size > maxEntries || bytes > maxBytes) {
      const key = entries.keys().next().value;
      const entry = entries.get(key);
      bytes -= entry.body.length;
      entries.delete(key);
    }
  }
  try {
    if ((await stat(filename)).size > maxBytes * 2) throw new Error("retry cache exceeds limit");
    const saved = JSON.parse(await readFile(filename, "utf8"));
    if (saved.schema !== 1 || !Array.isArray(saved.entries)) throw new Error("invalid retry cache schema");
    for (const entry of saved.entries) {
      if (typeof entry?.chat !== "string" || typeof entry.id !== "string" ||
          typeof entry.body !== "string" || !Number.isFinite(entry.at) || !entry.chat || !entry.id) continue;
      entries.set(keyOf(entry.chat, entry.id), entry);
    }
    prune();
  } catch (error) {
    if (error.code !== "ENOENT") onError(error);
  }
  return {
    get(chat, id) {
      const key = keyOf(chat, id);
      const entry = entries.get(key);
      if (!entry) return undefined;
      if (entry.at < now() - maxAgeMs) {
        entries.delete(key);
        return undefined;
      }
      try { return decode(Buffer.from(entry.body, "base64")); }
      catch (error) { entries.delete(key); onError(error); return undefined; }
    },
    async remember(item) {
      const chat = item?.key?.remoteJid;
      const id = item?.key?.id;
      if (!chat || !id || !item.message || item.key.fromMe === false) return false;
      const body = Buffer.from(encode(item.message)).toString("base64");
      if (body.length > maxBytes) return false;
      const key = keyOf(chat, id);
      entries.delete(key);
      entries.set(key, { chat, id, at: now(), body });
      prune();
      // Serial, atomic writes prevent concurrent group/DM sends from replacing
      // a newer snapshot with an older one. Never reject an already-sent reply.
      const save = writes.catch(() => {}).then(async () => {
        await mkdir(path.dirname(filename), { recursive: true, mode: 0o700 });
        const temporary = `${filename}.tmp`;
        await writeFile(temporary, JSON.stringify({ schema: 1, entries: [...entries.values()] }), { mode: 0o600 });
        await rename(temporary, filename);
      });
      writes = save;
      try { await save; } catch (error) { onError(error); }
      return true;
    },
    flush() {
      return writes.catch(() => {});
    },
  };
}

export function outgoingRetryMessage(store, key, aliases = (chat) => [chat]) {
  if (!key?.remoteJid || !key?.id) return undefined;
  for (const chat of aliases(key.remoteJid)) {
    const message = store.get(chat, key.id);
    if (message) return message;
  }
  // Baileys expects undefined on a miss, never an empty fabricated message.
  return undefined;
}

export function installReliableOutbound(socket, store, { onError = () => {}, onSent = () => {} } = {}) {
  const send = socket.sendMessage.bind(socket);
  socket.sendMessage = async (jid, content, options = {}) => {
    const result = await send(jid, content, options);
    // A receipt may arrive while the retry payload is being saved.
    try { onSent(result?.key); } catch { /* The socket has already sent the reply. */ }
    try {
      await store.remember(result);
      const edited = result?.message?.protocolMessage?.editedMessage;
      if (content?.edit && edited) {
        await store.remember({ key: content.edit, message: edited });
      }
    } catch (error) { onError(error); }
    return result;
  };
}
