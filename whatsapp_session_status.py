"""Map the WhatsApp account's real connection state to the AstrBot platform status.

The local Gateway process can be reachable while the WhatsApp account behind it
is logged out or waiting for a QR scan. AstrBot's platform list, ``bots/stats``
and every monitor built on them only see ``Platform.status``, so the adapter
must report the account state there rather than "the Gateway answered".
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

ONLINE = "online"
NEEDS_LOGIN = "needs_login"
RECOVERING = "recovering"
STALLED = "stalled"
FAULT = "fault"

# A person has to scan a QR code or enter a pairing code before messages flow.
_NEEDS_LOGIN = frozenset({"logged_out", "session_invalid", "qr_pending", "qr_expired", "pairing"})
# The Gateway recovers these by itself (Baileys reconnect backoff, socket or
# session restart). Restarting the process here would only reset that backoff.
_RECOVERING = frozenset({"starting", "connecting", "disconnected", "resetting", "pairing_restart"})

# Longer than the Gateway's largest reconnect delay (300 s plus 20 % jitter),
# so a recovery the Gateway is still working on is never reported as stuck.
RECOVERY_LIMIT_SECONDS = 420.0

_LABELS = {
    "connected": "已连接",
    "starting": "启动中",
    "connecting": "连接中",
    "disconnected": "已断开，自动重连中",
    "resetting": "正在重置登录会话",
    "pairing_restart": "配对完成，正在重启连接",
    "pairing": "等待输入配对码",
    "qr_pending": "等待扫码登录",
    "qr_expired": "登录二维码已过期",
    "logged_out": "已登出",
    "session_invalid": "登录已失效",
    "error": "Gateway 出错",
    "stopping": "Gateway 正在停止",
}


def session_label(status: Any) -> str:
    text = str(status or "?")
    return _LABELS.get(text, text)


def classify(status: Mapping[str, Any]) -> str:
    """Classify a Gateway ``/health`` body or ``status`` event.

    Events carry only ``status``; ``/health`` adds ``ok`` and ``ready``.
    Missing fields therefore do not count against the account.
    """
    name = str(status.get("status") or "")
    if status.get("ok", True) is False:
        return FAULT
    if name == "connected" and status.get("ready", True) is not False:
        return ONLINE
    if name in _NEEDS_LOGIN:
        return NEEDS_LOGIN
    if name in _RECOVERING or name == "connected":
        return RECOVERING
    return FAULT


class SessionStatus:
    """Turn successive Gateway states into at most one error per episode.

    ``Platform.record_error`` appends to an unbounded list, so a periodic check
    must not record the same unchanged problem again on every tick.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._reported: tuple[str, str] | None = None
        self._recovering_since: float | None = None

    def assess(self, status: Mapping[str, Any]) -> tuple[str, str | None]:
        """Return ``(state, message)``; ``message`` is set only for a new problem."""
        state = classify(status)
        name = str(status.get("status") or "?")
        if state == ONLINE:
            self.reset()
            return state, None
        if state == RECOVERING:
            now = self._clock()
            if self._recovering_since is None:
                self._recovering_since = now
            waited = now - self._recovering_since
            if waited < RECOVERY_LIMIT_SECONDS:
                return state, None
            state = STALLED
            message = (
                f"WhatsApp 连接已 {int(waited)} 秒未恢复（{session_label(name)}），"
                "将重启 Gateway"
            )
            name = "*"  # One stalled episode, however the state moves inside it.
        else:
            self._recovering_since = None
            if state == NEEDS_LOGIN:
                message = (
                    f"WhatsApp 账号未登录（{session_label(name)}），"
                    "请在插件管理页扫码或输入配对码重新登录"
                )
            else:
                detail = str(status.get("lastError") or "")[:200]
                message = f"WhatsApp Gateway 异常（{session_label(name)}）" + (f": {detail}" if detail else "")
        key = (state, name)
        if key == self._reported:
            return state, None
        self._reported = key
        return state, message

    def reset(self) -> None:
        """Forget the current episode, e.g. once the Gateway was restarted."""
        self._reported = None
        self._recovering_since = None
