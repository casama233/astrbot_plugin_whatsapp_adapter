import assert from "node:assert/strict";
import test from "node:test";
import { createLinkGap } from "./link-gap.mjs";

test("only messages of a recent gap count as missed", () => {
  let clock = 1_000_000_000;
  const gap = createLinkGap({ now: () => clock });
  const at = (offsetMs) => (clock + offsetMs) / 1000;

  gap.lost();
  assert.equal(gap.expectsReconnect(), false, "a session that never opened does not reconnect");
  assert.equal(gap.missed(at(0)), false);

  assert.equal(gap.opened(), null);
  assert.equal(gap.missed(at(0)), false);
  gap.lost();
  clock += 5_000;
  gap.lost(); // A repeated close keeps the first time.
  assert.equal(gap.expectsReconnect(), true);
  assert.equal(gap.missed(at(-60_000)), true, "a dead link is noticed late");
  assert.equal(gap.missed(at(-120_000)), false);
  assert.equal(gap.missed(at(30_000)), true, "clocks differ a little");
  assert.equal(gap.missed(at(90_000)), false);
  assert.equal(gap.missed(undefined), false);
  assert.equal(gap.opened(), 5_000);
  assert.equal(gap.expectsReconnect(), false);
  assert.equal(gap.missed(at(-5_000)), true);
  clock += 121_000;
  assert.equal(gap.missed(at(-125_000)), false, "the catch-up window is over");

  gap.lost();
  clock += 3_600_000;
  assert.equal(gap.missed(at(-400_000)), false, "a long outage does not replay old chat");
  assert.equal(gap.missed(at(-200_000)), true);
  gap.forget();
  assert.equal(gap.expectsReconnect(), false);
  assert.equal(gap.missed(at(0)), false);
});
