// Behaviour of the real Gateway process. Only the remote WhatsApp socket is
// fake (tests/gateway-fixtures/baileys.mjs); the test drives it over IPC.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const token = "synthetic-behaviour-test-only";
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const GROUP = "123456789-12345@g.us";

async function startGateway(t, env = {}) {
  const dir = await mkdtemp(path.join(os.tmpdir(), "wa-behaviour-"));
  const child = spawn(process.execPath, [
    "--import", pathToFileURL(path.join(root, "tests/gateway-fixtures/register.mjs")).href,
    path.join(root, "gateway/whatsapp-gateway.mjs"),
  ], {
    cwd: root,
    env: { ...process.env, WA_GATEWAY_HOST: "127.0.0.1", WA_GATEWAY_PORT: "0", WA_GATEWAY_TOKEN: token,
      WA_DATA_DIR: dir, WA_AUTH_DIR: path.join(dir, "auth"), WA_TEMP_DIR: dir, WA_MEDIA_ALLOWED_ROOTS: dir,
      WA_LOG_LEVEL: "info", WA_TEST_CONTROL: "ipc", WA_TEST_SEND_LOG: path.join(dir, "sent.jsonl"), ...env },
    stdio: ["ignore", "pipe", "pipe", "ipc"],
  });
  let output = "";
  let pending = "";
  let port = null;
  child.stdout.on("data", (data) => {
    output += data;
    pending += data;
    const lines = pending.split("\n");
    pending = lines.pop();
    for (const line of lines) {
      try { const item = JSON.parse(line); if (item.msg === "WhatsApp Gateway listening") port = item.port; } catch {}
    }
  });
  child.stderr.on("data", (data) => { output += data; });
  const exited = new Promise((resolve) => child.once("exit", (code) => resolve(code)));
  const streams = [];
  t.after(async () => {
    // Stop through the authenticated route the Python side uses.
    if (child.exitCode === null) await request("/shutdown", { method: "POST" }).catch(() => child.kill());
    let timer;
    await Promise.race([exited, new Promise((resolve) => {
      timer = setTimeout(() => { child.kill("SIGKILL"); resolve(); }, 3000);
    })]);
    clearTimeout(timer);
    for (const stream of streams) stream.abort();
    await rm(dir, { recursive: true, force: true });
  });

  const request = (route, options = {}) => fetch(`http://127.0.0.1:${port}${route}`, {
    ...options, signal: options.signal ?? AbortSignal.timeout(3000),
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", ...options.headers },
  });
  const post = (route, body) => request(route, { method: "POST", body: JSON.stringify(body) });

  let controlId = 0;
  function control(command) {
    const id = ++controlId;
    return new Promise((resolve, reject) => {
      const onMessage = (reply) => {
        if (reply?.id !== id) return;
        child.off("message", onMessage);
        if (reply.ok) resolve(reply.result); else reject(new Error("fixture has no socket yet"));
      };
      child.on("message", onMessage);
      child.send({ ...command, id });
    });
  }

  // Collects every SSE event of one /events connection.
  async function openEvents() {
    const abort = new AbortController();
    streams.push(abort);
    const response = await request("/events", { signal: abort.signal });
    const events = [];
    if (response.status === 200) {
      (async () => {
        const decoder = new TextDecoder();
        let buffer = "";
        try {
          for await (const chunk of response.body) {
            buffer += decoder.decode(chunk, { stream: true });
            let end;
            while ((end = buffer.indexOf("\n\n")) >= 0) {
              const frame = buffer.slice(0, end);
              buffer = buffer.slice(end + 2);
              if (frame.startsWith("data: ")) events.push(JSON.parse(frame.slice(6)));
            }
          }
        } catch {}
      })();
    }
    return { response, events };
  }

  async function until(read, description) {
    for (let i = 0; i < 200; i += 1) {
      if (child.exitCode !== null) throw new Error(`Gateway exited: ${output}`);
      const value = await read();
      if (value) return value;
      await pause(25);
    }
    throw new Error(`timed out waiting for ${description}: ${output}`);
  }

  await until(async () => {
    if (port === null) return false;
    try { return (await (await request("/health")).json()).ready; } catch { return false; }
  }, "a ready Gateway");
  return { child, dir, exited, request, post, control, openEvents, until, output: () => output };
}

function groupMessage(id, text, participant = "15550002@s.whatsapp.net") {
  return {
    type: "notify",
    messages: [{
      key: { remoteJid: GROUP, id, participant, fromMe: false },
      message: { conversation: text },
      pushName: "Fixture Sender",
      messageTimestamp: Math.floor(Date.now() / 1000),
    }],
  };
}

