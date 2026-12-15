from __future__ import annotations

import ast
import asyncio
import logging
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


ROOT = Path(__file__).resolve().parents[1]


class HotReloadRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = (ROOT / "main.py").read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_hot_swap_does_not_call_removed_send_buffer_initializer(self) -> None:
        restore = next(
            node
            for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "_restore_platform_adapters"
        )
        called_attributes = {
            node.func.attr
            for node in ast.walk(restore)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        self.assertNotIn("_ensure_send_buffer_state", called_attributes)

    def test_hot_swap_recreates_the_gateway_client_from_current_module(self) -> None:
        restore = next(
            node
            for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "_restore_platform_adapters"
        )
        source = ast.unparse(restore)
        self.assertIn(
            "inst.client = WhatsAppGatewayClient(inst._base_url)",
            source,
        )

    def test_gateway_health_success_log_has_one_placeholder_per_argument(self) -> None:
        ensure_gateway = next(
            node
            for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "_ensure_page_gateway_unlocked"
        )
        matching_calls = []
        for node in ast.walk(ensure_gateway):
            if not isinstance(node, ast.Call) or len(node.args) < 2:
                continue
            first = node.args[0]
            if (
                isinstance(first, ast.Constant)
                and isinstance(first.value, str)
                and "健康检查通过" in first.value
            ):
                matching_calls.append(node)
        self.assertEqual(len(matching_calls), 1)
        call = matching_calls[0]
        template = call.args[0].value
        self.assertEqual(template.count("%s"), len(call.args) - 1)
        self.assertIn("_safe_status", ast.unparse(call))

    def test_management_health_binds_managed_process_and_fails_closed_on_401(self) -> None:
        ensure_gateway = next(
            node
            for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "_ensure_page_gateway_unlocked"
        )
        source = ast.unparse(ensure_gateway)
        self.assertLess(
            source.index("self._bind_page_client_to_managed_gateway()"),
            source.index("health = await self.page_client.health()"),
        )
        self.assertIn("exc.status_code == 401", source)
        self.assertIn("bind_gateway_client(health_client, self.page_gateway_process)", source)

    def test_management_does_not_replace_an_owned_gateway_when_health_fails(self) -> None:
        ensure_gateway = next(
            node
            for node in ast.walk(self.tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_ensure_page_gateway_unlocked"
        )

        class UnhealthyGateway(Exception):
            status_code = 503

        process_factory = Mock(side_effect=AssertionError("attempted to launch a second Gateway"))
        namespace = {
            "WhatsAppGatewayError": UnhealthyGateway,
            "GatewayProcess": process_factory,
            "PLUGIN_DIR": ROOT,
        }
        exec(compile(ast.Module(body=[ensure_gateway], type_ignores=[]), str(ROOT / "main.py"), "exec"), namespace)
        owner = SimpleNamespace()
        for health_error, observed_owners in [
            (UnhealthyGateway(), [owner]),
            (OSError("connection refused"), [None, owner]),
        ]:
            with self.subTest(health_error=type(health_error).__name__):
                page = SimpleNamespace(
                    _bind_page_client_to_managed_gateway=Mock(side_effect=observed_owners),
                    page_client=SimpleNamespace(start=AsyncMock(), health=AsyncMock(side_effect=health_error)),
                    config={
                        "auto_start_gateway": True, "node_executable": "node", "gateway_host": "127.0.0.1",
                        "gateway_port": 18789, "log_level": "info",
                    },
                    page_gateway_process=None,
                    _auth_dir=lambda: ROOT,
                    _data_dir=lambda: ROOT,
                )
                asyncio.run(namespace["_ensure_page_gateway_unlocked"](page))
                process_factory.assert_not_called()
                page.page_client.health.assert_awaited_once()

    def _ensure_page_gateway(self, **names):
        ensure_gateway = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_ensure_page_gateway_unlocked"
        )
        namespace = {"PLUGIN_DIR": ROOT, "asyncio": asyncio, **names}
        exec(compile(ast.Module(body=[ensure_gateway], type_ignores=[]), str(ROOT / "main.py"), "exec"), namespace)
        return namespace["_ensure_page_gateway_unlocked"]

    def _page(self, health):
        order = []
        page = SimpleNamespace(
            _bind_page_client_to_managed_gateway=Mock(side_effect=lambda: order.append("bind")),
            page_client=SimpleNamespace(start=AsyncMock(), health=AsyncMock(side_effect=lambda: order.append("health") or health())),
            config={"auto_start_gateway": True, "node_executable": "node", "gateway_host": "127.0.0.1",
                    "gateway_port": 18789, "log_level": "info"},
            page_gateway_process=None, _base_url="http://127.0.0.1:18789",
            _auth_dir=lambda: ROOT, _data_dir=lambda: ROOT, _safe_status=lambda value: {"safe": True},
        )
        return page, order

    def test_management_health_binds_first_and_fails_closed_on_401(self) -> None:
        class GatewayError(Exception):
            def __init__(self, status_code):
                super().__init__(f"HTTP {status_code}")
                self.status_code = status_code

        def unauthorized():
            raise GatewayError(401)

        process_factory = Mock(side_effect=AssertionError("attempted to launch a second Gateway"))
        ensure = self._ensure_page_gateway(WhatsAppGatewayError=GatewayError, GatewayProcess=process_factory,
                                           logger=Mock())
        page, order = self._page(unauthorized)
        with self.assertRaises(GatewayError):
            asyncio.run(ensure(page))
        self.assertEqual(order, ["bind", "health"])
        process_factory.assert_not_called()

    def test_management_launch_binds_the_new_process_and_logs_a_formattable_health_line(self) -> None:
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())  # raises on a placeholder/argument mismatch

        log = logging.getLogger("hot-reload-regression-fixture")
        log.propagate = False
        log.setLevel(logging.DEBUG)
        handler = Capture()
        log.addHandler(handler)
        self.addCleanup(log.removeHandler, handler)

        process = SimpleNamespace(start=AsyncMock(), process=None)
        health_client = SimpleNamespace(health=AsyncMock(return_value={"ok": True}), close=AsyncMock())
        bindings = []
        ensure = self._ensure_page_gateway(
            WhatsAppGatewayError=type("GatewayError", (Exception,), {}),
            GatewayProcess=Mock(return_value=process),
            WhatsAppGatewayClient=Mock(return_value=health_client),
            bind_gateway_client=lambda client, owner: bindings.append((client, owner)),
            logger=log,
        )

        def refused():
            raise OSError("connection refused")

        page, _order = self._page(refused)
        page._bind_page_client_to_managed_gateway = Mock(return_value=None)
        asyncio.run(ensure(page))
        self.assertIs(page.page_gateway_process, process)
        self.assertEqual(bindings, [(page.page_client, process), (health_client, process)])
        process.start.assert_awaited_once()
        health_client.close.assert_awaited_once()
        self.assertIn("WhatsApp Gateway 健康检查通过（第 1 次）: {'safe': True}", records)


