from __future__ import annotations

import asyncio
from enum import Enum
from pathlib import Path
import re
import unittest
from unittest.mock import AsyncMock, Mock, patch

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
        for name in ("logged_out", "session_invalid", "qr_pending", "qr_expired", "pair_code_pending"):
            with self.subTest(name=name):
                self.assertEqual(classify({"ok": True, "ready": False, "status": name}), NEEDS_LOGIN)

    def test_gateway_managed_recovery_states(self) -> None:
        for name in ("starting", "connecting", "disconnected", "resetting", "pairing", "pairing_restart"):
            with self.subTest(name=name):
                self.assertEqual(classify({"ok": True, "ready": False, "status": name}), RECOVERING)
        self.assertEqual(classify({"ok": True, "ready": False, "status": "connected"}), RECOVERING)

    def test_gateway_errors_and_unknown_states_are_faults(self) -> None:
        self.assertEqual(classify({"ok": False, "ready": False, "status": "error"}), FAULT)
        self.assertEqual(classify({"ok": True, "status": "something_new"}), FAULT)
        self.assertEqual(classify({}), FAULT)

    def test_failed_health_is_a_fault_whatever_the_account_state(self) -> None:
        for name in ("connected", "qr_pending", "disconnected", ""):
            with self.subTest(name=name):
                self.assertEqual(classify({"ok": False, "ready": True, "status": name}), FAULT)

    def test_messages_name_the_account_state(self) -> None:
        clock = _Clock()
        cases = [
            ({"status": "logged_out"}, "WhatsApp 账号未登录（已登出），请在插件管理页扫码或输入配对码重新登录"),
            ({"status": "stopping", "lastError": "bye"}, "WhatsApp Gateway 异常（Gateway 正在停止）: bye"),
            ({"status": "mystery"}, "WhatsApp Gateway 异常（mystery）"),
        ]
        for status, expected in cases:
            with self.subTest(status=status):
                self.assertEqual(SessionStatus(clock).assess(status)[1], expected)
        tracker = SessionStatus(clock)
        tracker.assess({"status": "connecting"})
        clock.now += RECOVERY_LIMIT_SECONDS
        self.assertEqual(
            tracker.assess({"status": "pairing_restart"}),
            (STALLED, "WhatsApp 连接已 420 秒未恢复（配对完成，正在重启连接），将重启 Gateway"),
        )

    def test_every_state_the_gateway_sets_is_understood(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "gateway" / "whatsapp-gateway-impl.mjs").read_text(encoding="utf-8")
        states = set(re.findall(r'connectionStatus = "([a-z_]+)"', source))
        states |= set(re.findall(r'\? "([a-z_]+)" : "([a-z_]+)"', source)[0])
        self.assertIn("pair_code_pending", states)
        for name in states - {"error", "stopping"}:
            with self.subTest(name=name):
                self.assertNotEqual(classify({"status": name, "ready": False}), FAULT)
                self.assertNotEqual(session_label(name), name)

    def test_labels(self) -> None:
        self.assertEqual(session_label("qr_expired"), "登录二维码已过期")
        self.assertEqual(session_label("session_invalid"), "登录已失效")
        self.assertEqual(session_label("disconnected"), "已断开，自动重连中")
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

    def test_qr_refreshes_and_expiry_are_one_login_wait(self) -> None:
        self.assertIsNotNone(self.tracker.assess({"status": "logged_out"})[1])
        for name in ("qr_pending", "qr_expired", "qr_pending", "pair_code_pending"):
            self.assertEqual(self.tracker.assess({"status": name}), (NEEDS_LOGIN, None))
        self.assertIsNotNone(self.tracker.assess({"ok": False, "status": "error"})[1])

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

    def test_restart_opens_a_new_window_without_repeating_the_error(self) -> None:
        self.tracker.assess({"status": "disconnected"})
        self.clock.now += RECOVERY_LIMIT_SECONDS
        self.assertIsNotNone(self.tracker.assess({"status": "disconnected"})[1])
        self.tracker.restarted()
        self.assertEqual(self.tracker.assess({"status": "starting"}), (RECOVERING, None))
        self.clock.now += RECOVERY_LIMIT_SECONDS
        self.assertEqual(self.tracker.assess({"status": "disconnected"}), (STALLED, None))

    def test_persistent_fault_is_reported_once_across_restarts(self) -> None:
        self.assertIsNotNone(self.tracker.assess({"ok": False, "status": "error"})[1])
        self.tracker.restarted()
        self.assertEqual(self.tracker.assess({"ok": False, "status": "error"}), (FAULT, None))

    def test_unreachable_gateway_is_reported_once_per_outage(self) -> None:
        self.assertIsNotNone(self.tracker.unreachable(ConnectionError("refused")))
        self.assertIsNone(self.tracker.unreachable(ConnectionError("refused")))
        self.tracker.assess({"status": "connected"})
        self.assertIsNotNone(self.tracker.unreachable(ConnectionError("refused")))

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
        state, message = self.tracker.assess({"ok": False, "status": "error", "lastError": "boom\x1b[2J 85291234567@s.whatsapp.net"})
        self.assertEqual(state, FAULT)
        self.assertIn("boom", message)
        self.assertNotIn("\x1b", message)
        self.assertNotIn("85291234567", message)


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
                self._force_gateway_restart = False
                self.forced = []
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
                self.forced.append(self._force_gateway_restart)
                self._session_status.restarted()

        adapter = Adapter()
        with patch.object(module, "PlatformStatus", _PlatformStatus):
            asyncio.run(adapter._health_monitor_loop(0.001))
        return adapter

    def test_hot_swapped_instance_reports_status(self) -> None:
        """main.py hot reload swaps __class__ on a live instance without __init__."""
        inst = object.__new__(self.adapter_cls)
        inst._stopped = asyncio.Event()
        inst._reconnect_event = asyncio.Event()
        inst._status = _PlatformStatus.RUNNING
        inst._errors = []
        inst.record_error = lambda message, tb=None: (inst._errors.append(message), setattr(inst, "_status", _PlatformStatus.ERROR))
        inst.clear_errors = inst._errors.clear
        inst._claim_runtime_owner = AsyncMock()
        inst._shutdown_gateway_transport = AsyncMock()
        inst._release_runtime_owner = Mock()
        inst._ensure_gateway_running = AsyncMock()

        async def connect() -> None:
            inst._stopped.set()
            inst._apply_session_status({"ok": True, "ready": False, "status": "qr_expired"})

        inst._connect_gateway = connect
        with (
            patch.object(self.module, "PlatformStatus", _PlatformStatus),
            patch.object(self.module, "_release_gateway_endpoint"),
            patch.object(self.adapter_cls, "_base_url", "http://127.0.0.1:1"),
        ):
            asyncio.run(inst.run())
        self.assertEqual(inst._status, _PlatformStatus.ERROR)
        self.assertEqual(len(inst._errors), 1)
        self.assertIn("未登录", inst._errors[0])

    def test_restarted_run_keeps_the_reported_episode(self) -> None:
        inst = object.__new__(self.adapter_cls)
        tracker = self.module.SessionStatus()  # same module as the running adapter
        tracker.assess({"status": "qr_expired"})
        inst._session_status = tracker
        inst._stopped = asyncio.Event()
        inst._reconnect_event = asyncio.Event()
        inst._claim_runtime_owner = AsyncMock()
        inst._shutdown_gateway_transport = AsyncMock()
        inst._release_runtime_owner = Mock()

        async def connect() -> None:
            inst._stopped.set()

        inst._connect_gateway = connect
        with (
            patch.object(self.module, "_release_gateway_endpoint"),
            patch.object(self.adapter_cls, "_base_url", "http://127.0.0.1:1"),
        ):
            asyncio.run(inst.run())
        self.assertIs(inst._session_status, tracker)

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
        adapter = self._adapter([ConnectionError("refused")] * 4)
        self.assertEqual(adapter.restarts, 4)
        self.assertEqual(adapter._status, _PlatformStatus.ERROR)
        self.assertEqual(len(adapter._errors), 1)

    def test_stalled_session_forces_a_process_restart(self) -> None:
        clock = _Clock()
        adapter_cls = self.adapter_cls

        class _Advancing(_FakeClient):
            async def status(self):
                clock.now += RECOVERY_LIMIT_SECONDS / 2
                return await super().status()

        adapter = self._adapter([{"ok": True, "ready": False, "status": "connected"}])  # reuse the harness
        adapter._stopped.clear()
        adapter._session_status = SessionStatus(clock)
        adapter.client = _Advancing(adapter, [{"ok": True, "ready": False, "status": "disconnected"}] * 4)
        with patch.object(self.module, "PlatformStatus", _PlatformStatus):
            asyncio.run(adapter_cls._health_monitor_loop(adapter, 0.001))
        self.assertEqual(adapter.forced, [True])
        self.assertEqual(adapter._status, _PlatformStatus.ERROR)


