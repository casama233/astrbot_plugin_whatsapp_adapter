from __future__ import annotations

import asyncio
from enum import Enum
import unittest
from unittest.mock import patch

from test_whatsapp_adapter_compat import _adapter_module

from whatsapp_session_status import (
    FAULT,
    NEEDS_LOGIN,
    ONLINE,
    RECOVERING,
    RECOVERY_LIMIT_SECONDS,
    STALLED,
    SessionStatus,
    classify,
    session_label,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class ClassifyTests(unittest.TestCase):
    def test_connected_health_body_and_event_are_online(self) -> None:
        self.assertEqual(classify({"ok": True, "ready": True, "status": "connected"}), ONLINE)
        self.assertEqual(classify({"type": "status", "status": "connected", "selfJid": "1@s.whatsapp.net"}), ONLINE)

    def test_reachable_gateway_without_linked_account_is_not_online(self) -> None:
        for name in ("logged_out", "session_invalid", "qr_pending", "qr_expired", "pairing"):
            with self.subTest(name=name):
                self.assertEqual(classify({"ok": True, "ready": False, "status": name}), NEEDS_LOGIN)

    def test_gateway_managed_recovery_states(self) -> None:
        for name in ("starting", "connecting", "disconnected", "resetting", "pairing_restart"):
            with self.subTest(name=name):
                self.assertEqual(classify({"ok": True, "ready": False, "status": name}), RECOVERING)
        self.assertEqual(classify({"ok": True, "ready": False, "status": "connected"}), RECOVERING)

    def test_gateway_errors_and_unknown_states_are_faults(self) -> None:
        self.assertEqual(classify({"ok": False, "ready": False, "status": "error"}), FAULT)
        self.assertEqual(classify({"ok": True, "status": "something_new"}), FAULT)
        self.assertEqual(classify({}), FAULT)

    def test_labels_cover_every_gateway_state(self) -> None:
        for name in ("connected", "logged_out", "session_invalid", "qr_expired", "disconnected", "error"):
            self.assertNotEqual(session_label(name), name)
        self.assertEqual(session_label("future_state"), "future_state")


class SessionStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _Clock()
        self.tracker = SessionStatus(self.clock)

    def test_logged_out_is_reported_once_until_it_changes(self) -> None:
        state, message = self.tracker.assess({"ready": False, "status": "qr_expired"})
        self.assertEqual(state, NEEDS_LOGIN)
        self.assertIn("扫码", message)
        for _ in range(5):
            self.assertEqual(self.tracker.assess({"ready": False, "status": "qr_expired"}), (NEEDS_LOGIN, None))
        state, message = self.tracker.assess({"ready": False, "status": "logged_out"})
        self.assertIsNotNone(message)

    def test_recovery_inside_the_limit_is_quiet(self) -> None:
        self.assertEqual(self.tracker.assess({"status": "disconnected"}), (RECOVERING, None))
        self.clock.now += RECOVERY_LIMIT_SECONDS - 1
        self.assertEqual(self.tracker.assess({"status": "connecting"}), (RECOVERING, None))
        self.assertEqual(self.tracker.assess({"status": "connected"}), (ONLINE, None))

    def test_recovery_beyond_the_limit_stalls_once(self) -> None:
        self.tracker.assess({"status": "disconnected"})
        self.clock.now += RECOVERY_LIMIT_SECONDS
        state, message = self.tracker.assess({"status": "disconnected"})
        self.assertEqual(state, STALLED)
        self.assertIn("重启", message)
        self.clock.now += 60
        self.assertEqual(self.tracker.assess({"status": "starting"}), (STALLED, None))

    def test_reset_starts_a_new_episode_after_restart(self) -> None:
        self.tracker.assess({"status": "disconnected"})
        self.clock.now += RECOVERY_LIMIT_SECONDS
        self.assertEqual(self.tracker.assess({"status": "disconnected"})[0], STALLED)
        self.tracker.reset()
        self.assertEqual(self.tracker.assess({"status": "starting"}), (RECOVERING, None))

    def test_login_wait_does_not_count_as_stalled_recovery(self) -> None:
        self.tracker.assess({"status": "starting"})
        self.tracker.assess({"status": "qr_pending"})
        self.clock.now += RECOVERY_LIMIT_SECONDS * 3
        self.assertEqual(self.tracker.assess({"status": "pairing_restart"}), (RECOVERING, None))

    def test_back_online_forgets_the_reported_problem(self) -> None:
        self.tracker.assess({"status": "session_invalid"})
        self.tracker.assess({"status": "connected"})
        self.assertIsNotNone(self.tracker.assess({"status": "session_invalid"})[1])

    def test_fault_message_includes_gateway_error(self) -> None:
        state, message = self.tracker.assess({"ok": False, "status": "error", "lastError": "boom"})
        self.assertEqual(state, FAULT)
        self.assertIn("boom", message)


class _PlatformStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    ERROR = "error"
    STOPPED = "stopped"


class _FakeClient:
    def __init__(self, adapter, replies) -> None:
        self.adapter = adapter
        self.replies = list(replies)

    async def status(self):
        reply = self.replies.pop(0)
        if not self.replies:
            self.adapter._stopped.set()
        if isinstance(reply, Exception):
            raise reply
        return reply


class AdapterPlatformStatusTests(unittest.TestCase):
    """The adapter must expose the account state through AstrBot's Platform status."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _adapter_module()
        cls.adapter_cls = cls.module.WhatsAppPlatformAdapter

    def _adapter(self, replies):
        module, cls = self.module, self.adapter_cls

        class Adapter:
            _apply_session_status = cls._apply_session_status
            _record_gateway_error = cls._record_gateway_error
            _health_monitor_loop = cls._health_monitor_loop

            def __init__(self) -> None:
                # Same semantics as astrbot.core.platform.platform.Platform.
                self._status = _PlatformStatus.RUNNING
                self._errors: list[str] = []
                self._session_status = SessionStatus()
                self._stopped = asyncio.Event()
                self.restarts = 0
                self.client = _FakeClient(self, replies)

            def record_error(self, message, traceback_str=None) -> None:
                self._errors.append(message)
                self._status = _PlatformStatus.ERROR

            def clear_errors(self) -> None:
                self._errors.clear()
                if self._status == _PlatformStatus.ERROR:
                    self._status = _PlatformStatus.RUNNING

            async def _safe_restart_gateway(self) -> None:
                self.restarts += 1
                self._session_status.reset()

        adapter = Adapter()
        with patch.object(module, "PlatformStatus", _PlatformStatus):
            asyncio.run(adapter._health_monitor_loop(0.001))
        return adapter

    def test_logged_out_account_is_an_error_not_running(self) -> None:
        adapter = self._adapter([{"ok": True, "ready": False, "status": "qr_expired"}] * 20)
        self.assertEqual(adapter._status, _PlatformStatus.ERROR)
        self.assertEqual(len(adapter._errors), 1)
        self.assertEqual(adapter.restarts, 0)

    def test_scanning_again_restores_running_and_clears_errors(self) -> None:
        adapter = self._adapter([
            {"ok": True, "ready": False, "status": "qr_expired"},
            {"ok": True, "ready": False, "status": "pairing_restart"},
            {"ok": True, "ready": True, "status": "connected"},
        ])
        self.assertEqual(adapter._status, _PlatformStatus.RUNNING)
        self.assertEqual(adapter._errors, [])

    def test_transient_disconnect_does_not_restart_the_gateway(self) -> None:
        adapter = self._adapter([{"ok": True, "ready": False, "status": "disconnected"}] * 5)
        self.assertEqual(adapter.restarts, 0)
        self.assertEqual(adapter._status, _PlatformStatus.RUNNING)

    def test_gateway_fault_still_restarts(self) -> None:
        adapter = self._adapter([{"ok": False, "ready": False, "status": "error"}])
        self.assertEqual(adapter.restarts, 1)
        self.assertEqual(adapter._status, _PlatformStatus.ERROR)

    def test_unreachable_gateway_still_restarts(self) -> None:
        adapter = self._adapter([ConnectionError("refused")])
        self.assertEqual(adapter.restarts, 1)
        self.assertEqual(adapter._status, _PlatformStatus.ERROR)


if __name__ == "__main__":
    unittest.main()