class HotSwapRestoreTests(unittest.IsolatedAsyncioTestCase):
    """Run main.py's ``_restore_platform_adapters`` on an instance of an older class."""

    async def test_hot_swap_rebuilds_the_client_from_the_current_module(self) -> None:
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        restore = next(node for node in ast.walk(tree)
                       if isinstance(node, ast.AsyncFunctionDef) and node.name == "_restore_platform_adapters")
        started = []

        class CurrentClient:
            def __init__(self, base_url):
                self.base_url = base_url

        class NewAdapter:
            _base_url = "http://127.0.0.1:18790"

            def _merged_config(self, config):
                return {**config, "merged": True}

            def _refresh_registered_commands(self):
                self._registered_commands = ["refreshed"]

            def clear_errors(self):
                self.errors_cleared = True

            async def run(self):
                started.append(self)

        class OldAdapter:
            def __init__(self):
                self.client = "previous-generation client"
                self._stopped = asyncio.Event()
                self._stopped.set()
                self._reconnect_event = asyncio.Event()
                self.terminate = AsyncMock()

        package = types.ModuleType("restore_fixture")
        package.__path__ = []
        adapter_module = types.ModuleType("restore_fixture.whatsapp_adapter")
        adapter_module._ACTIVE_ADAPTERS = set()
        adapter_module.sanitize_whatsapp_platform_config = dict
        adapter_module.WhatsAppPlatformAdapter = NewAdapter
        policy_module = types.ModuleType("restore_fixture.whatsapp_config_policy")
        policy_module.extract_legacy_command_prefix = lambda config: config.get("command_prefix", "")
        modules = patch.dict(sys.modules, {
            "restore_fixture": package,
            "restore_fixture.whatsapp_adapter": adapter_module,
            "restore_fixture.whatsapp_config_policy": policy_module,
        })
        modules.start()
        self.addCleanup(modules.stop)
        namespace = {"__package__": "restore_fixture", "asyncio": asyncio, "logger": Mock(),
                     "WhatsAppGatewayClient": CurrentClient, "PluginUpdateError": RuntimeError}
        exec(compile(ast.Module(body=[restore], type_ignores=[]), str(ROOT / "main.py"), "exec"), namespace)

        old = OldAdapter()
        config = {"type": "whatsapp", "enable": True, "id": "main", "command_prefix": "!"}
        plugin = SimpleNamespace(context=SimpleNamespace(
            platform_manager=SimpleNamespace(platform_insts=[old], platforms_config=[config]),
            get_platform_inst=lambda pid: old if pid == "main" else None,
            get_config=lambda: {"platform_settings": {}},
        ))
        await namespace["_restore_platform_adapters"](plugin, strict=True)
        await old._run_task
        old.terminate.assert_awaited_once()
        self.assertIs(type(old), NewAdapter)
        self.assertIsInstance(old.client, CurrentClient)
        self.assertEqual(old.client.base_url, "http://127.0.0.1:18790")
        self.assertEqual(old._legacy_command_prefix, "!")
        self.assertEqual(old._registered_commands, ["refreshed"])
        self.assertTrue(old.config["merged"])
        self.assertFalse(old._stopped.is_set())
        self.assertTrue(old._force_gateway_restart)
        self.assertEqual(started, [old])
        self.assertIn(old, adapter_module._ACTIVE_ADAPTERS)


if __name__ == "__main__":
    unittest.main()