function directMessage(id, text, from = "15559876543@s.whatsapp.net") {
  return {
    type: "notify",
    messages: [{
      key: { remoteJid: from, id, fromMe: false },
      message: { conversation: text },
      pushName: "Stranger",
      messageTimestamp: 1_700_000_000,
    }],
  };
}

test("inbound events wait for policy, carry group metadata and refresh it after participant changes", { timeout: 20000 }, async (t) => {
  const gateway = await startGateway(t);
  const { events } = await gateway.openEvents();
  const message = (id) => gateway.until(() => events.find((e) => e.type === "message" && e.messageId === id), id);

  await gateway.control({ op: "group", metadata: {
    subject: "Fixture Group", owner: "15550001@s.whatsapp.net",
    participants: [
      { id: "15550001@s.whatsapp.net", admin: "superadmin" },
      { id: "15550003@s.whatsapp.net", admin: "admin" },
      { id: "15550002@s.whatsapp.net", admin: null },
    ],
  } });
  // Before /config the Gateway has no policy, so it must drop inbound traffic
  // without even reporting it as rejected.
  await gateway.control({ op: "emit", event: "messages.upsert", payload: directMessage("BEFORE-POLICY", "early") });
  await gateway.until(() => gateway.output().includes("dropping inbound message until policy is loaded"), "drop log");
  assert.equal((await gateway.post("/config", { dmPolicy: "open", groupPolicy: "open", markOnline: false })).status, 200);

  await gateway.control({ op: "emit", event: "messages.upsert", payload: groupMessage("M1", "hello") });
  const first = await message("M1");
  assert.equal(first.groupName, "Fixture Group");
  assert.equal(first.group_name, "Fixture Group");
  assert.equal(first.groupOwner, "15550001");
  assert.deepEqual(first.groupAdmins.sort(), ["15550001", "15550003"]);
  assert.equal(first.senderRole, "member");
  assert.equal(first.text, "hello");

  // Within the cache lifetime a renamed group is not fetched again ...
  await gateway.control({ op: "group", metadata: {
    subject: "Renamed Group", owner: "15550001@s.whatsapp.net",
    participants: [
      { id: "15550001@s.whatsapp.net", admin: "superadmin" },
      { id: "15550002@s.whatsapp.net", admin: "admin" },
    ],
  } });
  await gateway.control({ op: "emit", event: "messages.upsert", payload: groupMessage("M2", "again") });
  assert.equal((await message("M2")).groupName, "Fixture Group");

  // ... but a participant change invalidates the cached permission snapshot.
  await gateway.control({ op: "emit", event: "group-participants.update", payload: {
    id: GROUP, action: "promote", participants: [{ id: "15550002@s.whatsapp.net" }],
  } });
  await gateway.control({ op: "emit", event: "messages.upsert", payload: groupMessage("M3", "promoted") });
  const third = await message("M3");
  assert.equal(third.groupName, "Renamed Group");
  assert.equal(third.senderRole, "admin");
  assert.deepEqual(third.groupAdmins.sort(), ["15550001", "15550002"]);
  assert.equal(events.some((e) => e.messageId === "BEFORE-POLICY"), false);

  // A partial update renames the group but cannot replace the cached
  // permission snapshot; member tags stay with the sender until they leave.
  await gateway.control({ op: "emit", event: "groups.update", payload: [{
    id: GROUP, subject: "Live Rename", participants: [{ id: "15550009@s.whatsapp.net", admin: "superadmin" }],
  }] });
  await gateway.control({ op: "emit", event: "group.member-tag.update", payload: {
    groupId: GROUP, label: "VIP", participant: "15550002@s.whatsapp.net", messageTimestamp: Math.floor(Date.now() / 1000),
  } });
  await gateway.control({ op: "emit", event: "messages.upsert", payload: groupMessage("M4", "tagged") });
  const fourth = await message("M4");
  assert.equal(fourth.groupName, "Live Rename");
  assert.deepEqual(fourth.groupAdmins.sort(), ["15550001", "15550002"]);
  assert.equal(fourth.senderMemberTag, "VIP");

  // Outbound numeric mentions are rendered with the participant's display name.
  assert.equal((await gateway.post("/send/text", {
    to: GROUP, text: "@15550002 hi", mentions: ["15550002@s.whatsapp.net"],
  })).status, 200);
  const sends = (await readFile(path.join(gateway.dir, "sent.jsonl"), "utf8")).trim().split("\n").map(JSON.parse);
  assert.equal(sends.at(-1).payload.text, "@Fixture Sender hi");
  assert.deepEqual(sends.at(-1).payload.mentions, ["15550002@s.whatsapp.net"]);

  // Group info reports the owner separately from admins, with names and tags.
  await gateway.control({ op: "group", metadata: {
    subject: "Info Group", owner: "15550003@s.whatsapp.net",
    participants: [
      { id: "15550001@s.whatsapp.net", admin: "superadmin" },
      { id: "15550002@s.whatsapp.net", admin: "admin" },
      { id: "15550003@s.whatsapp.net", admin: "admin" },
      { id: "15550004@s.whatsapp.net", admin: null },
    ],
  } });
  const info = await (await gateway.post("/group/info", { groupJid: GROUP })).json();
  assert.equal(info.subject, "Info Group");
  assert.equal(info.owner, "15550003");
  assert.deepEqual(info.admins, ["15550002"]);
  assert.deepEqual(info.adminIdentities.map((identity) => identity.pnJid || identity.jid), ["15550002@s.whatsapp.net"]);
  const member = (id) => info.participants.find((participant) => participant.userId === id);
  assert.deepEqual([member("15550001").role, member("15550002").role, member("15550004").role], ["owner", "admin", "member"]);
  assert.equal(member("15550002").name, "Fixture Sender");
  assert.equal(member("15550002").memberTag, "VIP");
  assert.equal(member("15550004").memberTag, "");

  await gateway.control({ op: "emit", event: "group-participants.update", payload: {
    id: GROUP, action: "remove", participants: [{ id: "15550002@s.whatsapp.net" }],
  } });
  await gateway.control({ op: "emit", event: "messages.upsert", payload: groupMessage("M5", "back again") });
  assert.equal((await message("M5")).senderMemberTag, "");
});

