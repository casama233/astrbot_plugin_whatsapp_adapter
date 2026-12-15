"""Execute main.py's install endpoint against a synthetic update state."""
from __future__ import annotations

import ast
import asyncio
import sys
import time
import types
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, Mock

sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))

from plugin_updater import PluginUpdateError, ReleaseDetails, _candidate_token, is_newer_version  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _release_state(version: str = "9.9.9") -> dict:
    identity = {"version": version, "releaseId": 11, "assetId": 22,
                "assetDigest": "sha256:" + "a" * 64, "targetCommitish": "f" * 40}
    token = _candidate_token(
        version=version, release_id=11, asset_id=22, asset_digest="a" * 64, target_commitish="f" * 40,
    )
    return {**identity, "tagName": f"v{version}", "downloadUrl": "https://github.com/x/y.zip",
            "htmlUrl": "https://github.com/x/y",
            "assetName": "plugin.zip", "candidateToken": token}


class UpdateInstallRequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        method = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == "page_update_install")
        unit = ast.fix_missing_locations(ast.Module(body=[
            ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), method,
        ], type_ignores=[]))
        self.request = types.SimpleNamespace(json=AsyncMock(return_value={}))
        self.acquire = Mock()
        env = {"request": self.request, "json_response": lambda data, **kwargs: (data, kwargs.get("status_code", 200)),
               "ReleaseDetails": ReleaseDetails, "PluginUpdateError": PluginUpdateError,
               "is_newer_version": is_newer_version, "PLUGIN_VERSION": "0.2.55",
               "acquire_update_transaction": self.acquire, "transaction_lock_active": lambda _path: False,
               "_UPDATE_CANDIDATE_MAX_AGE_SECONDS": 15 * 60, "time": time, "uuid": uuid, "asyncio": asyncio}
        exec(compile(unit, str(ROOT / "main.py"), "exec"), env)
        self.state = {"phase": "available", "checkedAt": time.time(), "release": _release_state()}
        self.written = []
        self.page = types.SimpleNamespace(
            _update_lock=asyncio.Lock(), _update_task=None, _perform_update=AsyncMock(),
            _update_operation_active=lambda: False, _local_update_task_active=lambda: False,
            _update_lock_path=lambda: ROOT / "unused.lock", _read_update_state=lambda: self.state,
            _write_update_state=lambda state: self.written.append(state) or state,
            _update_payload=lambda state: {"state": state},
        )
        self.install = types.MethodType(env["page_update_install"], self.page)

    async def _post(self, body):
        self.request.json.return_value = body
        return await self.install()

    def _candidate(self, **overrides):
        release = self.state["release"]
        return {"candidateToken": release["candidateToken"], "expectedVersion": release["version"], **overrides}

    async def test_the_confirmed_candidate_is_installed(self) -> None:
        for expected in ("9.9.9", "v9.9.9"):
            with self.subTest(expected=expected):
                self.written.clear()
                self.page._perform_update.reset_mock()
                _body, status = await self._post(self._candidate(expectedVersion=expected))
                self.assertEqual(status, 202)
                await self.page._update_task
                release, transaction_id = self.page._perform_update.await_args.args
                self.assertEqual(release.version, "9.9.9")
                self.assertEqual(release.candidate_token, self.state["release"]["candidateToken"])
                self.assertEqual(self.written[-1]["phase"], "queued")
                self.assertEqual(self.written[-1]["transactionId"], transaction_id)
                self.acquire.assert_called_with(ROOT / "unused.lock", transaction_id)

    async def test_requests_that_do_not_name_the_current_candidate_are_refused(self) -> None:
        other_token = _release_state("9.9.8")["candidateToken"]
        for body in (
            {},
            [],
            {"expectedVersion": "9.9.9"},
            {"candidateToken": self.state["release"]["candidateToken"]},
            self._candidate(candidateToken=other_token),
            self._candidate(expectedVersion="9.9.8"),
        ):
            with self.subTest(body=body):
                _body, status = await self._post(body)
                self.assertIn(status, {400, 409})
        self.page._perform_update.assert_not_called()
        self.acquire.assert_not_called()
        self.assertEqual(self.written, [])

    async def test_stale_or_superseded_candidates_are_refused(self) -> None:
        for state in (
            {**self.state, "checkedAt": time.time() - 16 * 60},
            {**self.state, "checkedAt": None},
            {**self.state, "phase": "check_failed"},
            {**self.state, "release": {**self.state["release"], "assetId": 23}},  # token no longer matches
            {"phase": "available", "checkedAt": time.time(), "release": _release_state("0.2.55")},
        ):
            with self.subTest(state=state):
                self.state = state
                body = {"candidateToken": state["release"]["candidateToken"],
                        "expectedVersion": state["release"]["version"]}
                _body, status = await self._post(body)
                self.assertEqual(status, 409)
        self.page._perform_update.assert_not_called()
        self.acquire.assert_not_called()


class UpdateStorageLocationTests(unittest.TestCase):
    def test_staging_and_backups_live_outside_the_plugin_scan_directory(self) -> None:
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        names = {"_update_storage_root", "_update_work_root", "_update_backup_root"}
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "WhatsAppAdapterPlugin")
        methods = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name in names]
        self.assertEqual({node.name for node in methods}, names)
        unit = ast.fix_missing_locations(ast.Module(body=[
            ast.ClassDef(name="Plugin", bases=[], keywords=[], body=methods, decorator_list=[]),
        ], type_ignores=[]))
        plugins = Path("/data/plugins")
        env = {"Path": Path, "PLUGIN_DIR": plugins / "astrbot_plugin_whatsapp_adapter",
               "PLUGIN_NAME": "astrbot_plugin_whatsapp_adapter"}
        exec(compile(unit, str(ROOT / "main.py"), "exec"), env)
        plugin = env["Plugin"]()
        for root in (plugin._update_work_root(), plugin._update_backup_root()):
            with self.subTest(root=root):
                self.assertFalse(root.is_relative_to(plugins))
                self.assertEqual(root.name, "astrbot_plugin_whatsapp_adapter")
        self.assertNotEqual(plugin._update_work_root(), plugin._update_backup_root())


if __name__ == "__main__":
    unittest.main()
