import assert from "node:assert/strict";
import test from "node:test";

import {
  allowedByIdentityList,
  normalizeAllowlistIdentity,
  normalizeGroupAllowlistValue,
  resolveAllowlistPnToLid,
} from "./allowlist-identity.mjs";
import { RuntimeIdentityRegistry } from "./runtime-identity.mjs";

test("allowlist normalization accepts only strict bare phone numbers", () => {
  assert.equal(normalizeAllowlistIdentity("+123"), "123@s.whatsapp.net");
  assert.equal(normalizeAllowlistIdentity("123"), "123@s.whatsapp.net");
  assert.equal(normalizeAllowlistIdentity("abc123"), "abc123");
  assert.equal(normalizeAllowlistIdentity("123-456"), "123-456");
  assert.equal(
    normalizeAllowlistIdentity("abc123@s.whatsapp.net"),
    "abc123@s.whatsapp.net",
  );
});

test("allowlist keeps PN and LID separate until an explicit mapping exists", () => {
  const identities = new RuntimeIdentityRegistry();
  assert.equal(allowedByIdentityList("123@lid", ["123"], identities), false);
  assert.equal(allowedByIdentityList("123@hosted.lid", ["123@lid"], identities), true);

  identities.rememberMapping("123@lid", "456@s.whatsapp.net");
  assert.equal(allowedByIdentityList("123@hosted.lid", ["+456"], identities), true);
});

test("group allowlist accepts modern and legacy hyphenated group ids", () => {
  assert.equal(normalizeGroupAllowlistValue("120363001"), "120363001@g.us");
  assert.equal(normalizeGroupAllowlistValue("120363001@g.us"), "120363001@g.us");
  assert.equal(normalizeGroupAllowlistValue("123456789-123345"), "123456789-123345@g.us");
  assert.equal(
    normalizeGroupAllowlistValue("123456789-123345@g.us"),
    "123456789-123345@g.us",
  );
  assert.equal(normalizeGroupAllowlistValue("---"), "---");
  assert.equal(normalizeGroupAllowlistValue("12-34-56"), "12-34-56");
});

test("hosted allowlist prewarming preserves hosted PN and LID domains", async () => {
  const calls = [];
  const socket = {
    async onWhatsApp(value) {
      calls.push(["onWhatsApp", value]);
      return [{ exists: true, jid: `${value}@s.whatsapp.net` }];
    },
    signalRepository: {
      lidMapping: {
        async getLIDForPN(value) {
          calls.push(["getLIDForPN", value]);
          return value.endsWith("@hosted") ? "456:99@hosted.lid" : "789:4@lid";
        },
      },
    },
  };

  assert.deepEqual(
    await resolveAllowlistPnToLid("123:7@hosted", socket),
    { lidJid: "456@hosted.lid", pnJid: "123@hosted" },
  );
  assert.deepEqual(calls, [["getLIDForPN", "123@hosted"]]);

  calls.length = 0;
  assert.deepEqual(
    await resolveAllowlistPnToLid("321@s.whatsapp.net", socket),
    { lidJid: "789@lid", pnJid: "321@s.whatsapp.net" },
  );
  assert.deepEqual(calls, [
    ["onWhatsApp", "321"],
    ["getLIDForPN", "321@s.whatsapp.net"],
  ]);
});

test("allowlist LID prewarming rejects malformed PN and LID transports", async () => {
  let called = false;
  const socket = {
    signalRepository: {
      lidMapping: {
        async getLIDForPN() {
          called = true;
          return "456:device@lid";
        },
      },
    },
  };
  assert.equal(
    await resolveAllowlistPnToLid("abc123@hosted", socket),
    null,
  );
  assert.equal(called, false);
  assert.equal(
    await resolveAllowlistPnToLid("123@hosted", socket),
    null,
  );
});

test("a wildcard allowlist entry admits every sender, an empty list admits none", () => {
  const identities = new RuntimeIdentityRegistry();
  for (const sender of ["85291234567@s.whatsapp.net", "123@lid", "+1555", "anything"]) {
    assert.equal(allowedByIdentityList(sender, ["*"], identities), true, sender);
    assert.equal(allowedByIdentityList(sender, [" * "], identities), true, sender);
    assert.equal(allowedByIdentityList(sender, ["+85200000000", "*"]), true, sender);
    assert.equal(allowedByIdentityList(sender, [], identities), false, sender);
    assert.equal(allowedByIdentityList(sender, undefined, identities), false, sender);
  }
  assert.equal(normalizeAllowlistIdentity(" * "), "*");
  assert.equal(normalizeAllowlistIdentity(""), "");
  assert.equal(normalizeGroupAllowlistValue(" * "), "*");
});

test("international phone entries match the sender's PN JID with or without a plus", () => {
  assert.equal(normalizeAllowlistIdentity("+85291234567"), "85291234567@s.whatsapp.net");
  assert.equal(normalizeAllowlistIdentity("  85291234567  "), "85291234567@s.whatsapp.net");
  assert.equal(normalizeAllowlistIdentity("85291234567:12@s.whatsapp.net"), "85291234567@s.whatsapp.net");
  assert.equal(normalizeAllowlistIdentity("+852 9123 4567"), "+852 9123 4567");
  // Without a registry the comparison is plain equality after normalization.
  assert.equal(allowedByIdentityList("+85291234567", ["85291234567@s.whatsapp.net"]), true);
  assert.equal(allowedByIdentityList("85291234567@s.whatsapp.net", ["+85291234567"]), true);
  assert.equal(allowedByIdentityList("85291234568@s.whatsapp.net", ["+85291234567"]), false);
});

test("LID prewarming survives lookup failures and reports each failing stage", async () => {
  const errors = [];
  const onError = (error, stage, pnJid) => errors.push([error.message, stage, pnJid]);
  const failingLookup = {
    async onWhatsApp() { throw new Error("offline"); },
    signalRepository: { lidMapping: { async getLIDForPN(value) { return value === "321@s.whatsapp.net" ? "654@lid" : null; } } },
  };
  assert.deepEqual(
    await resolveAllowlistPnToLid("321@s.whatsapp.net", failingLookup, onError),
    { lidJid: "654@lid", pnJid: "321@s.whatsapp.net" },
  );
  assert.deepEqual(errors, [["offline", "onWhatsApp", "321@s.whatsapp.net"]]);

  errors.length = 0;
  const failingMapping = {
    async onWhatsApp() { return [{ exists: false, jid: "999@s.whatsapp.net" }]; },
    signalRepository: { lidMapping: { async getLIDForPN() { throw new Error("store closed"); } } },
  };
  assert.equal(await resolveAllowlistPnToLid("321@s.whatsapp.net", failingMapping, onError), null);
  assert.deepEqual(errors, [["store closed", "lidMapping.getLIDForPN", "321@s.whatsapp.net"]]);

  // onWhatsApp may canonicalize the PN; only an existing, numeric PN is adopted.
  const canonical = {
    async onWhatsApp() {
      return [{ exists: false, jid: "111@s.whatsapp.net" }, { exists: true, jid: "222:3@s.whatsapp.net" }];
    },
    signalRepository: { lidMapping: { async getLIDForPN(value) { return value === "222@s.whatsapp.net" ? "777@lid" : null; } } },
  };
  assert.deepEqual(
    await resolveAllowlistPnToLid("321@s.whatsapp.net", canonical),
    { lidJid: "777@lid", pnJid: "222@s.whatsapp.net" },
  );
  assert.equal(await resolveAllowlistPnToLid("321@s.whatsapp.net", null), null);
});