test("buttons go out as quick replies and every reply shape reaches AstrBot", { timeout: 20000 }, async (t) => {
  const gateway = await startGateway(t);
  const { events } = await gateway.openEvents();
  assert.equal((await gateway.post("/config", { dmPolicy: "open", groupPolicy: "disabled", markOnline: false })).status, 200);
  assert.equal((await gateway.post("/send/buttons", {
    to: "15550001@s.whatsapp.net", text: "Pick", footer: "", buttons: [{ id: "y", text: "Yes" }, { label: "No" }],
  })).status, 200);
  const [line] = (await readFile(path.join(gateway.dir, "sent.jsonl"), "utf8")).trim().split("\n");
  assert.deepEqual(JSON.parse(line).payload, { replyButtons: {
    body: "Pick", buttons: [{ id: "y", text: "Yes" }, { id: "btn_1", text: "No" }] } });

  const params = JSON.stringify({ id: "y", display_text: "Yes" });
  const shapes = {
    LEGACY: { buttonsResponseMessage: { selectedButtonId: "y", selectedDisplayText: "Yes" } },
    TEMPLATE: { templateButtonReplyMessage: { selectedId: "y", selectedDisplayText: "Yes" } },
    FLOW: { interactiveResponseMessage: { nativeFlowResponseMessage: { name: "quick_reply", paramsJson: params } } },
  };
  for (const [id, message] of Object.entries(shapes)) {
    const payload = directMessage(id, "");
    payload.messages[0].message = message;
    await gateway.control({ op: "emit", event: "messages.upsert", payload });
    const event = await gateway.until(() => events.find((e) => e.messageId === id), id);
    assert.equal(event.text, "Yes", id);
    assert.deepEqual(event.extras?.buttonResponse, { selectedButtonId: "y", selectedDisplayText: "Yes" }, id);
  }

  // A retry lookup finds a cached message only under the side that sent it.
  const key = { remoteJid: "15559876543@s.whatsapp.net", id: "LEGACY" };
  assert.ok(await gateway.control({ op: "lookup", key: { ...key, fromMe: false } }));
  assert.equal(await gateway.control({ op: "lookup", key: { ...key, fromMe: true } }), null);
  const own = { remoteJid: "15550001@s.whatsapp.net", id: "fixture-send" };
  assert.ok(await gateway.control({ op: "lookup", key: { ...own, fromMe: true } }));
  assert.equal(await gateway.control({ op: "lookup", key: { ...own, fromMe: false } }), null);

  // The quote survives even when the quoted message is no longer cached.
  assert.equal((await gateway.post("/send/buttons", { to: own.remoteJid, text: "Pick", buttons: [{ id: "y", text: "Yes" }],
    quotedMessageId: "GONE", quotedParticipant: key.remoteJid })).status, 200);
  const last = (await readFile(path.join(gateway.dir, "sent.jsonl"), "utf8")).trim().split("\n").at(-1);
  assert.deepEqual(JSON.parse(last).payload.contextInfo, { stanzaId: "GONE", participant: key.remoteJid });
});

