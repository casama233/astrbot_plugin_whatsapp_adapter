"""Dependency provenance and process-local installation ownership.

The receipt is a completion marker, not an authenticity guarantee. npm ci owns
package integrity; this module detects stale inputs, missing packages and ABI
changes without reaching the network on every Gateway startup.
"""
from __future__ import annotations

import asyncio
import hashlib
import gc
import json
import os
import platform
import sys
import types
from pathlib import Path, PurePosixPath
from typing import Any

RECEIPT_NAME = ".astrbot-install.json"
# AstrBot unloads the plugin package on hot reload. Keep live child references
# outside that package so the next generation cannot overwrite their modules.
_STATE = sys.modules.setdefault(
    "_astrbot_whatsapp_dependency_ownership_v1",
    types.ModuleType("_astrbot_whatsapp_dependency_ownership_v1"),
)
if not hasattr(_STATE, "children"):
    _STATE.children = {}
    _STATE.locks = {}
    _STATE.legacy_adopted = False
# Added later than the attributes above: the module object may come from an
# older plugin generation that is still loaded.
if not hasattr(_STATE, "endpoints"):
    _STATE.endpoints = {}


def project_start_lock(project_dir: Path) -> asyncio.Lock:
    key = (str(project_dir.resolve()), asyncio.get_running_loop())
    return _STATE.locks.setdefault(key, asyncio.Lock())


def register_gateway_child(project_dir: Path, child: Any) -> None:
    key = str(project_dir.resolve())
    _STATE.children[key] = [p for p in _STATE.children.get(key, []) if p.returncode is None]
    _STATE.children[key].append(child)


def _endpoint(host: str, port: int) -> tuple[str, int]:
    return (str(host).strip("[]").lower(), int(port))


def _is_live(process: Any) -> bool:
    child = getattr(process, "process", None)
    return child is not None and child.returncode is None


def claim_gateway_endpoint(process: Any) -> None:
    """Record which managed Gateway serves an endpoint, across hot reloads."""
    # A second Gateway on a served endpoint exits as a duplicate.
    if gateway_endpoint_owner(process.host, process.port) is None:
        _STATE.endpoints[_endpoint(process.host, process.port)] = process


def gateway_endpoint_owner(host: str, port: int, *, include_legacy: bool = False) -> Any | None:
    """Return the live managed Gateway process that serves an endpoint, if any."""
    key = _endpoint(host, port)
    owner = _STATE.endpoints.get(key)
    if owner is not None and _is_live(owner):
        return owner
    _STATE.endpoints.pop(key, None)
    if not include_legacy:
        return None
    # Releases before this registry never claimed their endpoint.
    return next(
        (value for value in _gateway_processes()
         if not hasattr(value, "page_owned") and _is_live(value)
         and _endpoint(value.host, value.port) == key),
        None,
    )


def is_page_owned(process: Any) -> bool:
    """Tell whether an adapter may replace this Gateway.

    An adapter stops its own Gateway before it starts another one, so a live
    process from a release without the marker belongs to the management page.
    """
    return bool(getattr(process, "page_owned", True))


def orphaned_gateway_children(project_dir: Path) -> list[Any]:
    """Return live Gateway children whose GatewayProcess no longer exists.

    An unloaded plugin instance can be collected while its child still runs.
    The credential is gone with it, so nothing can use or stop that Gateway.
    """
    live = [p for p in _STATE.children.get(str(project_dir.resolve()), []) if p.returncode is None]
    if not live:
        return []
    owned = {id(getattr(value, "process", None)) for value in _gateway_processes()}
    return [child for child in live if id(child) not in owned]


async def stop_orphaned_gateways(project_dir: Path) -> None:
    for child in orphaned_gateway_children(project_dir):
        for stop in (child.terminate, child.kill):
            try:
                stop()
                await asyncio.wait_for(child.wait(), timeout=10)
                break
            except ProcessLookupError:
                break
            except asyncio.TimeoutError:
                continue


def _gateway_processes() -> list[Any]:
    """Find this plugin's GatewayProcess instances of every loaded generation."""
    return [
        value for value in gc.get_objects()
        if type(value).__name__ == "GatewayProcess"
        and type(value).__module__.endswith("whatsapp_client")
    ]


