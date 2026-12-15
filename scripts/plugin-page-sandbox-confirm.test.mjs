import assert from "node:assert/strict";
import test from "node:test";

import { createTwoStepGate } from "../pages/whatsapp-login/two-step-action.js";

test("two-step gate requires a second activation inside the confirmation window", () => {
  let now = 1_000;
  const gate = createTwoStepGate({ windowMs: 10_000, now: () => now });

  assert.equal(gate.activate(), "armed");
  assert.equal(gate.isArmed(), true);
  assert.equal(gate.remainingMs(), 10_000);

  now += 2_000;
  assert.equal(gate.activate(), "confirmed");
  assert.equal(gate.isArmed(), false);
});

test("expired confirmation cannot execute an action", () => {
  let now = 5_000;
  const gate = createTwoStepGate({ windowMs: 10_000, now: () => now });

  assert.equal(gate.activate(), "armed");
  now += 10_001;
  assert.equal(gate.activate(), "armed");
  assert.equal(gate.isArmed(), true);
});

test("disarm invalidates a pending destructive action", () => {
  let now = 100;
  const gate = createTwoStepGate({ now: () => now });
  assert.equal(gate.activate(), "armed");
  gate.disarm();
  now += 1;
  assert.equal(gate.activate(), "armed");
});
