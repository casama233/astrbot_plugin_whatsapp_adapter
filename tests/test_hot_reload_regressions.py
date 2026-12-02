from __future__ import annotations

import ast
import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock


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


if __name__ == "__main__":
    unittest.main()
