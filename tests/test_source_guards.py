"""Cheap source lint for invariants that have no runtime seam to test.

Behaviour belongs in behaviour tests. Only patterns that must never appear
(credential logging, HTML sinks, modal confirms, source execution) and a few
structural anchors whose absence would silently disable those checks live here.
"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


class SourceGuardTests(unittest.TestCase):
    def test_forbidden_patterns(self) -> None:
        forbidden = {
            "gateway/whatsapp-gateway-impl.mjs": [
                # Pairing phone numbers / codes and proxy credentials never reach logs.
                r"log\.(?:info|warn|error)\(\s*\{[^}]*phone",
                r"log\.(?:info|warn|error)\(\s*\{\s*proxyUrl",
                # Proxy settings come only from the credential-safe compatibility layer.
                r"process\.env\.(?:HTTPS_PROXY|HTTP_PROXY)",
            ],
            "pages/whatsapp-login/app.js": [
                r"window\.confirm|\bconfirm\s*\(",
                r"\.innerHTML\b|\.outerHTML\b|document\.write\s*\(",
            ],
            "pages/whatsapp-login/sandbox-confirm.js": [
                r"window\.confirm\s*=", r"queueMicrotask", r"addEventListener",
            ],
            # A WhatsApp group role must not become an AstrBot admin role.
            "whatsapp_adapter.py": [r"(?m)^\s*event\.role\s*="],
            "main.py": [r"whatsapp_create_sticker"],
        }
        for relative, patterns in forbidden.items():
            source = _read(relative)
            for pattern in patterns:
                with self.subTest(file=relative, pattern=pattern):
                    self.assertIsNone(re.search(pattern, source))

        # Public classes are plain code: no exec/compile, no class monkeypatching,
        # no duplicate method definitions.
        patched_classes = {"WhatsAppPlatformAdapter", "WhatsAppMessageEvent", "GatewayProcess", "WhatsAppGatewayClient"}
        for relative, class_name in [("whatsapp_adapter.py", "WhatsAppPlatformAdapter"),
                                     ("whatsapp_event.py", "WhatsAppMessageEvent"),
                                     ("whatsapp_client.py", "GatewayProcess")]:
            tree = ast.parse(_read(relative))
            with self.subTest(file=relative):
                classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name]
                self.assertEqual(len(classes), 1)
                calls = {node.func.id for node in ast.walk(tree)
                         if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
                self.assertFalse(calls & {"exec", "compile"})
                patched = [target.value.id for node in ast.walk(tree) if isinstance(node, ast.Assign)
                           for target in node.targets
                           if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)]
                self.assertFalse(set(patched) & patched_classes)
                methods = [node.name for node in classes[0].body
                           if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
                self.assertEqual(len(methods), len(set(methods)), "duplicate method implementation")
        security = ast.parse(_read("gateway_security.py"))
        self.assertFalse([node for node in ast.walk(security) if isinstance(node, ast.Attribute)
                          and node.attr == "create_subprocess_exec"])

    def test_required_anchors(self) -> None:
        # The Gateway launcher only imports the canonical implementation.
        self.assertEqual(_read("gateway/whatsapp-gateway.mjs").strip(), 'import "./whatsapp-gateway-impl.mjs";')

        # GatewayProcess has exactly one process spawn.
        client = ast.parse(_read("whatsapp_client.py"))
        start = next(node for node in ast.walk(client)
                     if isinstance(node, ast.AsyncFunctionDef) and node.name == "_start_unlocked")
        spawns = [node for node in ast.walk(start) if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Attribute) and node.func.attr == "create_subprocess_exec"]
        self.assertEqual(len(spawns), 1)

        gateway = _read("gateway/whatsapp-gateway-impl.mjs")
        for anchor in ("normalizePairingPhone(body.phone)", "pairingCodePolicy.begin()",
                       "buildWhatsAppProxyConfig()", "...whatsappProxySocketOptions"):
            with self.subTest(anchor=anchor):
                self.assertIn(anchor, gateway)

        # The update page confirms in two steps and submits the exact candidate.
        app = _read("pages/whatsapp-login/app.js")
        for anchor in ("createTwoStepGate", "release.candidateToken", "candidateToken,",
                       "expectedVersion: latest", 'apiPost("update/install"', "cloneNode(true)", "replaceChildren"):
            with self.subTest(anchor=anchor):
                self.assertIn(anchor, app)
        self.assertIn("harmless no-op", _read("pages/whatsapp-login/sandbox-confirm.js"))

        main = _read("main.py")
        for name in ("whatsapp_create_poll", "whatsapp_share_contact", "whatsapp_create_event"):
            with self.subTest(tool=name):
                self.assertIn(f'@filter.llm_tool(name="{name}")', main)
        self.assertIn("options(array[string])", main)


if __name__ == "__main__":
    unittest.main()
