from __future__ import annotations

import ast
import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))
from whatsapp_client import WhatsAppGatewayError


class PageAccountRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        tree = ast.parse((root / "main.py").read_text(encoding="utf-8"))
        names = {
            "_page_adapter", "_page_gateway_client", "_management_scope", "_runtime_profile",
            "_runtime_requirements", "page_status", "page_runtime", "page_qr", "page_restart",
        }
        methods = [node for node in ast.walk(tree)
                   if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
        unit = ast.parse("from __future__ import annotations\n")
        unit.body.extend(methods)
        self.request = types.SimpleNamespace(query={}, json=AsyncMock(return_value={}))
        self.probe = AsyncMock(return_value={"ready": True, "status": "dependencies_current"})
        self.env = {"__package__": "dashboard_fixture", "request": self.request,
                    "PLUGIN_DIR": root, "PLUGIN_NAME": "whatsapp", "logger": Mock(),
                    "WhatsAppGatewayError": WhatsAppGatewayError, "inspect_gateway_requirements": self.probe,
                    "json_response": lambda data, **kwargs: (data, kwargs)}
        exec(compile(unit, str(root / "main.py"), "exec"), self.env)

        def client(port):
            return types.SimpleNamespace(base_url=f"http://127.0.0.1:{port}",
                                         status=AsyncMock(return_value={"ok": True, "status": "qr_pending"}),
                                         qr=AsyncMock(return_value={"qrDataUrl": f"fixture-{port}"}),
                                         restart=AsyncMock(return_value={"ok": True}))

        self.primary = client(18789)
        self.secondary = client(18790)
        self.active = [
            types.SimpleNamespace(client=self.primary, config={"id": "main"}, _auth_dir=lambda: "main-auth"),
            types.SimpleNamespace(client=self.secondary, config={"id": "work", "node_executable": "node-work"},
                                  _auth_dir=lambda: "work-auth"),
        ]
        module = types.ModuleType("dashboard_fixture.whatsapp_adapter")
        module.get_active_whatsapp_adapters = lambda: self.active
        modules = patch.dict(sys.modules, {"dashboard_fixture.whatsapp_adapter": module})
        modules.start()
        self.addCleanup(modules.stop)

        page = types.SimpleNamespace(
            _base_url=self.primary.base_url, config={"gateway_port": 18789}, page_client=self.primary,
            _auth_dir=lambda: "primary-auth", _runtime_lock=asyncio.Lock(), _ensure_page_gateway=AsyncMock(),
            _safe_status=lambda payload: payload,
        )
        for name in names:
            setattr(page, name, types.MethodType(self.env[name], page))
        self.page = page

    async def test_default_status_retains_the_full_runtime_result(self):
        data, _ = await self.page.page_status()
        self.probe.assert_awaited_once()
        self.page._ensure_page_gateway.assert_awaited_once()
        self.primary.status.assert_awaited_once()
        self.secondary.status.assert_not_awaited()
        self.assertTrue(data["runtimeRequirements"]["ready"])
        self.assertEqual(data["scope"]["targetInstanceId"], "main")

    async def test_secondary_status_poll_uses_its_existing_client_without_probing(self):
        self.request.query = {"instanceId": "work", "runtime": "0"}
        data, _ = await self.page.page_status()
        self.probe.assert_not_awaited()
        self.page._ensure_page_gateway.assert_not_awaited()
        self.primary.status.assert_not_awaited()
        self.secondary.status.assert_awaited_once()
        self.assertNotIn("runtimeRequirements", data)
        self.assertEqual(data["scope"]["targetInstanceId"], "work")
        self.assertEqual(data["scope"]["defaultInstanceId"], "main")
        self.assertEqual(data["configuredAuthDir"], "work-auth")
        self.assertEqual(data["runtimeProfile"], {"mode": "managed", "node": "node-work"})

    async def test_secondary_runtime_probe_and_qr_are_scoped(self):
        self.request.query = {"instanceId": "work"}
        body, _ = await self.page.page_runtime()
        self.probe.assert_awaited_once_with(self.env["PLUGIN_DIR"], "node-work", managed=True)
        self.assertEqual(body["scope"]["targetInstanceId"], "work")
        body, options = await self.page.page_qr()
        self.assertEqual(body["qrDataUrl"], "fixture-18790")
        self.assertEqual(options["headers"], {"Cache-Control": "no-store"})
        self.primary.qr.assert_not_awaited()

    async def test_socket_error_can_be_read_without_reporting_the_gateway_healthy(self):
        self.request.query = {"instanceId": "work", "runtime": "0"}
        self.secondary.status.return_value = {"status": "error", "ok": True}
        data, _ = await self.page.page_status()
        self.assertEqual(data["status"], "error")
        self.assertFalse(data["gatewayHealthy"])

    async def test_qr_refresh_targets_the_selected_account(self):
        self.request.json.return_value = {"instanceId": "work", "expectedGeneration": 7, "refreshQr": True}
        data, _ = await self.page.page_restart()
        self.assertTrue(data["ok"])
        self.secondary.restart.assert_awaited_once_with(expected_generation=7, refresh_qr=True)
        self.primary.restart.assert_not_awaited()
        self.page._ensure_page_gateway.assert_not_awaited()

    async def test_unknown_targets_cannot_fall_through_to_the_default(self):
        self.request.query = {"instanceId": "http://127.0.0.1:9999"}
        for method in (self.page.page_status, self.page.page_runtime, self.page.page_qr):
            body, options = await method()
            self.assertFalse(body["ok"])
            self.assertEqual(options["status_code"], 404)
        self.page._ensure_page_gateway.assert_not_awaited()
        self.primary.status.assert_not_awaited()
        self.primary.qr.assert_not_awaited()
        self.probe.assert_not_awaited()