test("rejected direct messages reach SSE clients without sender or text", { timeout: 20000 }, async (t) => {
  const gateway = await startGateway(t);
  const { events } = await gateway.openEvents();
  assert.equal((await gateway.post("/config", {
    dmPolicy: "allowlist", allowFrom: ["+85291234567"], groupPolicy: "disabled", markOnline: false,
  })).status, 200);
  await gateway.control({ op: "emit", event: "messages.upsert", payload: directMessage("DM-REJECT", "secret body") });
  const rejected = await gateway.until(() => events.find((e) => e.type === "rejected"), "rejected event");
  assert.deepEqual(Object.keys(rejected).sort(), ["messageId", "reason", "timestamp", "type"]);
  assert.equal(rejected.messageId, "DM-REJECT");
  assert.doesNotMatch(JSON.stringify(events), /15559876543|secret body|Stranger/);
});

test("a short disconnect delays replies and keeps the messages that arrived meanwhile", { timeout: 30000 }, async (t) => {
  const gateway = await startGateway(t);
  const { events } = await gateway.openEvents();
  assert.equal((await gateway.post("/config", { dmPolicy: "open", groupPolicy: "disabled", markOnline: false })).status, 200);
  const sent = async () => (await readFile(path.join(gateway.dir, "sent.jsonl"), "utf8").catch(() => ""))
    .trim().split("\n").filter(Boolean).map((line) => JSON.parse(line).payload.text);
  const seconds = () => Math.floor(Date.now() / 1000);
  const offline = (id, messageTimestamp, fromMe = false, type = "append") => {
    const payload = directMessage(id, id);
    payload.type = type;
    Object.assign(payload.messages[0], { messageTimestamp });
    payload.messages[0].key.fromMe = fromMe;
    return gateway.control({ op: "emit", event: "messages.upsert", payload });
  };
  await offline("BEFORE-GAP", seconds());
  await gateway.control({ op: "emit", event: "connection.update", payload: {
    connection: "close", lastDisconnect: { error: { message: "Connection Terminated", output: { statusCode: 428 } } } } });

  const send = (text, signal = AbortSignal.timeout(20000)) => gateway.request("/send/text", {
    method: "POST", body: JSON.stringify({ to: "15550001@s.whatsapp.net", text }), signal });
  const waiting = send("waited");
  await assert.rejects(send("abandoned", AbortSignal.timeout(300)));
  assert.deepEqual(await sent(), []);
  assert.equal((await waiting).status, 200);
  assert.deepEqual(await sent(), ["waited"]);

  await offline("DURING-GAP", seconds());
  await offline("OLD-HISTORY", seconds() - 3600);
  await offline("OWN-ECHO", seconds(), true);
  await offline("PREPENDED", seconds(), false, "prepend");
  await gateway.control({ op: "emit", event: "messages.upsert", payload: directMessage("LIVE", "LIVE") });
  await gateway.until(() => events.some((e) => e.messageId === "LIVE"), "the live message");
  assert.deepEqual(events.map((e) => e.messageId).filter(Boolean), ["DURING-GAP", "LIVE"]);

  assert.match(gateway.output(), /"reason":"Connection Terminated"/);
  assert.match(gateway.output(), /"downtimeMs":\d+,"msg":"WhatsApp connection restored"/);
  assert.doesNotMatch(gateway.output(), /15559876543/);
});