def _adopt_legacy_children() -> None:
    if _STATE.legacy_adopted:
        return
    # One-time migration for live GatewayProcess instances created before the
    # ownership registry existed. Inspect only this plugin's concrete class.
    for value in _gateway_processes():
        attributes = vars(value)
        child = attributes.get("process")
        script = attributes.get("script_path")
        if child is not None and child.returncode is None and isinstance(script, Path):
            register_gateway_child(script.parent.parent, child)
    _STATE.legacy_adopted = True


def assert_dependency_directory_idle(project_dir: Path) -> None:
    _adopt_legacy_children()
    key = str(project_dir.resolve())
    children = [p for p in _STATE.children.get(key, []) if p.returncode is None]
    _STATE.children[key] = children
    if children:
        raise RuntimeError(
            "Gateway dependencies changed while another managed Gateway is running; "
            "stop all WhatsApp Gateway instances or restart AstrBot before retrying. "
            "Existing node_modules has not been modified."
        )


def dependency_fingerprint(project_dir: Path) -> str:
    digest = hashlib.sha256()
    for relative in ("package.json", "package-lock.json", "scripts/patch-baileys-ephemeral.mjs"):
        content = (project_dir / relative).read_bytes().replace(b"\r\n", b"\n")
        digest.update(relative.encode() + b"\0" + content + b"\0")
    return digest.hexdigest()


def host_identity() -> dict[str, str]:
    return {"os": sys.platform, "machine": platform.machine().lower()}


def installed_tree_matches(project_dir: Path) -> bool:
    """Check every locked installed package, not a hand-picked dependency list.

    Absent optional packages are allowed (native packages are platform-specific).
    If an optional package is installed, its version must still match the lock.
    npm ci and the runtime import smoke test validate the optional/native graph.
    """
    try:
        manifest = json.loads((project_dir / "package.json").read_text(encoding="utf-8-sig"))
        lock = json.loads((project_dir / "package-lock.json").read_text(encoding="utf-8-sig"))
        packages = lock["packages"]
        if not isinstance(packages, dict) or not packages:
            return False
        root = packages[""]
        for field in ("dependencies", "optionalDependencies", "devDependencies"):
            if manifest.get(field, {}) != root.get(field, {}):
                return False
        for name in manifest.get("dependencies", {}):
            if f"node_modules/{name}" not in packages:
                return False
        checked = 0
        for relative, desired in packages.items():
            if relative == "":
                continue
            parts = PurePosixPath(relative).parts
            if (
                not parts or parts[0] != "node_modules" or ".." in parts
                or "\\" in relative or ":" in relative or not isinstance(desired, dict)
                or desired.get("link")
            ):
                return False
            if desired.get("dev"):
                continue
            package = project_dir.joinpath(*parts, "package.json")
            if not package.exists() and (desired.get("optional") or desired.get("devOptional")):
                continue
            installed = json.loads(package.read_text(encoding="utf-8-sig"))
            if not desired.get("version") or installed.get("version") != desired["version"]:
                return False
            checked += 1
        return checked > 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def dependencies_current(project_dir: Path, node_identity: dict[str, Any] | None = None) -> bool:
    try:
        receipt = json.loads((project_dir / "node_modules" / RECEIPT_NAME).read_text(encoding="utf-8"))
        return bool(
            receipt.get("schema") == 1
            and receipt.get("fingerprint") == dependency_fingerprint(project_dir)
            and receipt.get("host") == host_identity()
            and isinstance(receipt.get("node"), dict)
            and (node_identity is None or receipt["node"] == node_identity)
            and installed_tree_matches(project_dir)
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def record_dependency_install(project_dir: Path, node_identity: dict[str, Any], fingerprint: str) -> None:
    if dependency_fingerprint(project_dir) != fingerprint or not installed_tree_matches(project_dir):
        raise RuntimeError("Dependency inputs changed during installation or the installed tree is incomplete")
    target = project_dir / "node_modules" / RECEIPT_NAME
    payload = {"schema": 1, "fingerprint": fingerprint, "host": host_identity(), "node": node_identity}
    # This method is called only after npm, the Baileys patch and imports pass.
    temporary = target.with_name(f"{target.name}.tmp-{os.getpid()}")
    try:
        temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