class GatewayErrorLogTests(unittest.TestCase):
    def test_a_lasting_fault_is_logged_once_per_period(self) -> None:
        module = _adapter_module()
        inst = object.__new__(module.WhatsAppPlatformAdapter)  # as after a hot swap
        recorded = []
        inst.record_error = lambda message, _trace=None: recorded.append(message)
        clock = _Clock()
        log = Mock()
        with (
            patch.object(module, "PlatformStatus", _PlatformStatus),
            patch.object(module, "logger", log),
            patch.object(module.time, "monotonic", clock),
        ):
            for _ in range(100):
                inst._record_gateway_error("stream down")
                inst._record_gateway_error("restart failed")
            self.assertEqual(recorded, ["stream down", "restart failed"])
            self.assertEqual(log.warning.call_count, 2)
            self.assertEqual(inst._status, _PlatformStatus.ERROR)
            for index in range(31):
                inst._record_gateway_error(f"other {index}")
            inst._record_gateway_error("restart failed")
            self.assertEqual(recorded.count("restart failed"), 1)
            self.assertEqual(len(inst._gateway_error_repeats), 32)
            del recorded[2:]
            inst._gateway_error_repeats = {"stream down": (clock.now, 99)}
            clock.now += module.GATEWAY_ERROR_REPEAT_SECONDS
            inst._record_gateway_error("stream down")
        self.assertIn("99", log.warning.call_args.args[-1])
        self.assertEqual(len(recorded), 3)


