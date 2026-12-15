from __future__ import annotations

import ast
import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_whatsapp_adapter_compat import _adapter_module


ROOT = Path(__file__).resolve().parents[1]


class _HealthClient:
    def __init__(self, replies) -> None:
        self.replies = list(replies)
        self.calls = 0

    async def health(self):
        self.calls += 1
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


class WaitForGatewayTests(unittest.TestCase):
    """``_wait_for_gateway`` must not spend a minute retrying a Gateway that cannot recover."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _adapter_module()
        cls.adapter_cls = cls.module.WhatsAppPlatformAdapter

    def _gateway_error(self, status_code):
        error = self.module.WhatsAppGatewayError(f"HTTP {status_code}")
        error.status_code = status_code
        return error

    def _wait(self, replies, process=None):
        inst = object.__new__(self.adapter_cls)
        inst.client = _HealthClient(replies)
        inst.gateway_process = process
        sleep = AsyncMock()
        with patch.object(self.module.asyncio, "sleep", sleep):
            try:
                asyncio.run(inst._wait_for_gateway(quiet=True))
                error = None
            except Exception as exc:  # noqa: BLE001 - the test inspects it
                error = exc
        return inst.client, sleep, error

    def test_terminal_health_responses_fail_on_the_first_attempt(self) -> None:
        for status_code in (401, 503):
            with self.subTest(status_code=status_code):
                client, sleep, error = self._wait([self._gateway_error(status_code), {"ok": True}])
                self.assertIs(getattr(error, "status_code", None), status_code)
                self.assertEqual(client.calls, 1)
                sleep.assert_not_called()

    def test_transient_health_failures_are_retried(self) -> None:
        client, sleep, error = self._wait([
            self._gateway_error(500),
            ConnectionError("refused"),
            {"ok": True},
        ])
        self.assertIsNone(error)
        self.assertEqual(client.calls, 3)
        self.assertEqual(sleep.await_count, 2)

    def test_exited_gateway_process_fails_without_polling(self) -> None:
        process = SimpleNamespace(process=SimpleNamespace(returncode=1))
        client, _sleep, error = self._wait([{"ok": True}], process=process)
        self.assertIsInstance(error, self.module.WhatsAppGatewayError)
        self.assertIn("exited during startup with code 1", str(error))
        self.assertEqual(client.calls, 0)


class StabilityHardeningSourceTests(unittest.TestCase):
    def test_adapter_fails_fast_on_terminal_gateway_health(self) -> None:
        source = (ROOT / "whatsapp_adapter.py").read_text(encoding="utf-8")
        ast.parse(source)
        self.assertIn("_wait_for_gateway", source)
        self.assertIn("exc.status_code in {401, 503}", source)
        self.assertIn("child.returncode is not None", source)
        self.assertIn(
            "async def _wait_for_gateway(self, quiet: bool = False)",
            source,
        )


if __name__ == "__main__":
    unittest.main()
