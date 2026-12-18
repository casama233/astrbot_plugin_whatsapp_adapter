// WhatsApp closes linked connections from time to time and the Gateway is back
// within seconds. This tracks such a gap so that replies can wait for it and
// messages that arrived meanwhile are not discarded as history.
const DETECTION_MARGIN_MS = 90_000; // A dead connection is noticed up to this late.
const CATCH_UP_WINDOW_MS = 120_000;
const MAX_MESSAGE_AGE_MS = 300_000;
const CLOCK_SKEW_MS = 60_000;

export function createLinkGap({ now = Date.now } = {}) {
  let established = false;
  let down = false;
  let lostAt = null;
  let restoredAt = null;
  return {
    /** Returns how long the link was down, or null when this is not a reconnect. */
    opened() {
      established = true;
      if (!down) return null;
      down = false;
      restoredAt = now();
      return restoredAt - lostAt;
    },
    lost() {
      if (!established || down) return;
      down = true;
      lostAt = now();
    },
    /** The session ended; nothing reconnects without a new login. */
    forget() {
      established = false;
      down = false;
      lostAt = null;
    },
    expectsReconnect: () => established && down,
    /** Whether an offline message belongs to the gap rather than to old history. */
    missed(timestampSeconds) {
      if (lostAt === null || (!down && now() - restoredAt > CATCH_UP_WINDOW_MS)) return false;
      const sentAt = Number(timestampSeconds) * 1000;
      return sentAt >= Math.max(lostAt - DETECTION_MARGIN_MS, now() - MAX_MESSAGE_AGE_MS)
        && sentAt <= now() + CLOCK_SKEW_MS;
    },
  };
}
