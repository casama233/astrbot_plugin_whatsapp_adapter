"""Only one Gateway can hold an endpoint: the adapter's replaces the management page's."""
from __future__ import annotations

import ast
import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))
# Register the shared ownership state before the adapter harness snapshots
# sys.modules, otherwise the adapter module would get a registry of its own.
import gateway_dependencies as dependencies
from test_whatsapp_adapter_compat import _adapter_module
from whatsapp_client import GatewayProcess, WhatsAppGatewayError

ROOT = Path(__file__).resolve().parents[1]
HOST, PORT = "127.0.0.1", 28789


class Child:
    def __init__(self) -> None:
        self.pid, self.returncode, self._exited = 0, None, asyncio.Event()

    async def wait(self) -> int:
        await self._exited.wait()
        return self.returncode

    def exit(self) -> None:
        self.returncode = 0
        self._exited.set()


def stoppable(process):
    async def stop() -> None:
        process.process.exit()

    process.stop = AsyncMock(side_effect=stop)
    return process


def legacy_process():
    """A live Gateway from a release that predates the ownership registry."""
    kind = type("GatewayProcess", (), {"__module__": "older_release.whatsapp_client"})
    value = kind()
    value.host, value.port, value.process = HOST, PORT, Child()
    return stoppable(value)


class OwnershipCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.addCleanup(dependencies._STATE.endpoints.clear)
        dependencies._STATE.endpoints.clear()
        self.children: list[Child] = []

        async def spawn(*_args, **_kwargs):
            self.children.append(Child())
            return self.children[-1]

        for patcher in (
            patch("asyncio.create_subprocess_exec", spawn),
            patch.object(GatewayProcess, "_ensure_node_runtime", AsyncMock()),
            patch.object(GatewayProcess, "_ensure_node_dependencies", AsyncMock()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        for child in self.children:
            child.exit()
        await asyncio.sleep(0)

    def process(self, *, page_owned: bool):
        return stoppable(GatewayProcess(
            "node", self.root / "gateway" / "whatsapp-gateway.mjs", HOST, PORT,
            self.root / "data" / "plugin" / "auth", "info", page_owned=page_owned,
        ))


class GatewayStartOwnershipTests(OwnershipCase):
    async def test_page_shares_a_gateway_that_is_already_running(self) -> None:
        adapter, page = self.process(page_owned=False), self.process(page_owned=True)
        await adapter.start()
        await page.start()
        self.assertEqual(len(self.children), 1)
        self.assertIsNone(page.process)
        adapter.stop.assert_not_awaited()

    async def test_adapter_replaces_the_page_gateway(self) -> None:
        page, adapter = self.process(page_owned=True), self.process(page_owned=False)
        await page.start()
        await adapter.start()
        page.stop.assert_awaited_once()
        self.assertIsNotNone(page.process.returncode)
        self.assertIs(dependencies.gateway_endpoint_owner(HOST, PORT), adapter)

    async def test_concurrent_starts_leave_only_the_adapter_gateway(self) -> None:
        for adapter_first in (True, False):
            with self.subTest(adapter_first=adapter_first):
                page, adapter = self.process(page_owned=True), self.process(page_owned=False)
                order = [adapter, page] if adapter_first else [page, adapter]
                await asyncio.gather(*(process.start() for process in order))
                self.assertEqual([child for child in self.children if child.returncode is None], [adapter.process])
                adapter.process.exit()

    async def test_adapter_does_not_stop_another_adapter(self) -> None:
        first, second = self.process(page_owned=False), self.process(page_owned=False)
        await first.start()
        await second.start()
        first.stop.assert_not_awaited()

    async def test_adapter_replaces_a_gateway_from_an_older_release(self) -> None:
        legacy, adapter = legacy_process(), self.process(page_owned=False)
        await adapter.start()
        legacy.stop.assert_awaited_once()
        self.assertIs(dependencies.gateway_endpoint_owner(HOST, PORT), adapter)

    async def test_exited_owner_and_other_endpoints_do_not_count(self) -> None:
        page = self.process(page_owned=True)
        await page.start()
        self.assertIsNone(dependencies.gateway_endpoint_owner(HOST, PORT + 1, include_legacy=True))
        page.process.exit()
        self.assertIsNone(dependencies.gateway_endpoint_owner(HOST, PORT))


class AdapterRecoveryTests(OwnershipCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _adapter_module()

    def adapter(self, own=None):
        module = self.module
        inst = object.__new__(module.WhatsAppPlatformAdapter)
        inst.config = {"id": "whatsapp", "auto_start_gateway": True, "gateway_host": HOST, "gateway_port": PORT}
        inst.gateway_process = own
        inst._force_gateway_restart = False
        inst._reconnect_event = asyncio.Event()
        inst._gateway_config = lambda: {}
        inst._wait_for_gateway = AsyncMock()
        inst._restart_health_monitor = AsyncMock()
        inst._refresh_registered_commands = Mock()
        inst._apply_session_status = Mock()
        inst.started = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(), process=None)
        inst._create_gateway_process = Mock(return_value=inst.started)
        inst.client = SimpleNamespace(
            start=AsyncMock(), update_base_url=Mock(), configure=AsyncMock(return_value={"config": {}}),
            status=AsyncMock(return_value={}), health=AsyncMock(side_effect=WhatsAppGatewayError("401", status_code=401)),
        )
        self.addCleanup(module._release_gateway_endpoint, inst)
        patcher = patch.object(module, "WhatsAppGatewayError", WhatsAppGatewayError)
        patcher.start()
        self.addCleanup(patcher.stop)
        return inst

    async def assert_recovers(self, recovers: bool, own=None) -> None:
        for name in ("_connect_gateway", "_ensure_gateway_running"):
            with self.subTest(entry=name):
                inst = self.adapter(own)
                if recovers:
                    await getattr(inst, name)()
                    inst.started.start.assert_awaited_once()
                else:
                    with self.assertRaises(WhatsAppGatewayError):
                        await getattr(inst, name)()
                    inst.started.start.assert_not_awaited()
                # The next adapter needs the same port.
                self.module._release_gateway_endpoint(inst)

    async def test_401_from_the_page_gateway_is_recovered(self) -> None:
        await self.process(page_owned=True).start()
        await self.assert_recovers(True)

    async def test_401_from_an_older_release_is_recovered(self) -> None:
        legacy = legacy_process()
        await self.assert_recovers(True)
        legacy.process.exit()

    async def test_401_from_an_unmanaged_gateway_still_fails(self) -> None:
        await self.assert_recovers(False)

    async def test_401_from_another_adapter_still_fails(self) -> None:
        await self.process(page_owned=False).start()
        await self.assert_recovers(False)


class UnloadedPageTests(unittest.IsolatedAsyncioTestCase):
    """A management request that outlives its plugin must not leave a Gateway behind."""

    def setUp(self) -> None:
        names = {"_ensure_page_gateway_unlocked", "terminate"}
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        body = [node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
        self.process = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(), process=None)
        self.factory = Mock(return_value=self.process)
        env = {"PLUGIN_DIR": ROOT, "asyncio": asyncio, "logger": Mock(), "bind_gateway_client": Mock(),
               "GatewayProcess": self.factory, "WhatsAppGatewayClient": Mock(), "WhatsAppGatewayError": WhatsAppGatewayError}
        exec(compile(ast.Module(body=body, type_ignores=[]), str(ROOT / "main.py"), "exec"), env)
        self.page = SimpleNamespace(
            _bind_page_client_to_managed_gateway=Mock(return_value=None), page_gateway_process=None,
            page_client=SimpleNamespace(start=AsyncMock(), close=AsyncMock(), health=AsyncMock(side_effect=OSError("refused"))),
            config={"auto_start_gateway": True, "node_executable": "node", "gateway_host": HOST,
                    "gateway_port": PORT, "log_level": "info"},
            _base_url=f"http://{HOST}:{PORT}", _auth_dir=lambda: ROOT, _data_dir=lambda: ROOT, _safe_status=str,
            _unloaded=False,
        )
        for name in names:
            setattr(self.page, name, types.MethodType(env[name], self.page))

    async def assert_unavailable(self) -> None:
        with self.assertRaises(WhatsAppGatewayError) as caught:
            await self.page._ensure_page_gateway_unlocked()
        self.assertEqual(caught.exception.status_code, 503)

    async def test_request_after_unload_starts_nothing(self) -> None:
        await self.page.terminate()
        await self.assert_unavailable()
        self.factory.assert_not_called()
        self.page.page_client.start.assert_not_awaited()  # would reopen the closed session

    async def test_unload_during_the_health_check_starts_nothing(self) -> None:
        async def unload_then_refuse():
            await self.page.terminate()
            raise OSError("refused")

        self.page.page_client.health.side_effect = unload_then_refuse
        await self.assert_unavailable()
        self.factory.assert_not_called()

    async def test_unload_during_the_start_stops_the_new_gateway(self) -> None:
        self.process.start.side_effect = self.page.terminate
        await self.assert_unavailable()
        self.assertGreaterEqual(self.process.stop.await_count, 1)
        self.factory.assert_called_once()
        self.assertTrue(self.factory.call_args.kwargs["page_owned"])


if __name__ == "__main__":
    unittest.main()