class _FakeGatewayClient:
    """HTTP client stand-in: a reachable Gateway with a scripted account state."""

    def __init__(self, adapter, status, events=(), on_event=None) -> None:
        self.adapter = adapter
        self._status = status
        self._events = list(events)
        self._on_event = on_event

    async def start(self) -> None:
        pass

    def update_base_url(self, _url) -> None:
        pass

    async def health(self):
        return {"ok": True, "configured": True}

    async def configure(self, _config):
        return {"config": {}}

    async def status(self):
        return dict(self._status)

    async def events(self):
        for event in self._events:
            yield event
            if self._on_event:
                self._on_event(event)
        self.adapter._stopped.set()


class AdapterStatusWiringTests(unittest.TestCase):
    """Drive the adapter's real connect / event / restart paths against a fake Gateway."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _adapter_module()
        cls.adapter_cls = cls.module.WhatsAppPlatformAdapter

    def _adapter(self, initial=_PlatformStatus.PENDING):
        inst = object.__new__(self.adapter_cls)
        inst.config = {"auto_start_gateway": False, "gateway_health_check_interval": 0}
        inst.gateway_process = None
        inst._health_task = None
        inst._last_gateway_status_log = None
        inst._stopped = asyncio.Event()
        inst._reconnect_event = asyncio.Event()
        inst._status = initial
        inst._errors = []

        def record_error(message, traceback_str=None) -> None:
            inst._errors.append(message)
            inst._status = _PlatformStatus.ERROR

        def clear_errors() -> None:
            inst._errors.clear()
            if inst._status == _PlatformStatus.ERROR:
                inst._status = _PlatformStatus.RUNNING

        inst.record_error = record_error
        inst.clear_errors = clear_errors
        inst._gateway_config = lambda: {}
        inst._claim_runtime_owner = AsyncMock()
        inst._shutdown_gateway_transport = AsyncMock()
        inst._release_runtime_owner = Mock()
        inst._ensure_gateway_running = AsyncMock()
        return inst

    def _run(self, inst) -> None:
        with (
            patch.object(self.module, "PlatformStatus", _PlatformStatus),
            patch.object(self.module, "_release_gateway_endpoint"),
            patch.object(self.adapter_cls, "_base_url", "http://127.0.0.1:1"),
        ):
            asyncio.run(inst.run())

    def test_connecting_to_a_logged_out_account_reports_error_not_running(self) -> None:
        inst = self._adapter(initial=_PlatformStatus.RUNNING)
        inst.client = _FakeGatewayClient(inst, {"ok": True, "ready": False, "status": "logged_out"})
        self._run(inst)
        self.assertEqual(inst._status, _PlatformStatus.ERROR)
        self.assertEqual(len(inst._errors), 1)
        self.assertIn("未登录", inst._errors[0])
        inst._ensure_gateway_running.assert_not_called()

    def test_connecting_to_a_qr_wait_reports_error(self) -> None:
        inst = self._adapter()
        inst.client = _FakeGatewayClient(inst, {"ok": True, "ready": False, "status": "qr_expired"})
        self._run(inst)
        self.assertEqual(inst._status, _PlatformStatus.ERROR)
        self.assertIn("登录二维码已过期", inst._errors[0])

    def test_connecting_to_a_linked_account_reports_running(self) -> None:
        inst = self._adapter()
        inst.client = _FakeGatewayClient(inst, {"ok": True, "ready": True, "status": "connected"})
        # Plugins registered after adapter creation are picked up on every connect.
        with patch.object(self.module, "collect_registered_commands", return_value=["late-command"]):
            self._run(inst)
        self.assertEqual(inst._status, _PlatformStatus.RUNNING)
        self.assertEqual(inst._errors, [])
        self.assertEqual(inst._registered_commands, ["late-command"])

    def test_status_events_update_the_platform_status(self) -> None:
        trace = []
        inst = self._adapter()
        inst.client = _FakeGatewayClient(
            inst,
            {"ok": True, "ready": True, "status": "connected"},
            events=[
                {"type": "status", "status": "logged_out", "ready": False},
                {"type": "status", "status": "qr_pending", "ready": False},
                {"type": "status", "status": "connected", "ready": True, "selfJid": "1@s.whatsapp.net"},
            ],
            on_event=lambda event: trace.append((event["status"], inst._status, len(inst._errors))),
        )
        self._run(inst)
        self.assertEqual(trace, [
            ("logged_out", _PlatformStatus.ERROR, 1),
            ("qr_pending", _PlatformStatus.ERROR, 1),  # one login wait, one error
            ("connected", _PlatformStatus.RUNNING, 0),
        ])

    def test_restart_after_a_stall_opens_a_new_recovery_window(self) -> None:
        clock = _Clock()
        inst = self._adapter(initial=_PlatformStatus.RUNNING)
        inst._session_status = self.module.SessionStatus(clock)
        inst._force_gateway_restart = False
        forced = []

        async def ensure_running() -> None:
            forced.append(inst._force_gateway_restart)

        inst._ensure_gateway_running = ensure_running

        class _Advancing(_FakeClient):
            async def status(self):
                clock.now += RECOVERY_LIMIT_SECONDS / 2
                return await super().status()

        # Ticks at 0, 210, 420 (stall -> restart), then 0 and 210 s into the new window.
        inst.client = _Advancing(inst, [{"ok": True, "ready": False, "status": "disconnected"}] * 5)
        with patch.object(self.module, "PlatformStatus", _PlatformStatus):
            asyncio.run(inst._health_monitor_loop(0.001))
        self.assertEqual(forced, [True])
        self.assertEqual(len(inst._errors), 1)
        self.assertIn("秒未恢复", inst._errors[0])


if __name__ == "__main__":
    unittest.main()