test("without a linked session a reply fails at once, and a long outage ends the wait", { timeout: 30000 }, async (t) => {
  const gateway = await startGateway(t, { WA_RECONNECT_WAIT_MS: "300" });
  const close = (statusCode) => gateway.control({ op: "emit", event: "connection.update", payload: {
    connection: "close", lastDisconnect: { error: { message: "closed", output: { statusCode } } } } });
  const send = async () => {
    const started = Date.now();
    const response = await gateway.post("/send/text", { to: "15550001@s.whatsapp.net", text: "x" });
    return { status: response.status, error: (await response.json()).error, ms: Date.now() - started };
  };
  await close(428);
  const outage = await send();
  assert.equal(outage.status, 503);
  assert.match(outage.error, /reconnecting/);
  assert.ok(outage.ms >= 250, `waited ${outage.ms} ms`);
  for (const [route, body] of [["/send/reaction", { to: "x", messageId: "y" }], ["/group/info", { groupJid: GROUP }]]) {
    const started = Date.now();
    assert.equal((await gateway.post(route, body)).status, 503, route);
    assert.ok(Date.now() - started < 250, `${route} waited`);
  }
  await gateway.until(async () => (await (await gateway.request("/health")).json()).ready, "the reconnect");
  // Logged out while already reconnecting: no reconnect will follow.
  await gateway.control({ op: "hold" });
  await close(428);
  assert.match((await send()).error, /reconnecting/);
  await gateway.until(async () => {
    await close(401); // Ignored until the next socket exists.
    return /not connected/.test((await send()).error);
  }, "the logout");
  const loggedOut = await send();
  assert.equal(loggedOut.status, 503);
  assert.match(loggedOut.error, /not connected/);
  assert.ok(loggedOut.ms < 250, `waited ${loggedOut.ms} ms`);
});

test("event stream clients are capped, media keeps native previews and shutdown flushes unsaved credentials", { timeout: 20000 }, async (t) => {
  const gateway = await startGateway(t, { WA_MAX_SSE_CLIENTS: "1" });
  const first = await gateway.openEvents();
  assert.equal(first.response.status, 200);
  const second = await gateway.openEvents();
  assert.equal(second.response.status, 503);
  assert.match((await second.response.json()).error, /too many event stream clients/);

  // Media payloads leave jpegThumbnail unset so Baileys builds the native preview.
  assert.equal((await gateway.post("/config", { dmPolicy: "open", groupPolicy: "disabled", markOnline: false })).status, 200);
  const clip = path.join(gateway.dir, "clip.mp4");
  await writeFile(clip, Buffer.alloc(64));
  const sentMedia = await gateway.post("/send/media", { to: "15550001@s.whatsapp.net", type: "video", pathOrUrl: clip, caption: "clip" });
  assert.equal(sentMedia.status, 200, await sentMedia.text());
  const [sentVideo] = (await readFile(path.join(gateway.dir, "sent.jsonl"), "utf8")).trim().split("\n").map(JSON.parse);
  assert.equal(sentVideo.payload.caption, "clip");
  assert.ok(sentVideo.payload.video, JSON.stringify(sentVideo.payload));
  assert.equal("jpegThumbnail" in sentVideo.payload, false);

  // Disappearing-message timers follow chats.update, and turning one off removes it.
  assert.equal((await gateway.post("/config", { applyEphemeral: true })).status, 200);
  const chat = "15550001@s.whatsapp.net";
  const sendAfter = async (update, text) => {
    await gateway.control({ op: "emit", event: "chats.update", payload: [{ id: chat, ...update }] });
    assert.equal((await gateway.post("/send/text", { to: chat, text })).status, 200);
    const sends = (await readFile(path.join(gateway.dir, "sent.jsonl"), "utf8")).trim().split("\n").map(JSON.parse);
    return sends.find((entry) => entry.payload.text === text).options?.ephemeralExpiration;
  };
  assert.equal(await sendAfter({ ephemeralExpiration: 86400 }, "timer on"), 86400);
  assert.equal(await sendAfter({ unreadCount: 1 }, "unrelated update"), 86400);
  assert.equal(await sendAfter({ ephemeralExpiration: 0 }, "timer off"), undefined);
  assert.equal(await sendAfter({ ephemeralExpiration: 604800 }, "timer again"), 604800);
  assert.equal(await sendAfter({ ephemeralExpiration: null }, "timer cleared"), undefined);

  // A credential change that Baileys never announced with creds.update.
  await gateway.control({ op: "creds", creds: { fixtureUnsavedMarker: "flushed-on-shutdown" } });
  assert.equal((await gateway.request("/shutdown", { method: "POST" })).status, 202);
  assert.equal(await gateway.exited, 0, gateway.output());
  const authRoot = path.join(gateway.dir, "auth");
  const credsFiles = (await readdir(authRoot, { recursive: true })).filter((name) => name.endsWith("creds.json"));
  assert.equal(credsFiles.length, 1, gateway.output());
  const creds = JSON.parse(await readFile(path.join(authRoot, credsFiles[0]), "utf8"));
  assert.equal(creds.fixtureUnsavedMarker, "flushed-on-shutdown");
});
