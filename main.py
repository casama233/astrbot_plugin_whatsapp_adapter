from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from astrbot import logger
from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from .whatsapp_web import json_response, request

from .gateway_dependencies import gateway_endpoint_owner
from .gateway_security import bind_gateway_client
from .gateway_runtime import inspect_gateway_requirements, prepare_staged_plugin
from .whatsapp_diagnostics import diagnostic_snapshot
from .update_lifecycle import await_update_operation

try:
    from astrbot.core.utils.astrbot_path import (
        get_astrbot_data_path as _get_astrbot_data_path,
    )
except ImportError:
    _get_astrbot_data_path = None

from .plugin_updater import (
    PluginUpdateError,
    ReleaseDetails,
    acquire_update_transaction,
    atomic_swap_plugin,
    download_release_archive,
    extract_validated_release,
    fetch_latest_release,
    is_newer_version,
    recover_stale_update_transaction,
    release_update_transaction,
    restore_plugin_backup,
    transaction_lock_active,
    validate_python_requirements_unchanged,
)
from .whatsapp_adapter import BASE_GATEWAY_CONFIG, WhatsAppPlatformAdapter
from .whatsapp_client import (
    GatewayProcess,
    WhatsAppGatewayClient,
    WhatsAppGatewayError,
)
from .whatsapp_config_policy import (
    set_runtime_plugin_defaults,
    set_runtime_wake_prefixes,
)
from .whatsapp_config_migration import migrate_plugin_configuration
from .whatsapp_ai_tools import (
    WhatsAppToolRejected,
    create_event,
    create_poll,
    share_contact,
)

PLUGIN_NAME = "astrbot_plugin_whatsapp_adapter"
PLUGIN_VERSION = "0.2.56"
PLUGIN_DIR = Path(__file__).resolve().parent
_UPDATE_BUSY_PHASES = {
    "queued",
    "checking",
    "downloading",
    "validating",
    "installing_dependencies",
    "quiescing",
    "installing",
    "reloading",
    "health_checking",
    "rolling_back",
}
_UPDATE_CANDIDATE_MAX_AGE_SECONDS = 15 * 60
_PAIR_CODE_ERROR_MESSAGES = {
    409: "当前 WhatsApp 已登录，无需再生成配对码。",
    429: "配对码请求过于频繁，请稍后再试。",
    501: "当前 Gateway 运行环境不支持手机号配对码。",
    503: "WhatsApp 登录连接尚未准备好，请等待二维码出现或重建登录会话。",
}


@register(
    PLUGIN_NAME,
    "casama233",
    "WhatsApp Web platform adapter backed by a local Gateway process.",
    PLUGIN_VERSION,
)
class WhatsAppAdapterPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self._config_store = config
        self._config_migration_state: dict[str, Any] = {}
        self.config = {**BASE_GATEWAY_CONFIG, **(dict(config or {}))}
        self._sync_runtime_policy()
        self.page_client = WhatsAppGatewayClient(self._base_url)
        self.page_gateway_process: GatewayProcess | None = None
        self._unloaded = False
        self._runtime_lock = asyncio.Lock()
        self._page_gateway_lock = asyncio.Lock()
        self._update_lock = asyncio.Lock()
        self._update_task: asyncio.Task[None] | None = None
        self._latest_release_cache: ReleaseDetails | None = None
        self._latest_release_checked_at = 0.0
        self._recover_interrupted_update_state()
        logger.info(
            "WhatsApp adapter plugin loaded: gateway=%s auto_start=%s auth_dir=%s log_level=%s",
            self._base_url,
            bool(self.config.get("auto_start_gateway", True)),
            str(self._auth_dir()),
            self.config.get("log_level"),
        )

        context.register_web_api(
            f"/{PLUGIN_NAME}/runtime",
            self.page_runtime,
            ["GET"],
            "WhatsApp Gateway runtime requirements",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/diagnostics", self.page_diagnostics, ["GET"],
            "Sanitized WhatsApp runtime diagnostics",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/status",
            self.page_status,
            ["GET"],
            "WhatsApp Gateway status",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/qr",
            self.page_qr,
            ["GET"],
            "WhatsApp login QR",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/pair-code",
            self.page_pair_code,
            ["POST"],
            "Generate a WhatsApp phone pairing code through the authenticated Dashboard API",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/restart",
            self.page_restart,
            ["POST"],
            "Restart WhatsApp Gateway socket",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/logout",
            self.page_logout,
            ["POST"],
            "Logout WhatsApp Web session",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/session/reset",
            self.page_reset_session,
            ["POST"],
            "Reset invalid WhatsApp Web session and generate a fresh QR",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/update/status",
            self.page_update_status,
            ["GET"],
            "WhatsApp adapter independent update status",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/update/check",
            self.page_update_check,
            ["POST"],
            "Check GitHub Releases independently of the plugin marketplace",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/update/install",
            self.page_update_install,
            ["POST"],
            "Install one explicitly confirmed WhatsApp adapter GitHub Release candidate",
        )

        from .whatsapp_adapter import (  # noqa: F401
            WhatsAppPlatformAdapter,
            patch_platform_manager_hot_reload,
        )
        from .whatsapp_components import (  # noqa: F401
            WhatsAppButton,
            WhatsAppButtons,
            WhatsAppEdit,
            WhatsAppList,
            WhatsAppListRow,
            WhatsAppListSection,
            WhatsAppPoll,
        )

        patch_platform_manager_hot_reload()

    @property
    def _base_url(self) -> str:
        return f"http://{self.config['gateway_host']}:{int(self.config['gateway_port'])}"

    @filter.llm_tool(name="whatsapp_create_poll")
    async def whatsapp_create_poll(
        self,
        event: AstrMessageEvent,
        question: str,
        options: list[str],
        selectable_count: int = 1,
    ) -> str:
        """在当前 WhatsApp 会话发送原生投票；不得用于其他平台或指定其他收件人。

        Args:
            question(string): 投票问题，最多 255 个字符。
            options(array[string]): 2 到 12 个不重复的投票选项。
            selectable_count(number): 每人可选数量；1 为单选，0 为多选。
        """
        try:
            await create_poll(event, question, options, selectable_count)
        except WhatsAppToolRejected as exc:
            return f"拒绝发送 WhatsApp 投票：{exc}"
        return "已在当前 WhatsApp 会话发送原生投票。"

    @filter.llm_tool(name="whatsapp_share_contact")
    async def whatsapp_share_contact(
        self,
        event: AstrMessageEvent,
        display_name: str,
        phone_number: str,
        organization: str = "",
    ) -> str:
        """在当前 WhatsApp 会话分享一个原生联系人名片；不会更改收件会话。

        Args:
            display_name(string): 联系人的显示姓名。
            phone_number(string): 含国家或地区代码的电话号码，例如 +85212345678。
            organization(string): 可选的公司或组织名称。
        """
        try:
            await share_contact(
                event,
                display_name,
                phone_number,
                organization,
            )
        except WhatsAppToolRejected as exc:
            return f"拒绝分享 WhatsApp 联系人：{exc}"
        return "已在当前 WhatsApp 会话分享原生联系人名片。"

    @filter.llm_tool(name="whatsapp_create_event")
    async def whatsapp_create_event(
        self,
        event: AstrMessageEvent,
        name: str,
        start_time: str,
        end_time: str = "",
        description: str = "",
        location_name: str = "",
        location_address: str = "",
        extra_guests_allowed: bool = False,
    ) -> str:
        """在当前 WhatsApp 会话建立原生活动；时间必须包含明确时区。

        Args:
            name(string): 活动名称。
            start_time(string): 含时区的 ISO 8601 开始时间，例如 2026-08-15T09:00:00+08:00。
            end_time(string): 可选的含时区 ISO 8601 结束时间，必须晚于开始时间。
            description(string): 可选的活动说明。
            location_name(string): 可选的地点名称。
            location_address(string): 可选的地点地址。
            extra_guests_allowed(boolean): 是否允许参与者携带额外来宾。
        """
        try:
            await create_event(
                event,
                name,
                start_time,
                end_time,
                description,
                location_name,
                location_address,
                extra_guests_allowed,
            )
        except WhatsAppToolRejected as exc:
            return f"拒绝建立 WhatsApp 活动：{exc}"
        return "已在当前 WhatsApp 会话建立原生活动。"

    def _page_adapter(self, instance_id: str | None) -> WhatsAppPlatformAdapter | None:
        if instance_id is None:
            return None
        if not isinstance(instance_id, str) or not instance_id:
            raise WhatsAppGatewayError("Invalid WhatsApp instance ID", status_code=400)
        from .whatsapp_adapter import get_active_whatsapp_adapters

        matches = [
            adapter for adapter in get_active_whatsapp_adapters()
            if str(adapter.config.get("id") or "whatsapp") == instance_id
        ]
        if len(matches) != 1:
            raise WhatsAppGatewayError("WhatsApp instance is not available", status_code=404)
        return matches[0]

    async def _page_gateway_client(self, instance_id: str | None) -> WhatsAppGatewayClient:
        adapter = self._page_adapter(instance_id)
        if adapter is not None:
            return adapter.client
        await self._ensure_page_gateway()
        return self.page_client

    def _management_scope(self, adapter: WhatsAppPlatformAdapter | None = None) -> dict[str, Any]:
        from .whatsapp_adapter import get_active_whatsapp_adapters
        accounts = []
        default_target = None
        for active in get_active_whatsapp_adapters():
            endpoint = active.client.base_url
            instance_id = str(active.config.get("id") or "whatsapp")
            accounts.append({"instanceId": instance_id, "endpoint": endpoint,
                             "managed": bool(active.config.get("auto_start_gateway", True))})
            if endpoint == self._base_url:
                default_target = instance_id
        return {
            "endpoint": adapter.client.base_url if adapter is not None else self._base_url,
            "basePort": int(self.config["gateway_port"]),
            "targetInstanceId": str(adapter.config.get("id") or "whatsapp") if adapter is not None else default_target,
            "defaultInstanceId": default_target,
            "accounts": sorted(accounts, key=lambda account: account["instanceId"]),
        }

    async def page_diagnostics(self):
        from .whatsapp_adapter import get_active_whatsapp_adapters
        from .whatsapp_config_policy import extract_plugin_defaults
        try:
            from astrbot.core.config.default import VERSION as astrbot_version
        except ImportError:
            astrbot_version = None
        runtime = await self._runtime_requirements()
        self._bind_page_client_to_managed_gateway()
        try:
            status = await asyncio.wait_for(self.page_client.status(), timeout=3)
        except Exception as exc:
            status = {"error": str(exc)}
        defaults = extract_plugin_defaults(self.config)
        configurations = [{"instanceId": "plugin", "config": defaults,
                           "sources": {key: "plugin_default" for key in defaults}}]
        from .gateway_security import _token_for_client
        secrets = [_token_for_client(self.page_client), status.get("qr"), status.get("qrDataUrl"),
                   status.get("pairCode"), status.get("pairingCode")]
        adopted = self._config_migration_state.get("adopted_plugin_values", {})
        for key, value in defaults.items():
            if key in adopted and adopted[key] == value:
                configurations[0]["sources"][key] = "migrated_plugin"
        for adapter in get_active_whatsapp_adapters():
            configurations.append({"instanceId": str(adapter.config.get("id") or "whatsapp"),
                                   "config": adapter.config, "sources": getattr(adapter, "_config_sources", {})})
            for key, value in adopted.items():
                if configurations[-1]["sources"].get(key) == "plugin_default" and adapter.config.get(key) == value:
                    configurations[-1]["sources"] = {**configurations[-1]["sources"], key: "migrated_plugin"}
            secrets.append(_token_for_client(adapter.client))
        snapshot = await asyncio.to_thread(diagnostic_snapshot, PLUGIN_DIR, PLUGIN_VERSION,
            astrbot_version, runtime, status, self._management_scope(), configurations,
            self._config_migration_state, secrets)
        return json_response(snapshot)

    async def page_runtime(self):
        try:
            adapter = self._page_adapter(request.query.get("instanceId"))
        except WhatsAppGatewayError as exc:
            return json_response({"ok": False, "error": str(exc)}, status_code=exc.status_code or 400)
        try:
            return json_response(await self._runtime_requirements(adapter))
        except Exception as exc:
            logger.warning("WhatsApp 管理页运行环境检测失败: %s", exc)
            return json_response(
                {"ok": False, "ready": False, "error": str(exc)},
                status_code=503,
            )

    async def page_status(self):
        try:
            adapter = self._page_adapter(request.query.get("instanceId"))
        except WhatsAppGatewayError as exc:
            return json_response({"ok": False, "error": str(exc)}, status_code=exc.status_code or 400)

        probe_runtime = request.query.get("runtime") != "0"
        runtime = {"runtimeRequirements": {"ok": False, "ready": False}} if probe_runtime else {}
        endpoint = adapter.client.base_url if adapter is not None else self._base_url
        try:
            if probe_runtime:
                runtime["runtimeRequirements"] = await self._runtime_requirements(adapter)
            client = adapter.client if adapter is not None else await self._page_gateway_client(None)
            status = await client.status()
            status["baseUrl"] = endpoint
            status["plugin"] = PLUGIN_NAME
            # Gateway liveness and WhatsApp login readiness are separate signals.
            status["gatewayHealthy"] = bool(status.get("ok", True)) and status.get("status") not in {"error", "stopping"}
            status["configuredAuthDir"] = str(adapter._auth_dir() if adapter is not None else self._auth_dir())
            status["runtimeProfile"] = self._runtime_profile(adapter)
            status.update(runtime)
            status["scope"] = self._management_scope(adapter)
            logger.debug("WhatsApp 管理页状态请求: %s", self._safe_status(status))
            return json_response(status)
        except Exception as exc:
            logger.warning("WhatsApp 管理页状态获取失败: %s", exc)
            return json_response(
                {
                    "ok": False,
                    "error": str(exc),
                    "baseUrl": endpoint,
                    **runtime,
                },
                status_code=503,
            )

    async def page_qr(self):
        try:
            client = await self._page_gateway_client(request.query.get("instanceId"))
            qr = await client.qr()
            logger.debug(
                "WhatsApp plugin page QR requested: ready=%s status=%s has_qr=%s",
                qr.get("ready"),
                qr.get("status"),
                bool(qr.get("qr") or qr.get("qrDataUrl")),
            )
            return json_response(qr, headers={"Cache-Control": "no-store"})
        except Exception as exc:
            logger.warning("WhatsApp 管理页 QR 获取失败: %s", exc)
            status_code = exc.status_code if isinstance(exc, WhatsAppGatewayError) else None
            return json_response(
                {"ok": False, "error": str(exc), "baseUrl": self._base_url},
                status_code=status_code if status_code in (400, 404) else 503,
            )

    async def page_pair_code(self):
        """Generate a pairing code without logging the phone number or code."""
        try:
            payload = await request.json(default={})
            if not isinstance(payload, dict):
                return json_response(
                    {"ok": False, "error": "请求数据必须是 JSON 对象。"},
                    status_code=400,
                )
            phone = payload.get("phone")
            if not isinstance(phone, str) or not re.fullmatch(
                r"\+?[1-9][0-9]{6,14}",
                phone,
            ):
                return json_response(
                    {
                        "ok": False,
                        "error": "手机号必须包含国家或地区代码，并使用 7 到 15 位数字。",
                    },
                    status_code=400,
                )

            await self._ensure_page_gateway()
            result = await self.page_client.pair_code(phone)
            code = result.get("code")
            if not isinstance(code, str) or not re.fullmatch(
                r"[A-Za-z0-9-]{4,32}",
                code,
            ):
                logger.warning("WhatsApp Gateway returned an invalid pairing-code response")
                return json_response(
                    {"ok": False, "error": "Gateway 未返回有效配对码。"},
                    status_code=502,
                )
            logger.info("WhatsApp 手机号配对码已安全生成")
            return json_response({"ok": True, "code": code})
        except WhatsAppGatewayError as exc:
            gateway_status = int(exc.status_code or 0)
            status_code = gateway_status if gateway_status in _PAIR_CODE_ERROR_MESSAGES else 502
            logger.warning(
                "WhatsApp 手机号配对码生成失败: gateway_status=%s",
                gateway_status or "unknown",
            )
            return json_response(
                {
                    "ok": False,
                    "error": _PAIR_CODE_ERROR_MESSAGES.get(
                        status_code,
                        "Gateway 暂时无法生成配对码，请稍后重试。",
                    ),
                },
                status_code=status_code,
            )
        except Exception:
            logger.warning("WhatsApp 手机号配对码请求处理失败")
            return json_response(
                {"ok": False, "error": "配对码请求处理失败，请稍后重试。"},
                status_code=503,
            )

    async def page_restart(self):
        try:
            payload = await request.json(default={})
            if not isinstance(payload, dict):
                return json_response({"ok": False, "error": "请求数据必须是 JSON 对象。"}, status_code=400)
            refresh_qr = payload.get("refreshQr", False)
            if not isinstance(refresh_qr, bool):
                return json_response({"ok": False, "error": "refreshQr 必须是布尔值。"}, status_code=400)
            client = await self._page_gateway_client(payload.get("instanceId"))
            logger.info("WhatsApp Gateway %s请求（来自管理页）", "刷新二维码" if refresh_qr else "重启")
            return json_response(await client.restart(
                expected_generation=payload.get("expectedGeneration"), refresh_qr=refresh_qr,
            ))
        except WhatsAppGatewayError as exc:
            status = int(exc.status_code or 0)
            return json_response({"ok": False, "error": str(exc)}, status_code=status if 400 <= status < 500 else 502)
        except Exception as exc:
            logger.warning("WhatsApp Gateway 重启失败（管理页）: %s", exc)
            return json_response(
                {"ok": False, "error": str(exc), "baseUrl": self._base_url},
                status_code=503,
            )

    async def page_logout(self):
        try:
            await self._ensure_page_gateway()
            logger.info("WhatsApp Gateway 登出（来自管理页）")
            return json_response(await self.page_client.logout())
        except Exception as exc:
            logger.warning("WhatsApp Gateway 登出失败（管理页）: %s", exc)
            return json_response(
                {"ok": False, "error": str(exc), "baseUrl": self._base_url},
                status_code=503,
            )

    async def page_reset_session(self):
        try:
            await self._ensure_page_gateway()
            logger.info("WhatsApp 登录 session 重建（来自管理页）")
            return json_response(await self.page_client.reset_session())
        except Exception as exc:
            logger.warning("WhatsApp 登录 session 重建失败（管理页）: %s", exc)
            return json_response(
                {"ok": False, "error": str(exc), "baseUrl": self._base_url},
                status_code=503,
            )

    async def page_update_status(self):
        state = self._read_update_state()
        try:
            state_age = time.time() - float(state.get("updatedAt") or 0)
        except (TypeError, ValueError):
            state_age = float("inf")
        if (
            state.get("phase") in _UPDATE_BUSY_PHASES
            and not self._update_operation_active()
            and state_age > 180
        ):
            state = self._write_update_state(
                {
                    **state,
                    "phase": "failed",
                    "message": "上次更新 transaction 已中断；保留的 backup 不会自动删除。请重新检查更新。",
                    "error": "update transaction interrupted",
                    "failedAt": time.time(),
                }
            )
        return json_response(self._update_payload(state))

    async def page_update_check(self):
        if self._update_operation_active():
            return json_response(
                self._update_payload(self._read_update_state()),
                status_code=409,
            )
        async with self._update_lock:
            if self._local_update_task_active() or transaction_lock_active(self._update_lock_path()):
                return json_response(
                    self._update_payload(self._read_update_state()),
                    status_code=409,
                )
            self._write_update_state(
                {
                    "schemaVersion": 2,
                    "phase": "checking",
                    "message": "正在检查 GitHub Release 与正式 artifact digest…",
                    "startedAt": time.time(),
                }
            )
            try:
                release = await self._latest_release(force=True)
                available = is_newer_version(release.version, PLUGIN_VERSION)
                state = self._write_update_state(
                    {
                        "schemaVersion": 2,
                        "phase": "available" if available else "up_to_date",
                        "message": (
                            f"发现可验证更新 v{release.version}"
                            if available
                            else f"当前已是最新版本 v{PLUGIN_VERSION}"
                        ),
                        "checkedAt": time.time(),
                        "release": release.as_dict(),
                        "targetVersion": release.version,
                    }
                )
                return json_response(self._update_payload(state))
            except Exception as exc:
                message = self._safe_update_error(exc)
                logger.warning("WhatsApp 插件独立更新检查失败: %s", message)
                state = self._write_update_state(
                    {
                        "schemaVersion": 2,
                        "phase": "check_failed",
                        "message": message,
                        "error": message,
                        "checkedAt": time.time(),
                    }
                )
                return json_response(self._update_payload(state), status_code=503)

    async def page_update_install(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return json_response(
                {"ok": False, "message": "更新请求必须是 JSON 对象"},
                status_code=400,
            )
        candidate_token = str(payload.get("candidateToken") or "").strip()
        expected_version = str(payload.get("expectedVersion") or "").strip().removeprefix("v")
        if not candidate_token or not expected_version:
            return json_response(
                {"ok": False, "message": "缺少已确认的更新候选，请重新检查更新"},
                status_code=409,
            )
        if self._update_operation_active():
            return json_response(
                self._update_payload(self._read_update_state()),
                status_code=409,
            )

        async with self._update_lock:
            if self._local_update_task_active() or transaction_lock_active(self._update_lock_path()):
                return json_response(
                    self._update_payload(self._read_update_state()),
                    status_code=409,
                )
            state = self._read_update_state()
            try:
                checked_at = float(state.get("checkedAt") or 0)
            except (TypeError, ValueError):
                checked_at = 0
            if not checked_at or time.time() - checked_at > _UPDATE_CANDIDATE_MAX_AGE_SECONDS:
                return json_response(
                    {"ok": False, "message": "更新候选已过期，请重新检查并确认"},
                    status_code=409,
                )
            try:
                release = ReleaseDetails.from_dict(state.get("release"))
            except PluginUpdateError as exc:
                return json_response(
                    {"ok": False, "message": str(exc)},
                    status_code=409,
                )
            if (
                release.candidate_token != candidate_token
                or release.version != expected_version
                or state.get("phase") != "available"
            ):
                return json_response(
                    {
                        "ok": False,
                        "message": "你确认的 Release 已不是当前候选；为避免误装其他版本，请重新检查更新。",
                    },
                    status_code=409,
                )
            if not is_newer_version(release.version, PLUGIN_VERSION):
                return json_response(
                    {"ok": False, "message": "该候选版本不高于当前版本"},
                    status_code=409,
                )

            transaction_id = uuid.uuid4().hex
            try:
                acquire_update_transaction(self._update_lock_path(), transaction_id)
            except PluginUpdateError as exc:
                return json_response(
                    {"ok": False, "message": str(exc)},
                    status_code=409,
                )
            queued = self._write_update_state(
                {
                    "schemaVersion": 2,
                    "phase": "queued",
                    "message": f"已锁定 v{release.version} 的 Release artifact，准备更新…",
                    "startedAt": time.time(),
                    "checkedAt": checked_at,
                    "transactionId": transaction_id,
                    "fromVersion": PLUGIN_VERSION,
                    "targetVersion": release.version,
                    "release": release.as_dict(),
                }
            )
            self._update_task = asyncio.create_task(
                self._perform_update(release, transaction_id)
            )
            return json_response(self._update_payload(queued), status_code=202)

    async def _perform_update(
        self,
        release: ReleaseDetails,
        transaction_id: str,
    ) -> None:
        async with self._update_lock:
            work_dir = self._update_work_root() / transaction_id
            backup_dir = self._update_backup_root() / f"v{PLUGIN_VERSION}-{transaction_id}"
            archive_path = work_dir / "release.zip"
            staged_dir = work_dir / "plugin"
            cutover_started = False
            try:
                if not is_newer_version(release.version, PLUGIN_VERSION):
                    raise PluginUpdateError("已锁定的候选版本不再高于当前版本")
                manager = getattr(self.context, "_star_manager", None)
                if manager is None or not hasattr(manager, "reload"):
                    raise PluginUpdateError("当前 AstrBot 未提供可用的插件重载接口")

                self._update_work_root().mkdir(parents=True, exist_ok=True)
                self._update_backup_root().mkdir(parents=True, exist_ok=True)
                work_dir.mkdir(parents=True, exist_ok=False)
                base_state = {
                    "schemaVersion": 2,
                    "transactionId": transaction_id,
                    "fromVersion": PLUGIN_VERSION,
                    "targetVersion": release.version,
                    "release": release.as_dict(),
                    "workDir": str(work_dir),
                    "backupDir": str(backup_dir),
                }

                self._write_update_state(
                    {
                        **base_state,
                        "phase": "downloading",
                        "message": f"正在下载并校验 v{release.version} 的正式 ZIP artifact…",
                        "startedAt": time.time(),
                    }
                )
                sha256 = await download_release_archive(
                    release.download_url,
                    archive_path,
                    expected_sha256=release.asset_digest,
                )

                self._write_update_state(
                    {
                        **base_state,
                        "phase": "validating",
                        "message": "正在验证 ZIP 路径、组件版本与 AstrBot 兼容范围…",
                        "sha256": sha256,
                    }
                )
                metadata = await await_update_operation(asyncio.to_thread(
                    extract_validated_release,
                    archive_path,
                    staged_dir,
                    expected_name=PLUGIN_NAME,
                    expected_version=release.version,
                ))
                valid, reason = manager._validate_astrbot_version_specifier(
                    metadata.get("astrbot_version")
                )
                if not valid:
                    raise PluginUpdateError(reason or "新版本不兼容当前 AstrBot")
                validate_python_requirements_unchanged(PLUGIN_DIR, staged_dir)

                self._write_update_state(
                    {
                        **base_state,
                        "phase": "installing_dependencies",
                        "message": "正在暂存 Node 依赖并执行本地语法预检…",
                        "sha256": sha256,
                    }
                )
                await self._prepare_staged_plugin(staged_dir)

                # From quiescing through health/rollback, cancellation is deferred.
                # The transaction remains owned until every filesystem worker and
                # runtime recovery has finished; never unlock a still-running swap.
                cutover_started = True
                await await_update_operation(self._commit_update(
                    manager, release, staged_dir, backup_dir, work_dir,
                    base_state=base_state, transaction_id=transaction_id, sha256=sha256,
                ))
            except asyncio.CancelledError:
                logger.warning("WhatsApp 更新收到取消请求，已完成受保护操作的收尾: %s", transaction_id)
                if cutover_started:
                    # _commit_update has already recorded completed/failed state.
                    # Do not overwrite its real outcome with a generic cancellation.
                    raise
                try:
                    self._write_update_state(
                        {
                            "schemaVersion": 2,
                            "phase": "failed",
                            "message": "更新任务被取消；未完成的 backup/work 目录已保留供恢复。",
                            "transactionId": transaction_id,
                            "targetVersion": release.version,
                            "release": release.as_dict(),
                            "failedAt": time.time(),
                        }
                    )
                except Exception:
                    pass
                raise
            except Exception as exc:
                message = self._safe_update_error(exc)
                logger.exception("WhatsApp 插件手动更新失败: %s", message)
                if not cutover_started and work_dir.exists():
                    await await_update_operation(asyncio.to_thread(shutil.rmtree, work_dir, True))
                try:
                    self._write_update_state(
                        {
                            "schemaVersion": 2,
                            "phase": "failed",
                            "message": message,
                            "error": message,
                            "transactionId": transaction_id,
                            "fromVersion": PLUGIN_VERSION,
                            "targetVersion": release.version,
                            "release": release.as_dict(),
                            "backupDir": str(backup_dir),
                            "failedAt": time.time(),
                        }
                    )
                except Exception as state_exc:
                    logger.error("更新失败状态无法写入: %s", state_exc)
            finally:
                release_update_transaction(self._update_lock_path(), transaction_id)

    async def _commit_update(
        self, manager, release, staged_dir, backup_dir, work_dir,
        *, base_state, transaction_id, sha256,
    ) -> None:
        from .whatsapp_adapter import get_active_whatsapp_adapters

        # terminate() removes these objects from the active registry. Keep strong
        # references BEFORE the first stop so partial quiescence is recoverable.
        adapters = list(get_active_whatsapp_adapters())
        adapter_ids = [str(adapter.meta().id) for adapter in adapters]
        connected_adapter_ids = await self._snapshot_connected_adapters(adapters)
        child = getattr(self.page_gateway_process, "process", None)
        page_was_ready = None
        if child is not None and child.returncode is None:
            page_was_ready = await self._gateway_was_ready(self.page_client)
        swapped = False
        try:
            self._write_update_state({
                **base_state, "phase": "quiescing", "sha256": sha256,
                "message": "验证通过，正在停止旧 Gateway 与 WhatsApp runtime…",
            })
            await self._quiesce_update_runtime(adapters)
            self._write_update_state({
                **base_state, "phase": "installing", "sha256": sha256,
                "message": "运行时已停止，正在切换插件目录并保留 rollback backup…",
            })
            swap_strategy = await asyncio.to_thread(
                atomic_swap_plugin, PLUGIN_DIR, staged_dir, backup_dir,
            )
            swapped = True
            try:
                self._write_update_state({
                    **base_state, "phase": "reloading", "sha256": sha256,
                    "swapStrategy": swap_strategy,
                    "message": f"v{release.version} 已切换，正在重载并执行健康闸门…",
                })
            except Exception as exc:
                logger.error("更新状态写入失败，但继续执行重载与健康检查: %s", exc)
            await self._reload_after_update(
                manager, release, backup_dir, work_dir,
                transaction_id=transaction_id, sha256=sha256, swap_strategy=swap_strategy,
                connected_adapter_ids=connected_adapter_ids,
                page_was_ready=page_was_ready,
            )
        except Exception as exc:
            message = self._safe_update_error(exc)
            if swapped:
                await self._rollback_update(
                    manager, release, backup_dir, work_dir,
                    transaction_id=transaction_id, reload_error=message,
                    connected_adapter_ids=connected_adapter_ids,
                    page_was_ready=page_was_ready,
                )
                return
            recovery_error = None
            try:
                await self._resume_quiesced_runtime(
                    adapter_ids, page_was_ready=page_was_ready, connected_adapter_ids=connected_adapter_ids,
                )
            except Exception as recovery_exc:
                recovery_error = self._safe_update_error(recovery_exc)
                logger.exception("更新失败后旧运行时恢复失败: %s", recovery_error)
            # Keep the staged files and any backup on failure for diagnosis.
            # A recovery failure must never be reported as restored successfully.
            try:
                self._write_update_state({
                    **base_state, "phase": "failed", "error": message,
                    "message": message if recovery_error is None else f"{message}；恢复失败：{recovery_error}",
                    "runtimeRestored": recovery_error is None,
                    "recoveryError": recovery_error, "failedAt": time.time(),
                })
            except Exception as state_exc:
                logger.error("更新失败状态无法写入: %s", state_exc)

    def _local_update_task_active(self) -> bool:
        return bool(self._update_task and not self._update_task.done())

    def _update_operation_active(self) -> bool:
        return (
            self._update_lock.locked()
            or self._local_update_task_active()
            or transaction_lock_active(self._update_lock_path())
        )

    async def _latest_release(self, *, force: bool = False) -> ReleaseDetails:
        if (
            not force
            and self._latest_release_cache is not None
            and time.monotonic() - self._latest_release_checked_at < 300
        ):
            return self._latest_release_cache
        release = await fetch_latest_release(PLUGIN_VERSION)
        self._latest_release_cache = release
        self._latest_release_checked_at = time.monotonic()
        return release

    async def _prepare_staged_plugin(self, staged_dir: Path) -> None:
        try:
            await prepare_staged_plugin(
                staged_dir, str(self.config.get("node_executable") or "node").strip(),
            )
        except RuntimeError as exc:
            raise PluginUpdateError(str(exc)) from exc

    async def _gateway_was_ready(self, client) -> bool:
        try:
            health = await asyncio.wait_for(client.health(), timeout=4)
            return health.get("ready") is True
        except Exception:
            return False

    async def _snapshot_connected_adapters(self, adapters) -> frozenset[str]:
        connected = await asyncio.gather(*(self._gateway_was_ready(adapter.client) for adapter in adapters))
        return frozenset(str(adapter.meta().id) for adapter, ready in zip(adapters, connected) if ready)

    async def _quiesce_update_runtime(self, adapters, *, page_owner=None) -> None:
        page_owner = page_owner if page_owner is not None else self
        errors: list[str] = []
        try:
            await page_owner.page_client.close()
        except Exception as exc:
            errors.append(f"page client: {exc}")
        if page_owner.page_gateway_process:
            try:
                await page_owner.page_gateway_process.stop()
            except Exception as exc:
                errors.append(f"page gateway: {exc}")
        for adapter in adapters:
            adapter_id = getattr(adapter.meta(), "id", None)
            try:
                try:
                    await adapter.terminate()
                finally:
                    # Native PlatformManager starts are not stored in _run_task.
                    # Stop its run/wrapper tasks too, but keep the instance so
                    # successful plugin reload can still replace its class.
                    pm = getattr(self.context, "platform_manager", None)
                    stop_tasks = getattr(pm, "_stop_platform_task", None)
                    if callable(stop_tasks):
                        await stop_tasks(adapter.client_self_id)
            except Exception as exc:
                errors.append(f"adapter {adapter_id}: {exc}")
        if errors:
            raise PluginUpdateError("无法安全停止旧运行时：" + "；".join(errors))

    async def _resume_quiesced_runtime(
        self, adapter_ids, *, page_was_ready: bool | None = None,
        connected_adapter_ids: frozenset[str] = frozenset(),
    ) -> None:
        pm = getattr(self.context, "platform_manager", None)
        errors = []
        for pid in adapter_ids:
            try:
                if pm is None or not callable(getattr(pm, "reload", None)):
                    raise RuntimeError("AstrBot platform restart interface unavailable")
                # Respect a concurrent disable/removal; never resurrect an account
                # the operator no longer wants enabled, or replay stale settings.
                config = next((c for c in pm.platforms_config
                               if c.get("id") == pid and c.get("type") == "whatsapp"), None)
                if config is None or not config.get("enable", False):
                    continue
                await pm.reload(dict(config))
                await self._verify_adapter_health(pid, require_ready=pid in connected_adapter_ids)
            except Exception as exc:
                errors.append(f"{pid}: {exc}")
        if page_was_ready is not None:
            try:
                await self._restore_update_page_gateway(self, require_ready=page_was_ready)
            except Exception as exc:
                errors.append(f"page gateway: {exc}")
        if errors:
            raise PluginUpdateError("无法恢复旧 WhatsApp 运行时：" + "；".join(errors))

    async def _restore_update_page_gateway(self, owner, *, require_ready: bool, attempts: int = 30) -> None:
        if owner is None:
            raise PluginUpdateError("管理页 Gateway 的插件实例未重新载入")
        await owner._ensure_page_gateway()
        for attempt in range(attempts):
            health = await asyncio.wait_for(owner.page_client.health(), timeout=4)
            if not require_ready or health.get("ready") is True:
                return
            if attempt + 1 < attempts:
                await asyncio.sleep(1)
        raise PluginUpdateError("page gateway: WhatsApp login did not reconnect")

    async def _verify_adapter_health(self, pid: str, *, attempts: int = 30, require_ready: bool = False) -> None:
        pm = getattr(self.context, "platform_manager", None)
        last_error: BaseException | None = None
        for attempt in range(attempts):
            inst = self.context.get_platform_inst(pid)
            run_task = getattr(inst, "_run_task", None)
            if run_task is None or run_task.done():
                tasks = getattr(pm, "_platform_tasks", {}).get(getattr(inst, "client_self_id", None))
                run_task = getattr(tasks, "run", None)
            if inst is None:
                last_error = RuntimeError("adapter instance missing")
            elif run_task is None or run_task.done():
                last_error = RuntimeError("adapter run task is not active")
            else:
                try:
                    health = await asyncio.wait_for(inst.client.health(), timeout=4)
                    if not require_ready or health.get("ready") is True:
                        return
                    last_error = RuntimeError("WhatsApp login did not reconnect")
                except Exception as exc:
                    last_error = exc
            if attempt + 1 < attempts:
                await asyncio.sleep(1)
        raise PluginUpdateError(f"WhatsApp adapter {pid} 未通过健康检查：{last_error}")

    async def _verify_update_health(
        self,
        manager: Any,
        release: ReleaseDetails,
        *, expected_version: str | None = None,
        connected_adapter_ids: frozenset[str] = frozenset(),
        page_was_ready: bool | None = None,
    ) -> None:
        expected_version = expected_version or release.version
        registered = manager.context.get_registered_star(PLUGIN_NAME)
        registered_version = str(getattr(registered, "version", "") or "")
        if not registered or registered_version != expected_version:
            raise PluginUpdateError(
                f"重载后的插件版本不匹配：期望 {expected_version}，实际 {registered_version or '未注册'}"
            )

        pm = getattr(self.context, "platform_manager", None)
        enabled = [
            config
            for config in list(getattr(pm, "platforms_config", []) or [])
            if config.get("type") == "whatsapp" and config.get("enable", False)
        ]
        for config in enabled:
            pid = str(config.get("id") or "").strip()
            if not pid:
                raise PluginUpdateError("存在启用但缺少 id 的 WhatsApp 平台配置")
            await self._verify_adapter_health(pid, require_ready=pid in connected_adapter_ids)
        if page_was_ready is not None:
            await self._restore_update_page_gateway(
                getattr(registered, "star_cls", None), require_ready=page_was_ready,
            )

    async def _reload_after_update(
        self,
        manager: Any,
        release: ReleaseDetails,
        backup_dir: Path,
        work_dir: Path,
        *,
        transaction_id: str,
        sha256: str,
        swap_strategy: str,
        connected_adapter_ids: frozenset[str] = frozenset(),
        page_was_ready: bool | None = None,
    ) -> None:
        await asyncio.sleep(0.5)
        try:
            success, error = await manager.reload(PLUGIN_NAME)
            if not success:
                raise PluginUpdateError(error or "AstrBot 重载新版本失败")
            try:
                self._write_update_state(
                    {
                        "schemaVersion": 2,
                        "phase": "health_checking",
                        "message": "插件已重载，正在验证版本、adapter runtime 与 Gateway 健康状态…",
                        "transactionId": transaction_id,
                        "fromVersion": PLUGIN_VERSION,
                        "targetVersion": release.version,
                        "release": release.as_dict(),
                        "sha256": sha256,
                        "swapStrategy": swap_strategy,
                        "backupDir": str(backup_dir),
                        "workDir": str(work_dir),
                    }
                )
            except Exception as state_exc:
                logger.warning("健康检查阶段状态写入失败: %s", state_exc)
            await self._verify_update_health(
                manager, release, connected_adapter_ids=connected_adapter_ids, page_was_ready=page_was_ready,
            )
        except Exception as exc:
            reload_error = self._safe_update_error(exc)
            logger.exception("WhatsApp 插件新版本未通过重载/健康闸门，正在回滚: %s", reload_error)
            await self._rollback_update(
                manager,
                release,
                backup_dir,
                work_dir,
                transaction_id=transaction_id,
                reload_error=reload_error,
                connected_adapter_ids=connected_adapter_ids,
                page_was_ready=page_was_ready,
            )
            return

        completed_state = {
            "schemaVersion": 2,
            "phase": "completed",
            "message": f"已安全更新到 v{release.version}，健康检查通过",
            "transactionId": transaction_id,
            "fromVersion": PLUGIN_VERSION,
            "targetVersion": release.version,
            "release": release.as_dict(),
            "sha256": sha256,
            "swapStrategy": swap_strategy,
            "completedAt": time.time(),
        }
        try:
            self._write_update_state(completed_state)
        except Exception as exc:
            # The running version is healthy. Do not roll it back merely because
            # observability storage failed; keep the backup for manual recovery.
            logger.exception(
                "更新已通过健康检查但完成状态无法写入；保留 backup: %s",
                exc,
            )
            return

        await asyncio.to_thread(shutil.rmtree, backup_dir, True)
        await asyncio.to_thread(shutil.rmtree, work_dir, True)
        logger.info("WhatsApp 插件已通过 Updater v2 安全更新到 v%s", release.version)

    async def _rollback_update(
        self,
        manager: Any,
        release: ReleaseDetails,
        backup_dir: Path,
        work_dir: Path,
        *,
        transaction_id: str,
        reload_error: str,
        connected_adapter_ids: frozenset[str] = frozenset(),
        page_was_ready: bool | None = None,
    ) -> None:
        try:
            self._write_update_state(
                {
                    "schemaVersion": 2,
                    "phase": "rolling_back",
                    "message": "新版本未通过健康闸门，正在恢复旧版本…",
                    "transactionId": transaction_id,
                    "fromVersion": PLUGIN_VERSION,
                    "targetVersion": release.version,
                    "release": release.as_dict(),
                    "error": reload_error,
                    "backupDir": str(backup_dir),
                    "workDir": str(work_dir),
                }
            )
        except Exception:
            pass

        failed_dir = self._update_backup_root() / f"failed-new-{transaction_id}"
        rollback_error: str | None = None
        try:
            from .whatsapp_adapter import get_active_whatsapp_adapters

            # A failed health gate may leave some new-version Gateways alive.
            # Stop them before replacing code/dependencies with the backup.
            replacement = manager.context.get_registered_star(PLUGIN_NAME)
            await self._quiesce_update_runtime(
                list(get_active_whatsapp_adapters()), page_owner=getattr(replacement, "star_cls", None),
            )
            await asyncio.to_thread(
                restore_plugin_backup,
                PLUGIN_DIR,
                backup_dir,
                failed_dir,
            )
            root_dir = PLUGIN_DIR.name
            if root_dir in getattr(manager, "failed_plugin_dict", {}):
                success, error = await manager.reload_failed_plugin(root_dir)
            elif manager.context.get_registered_star(PLUGIN_NAME):
                success, error = await manager.reload(PLUGIN_NAME)
            else:
                success, error = await manager.load(specified_dir_name=root_dir)
            if not success:
                raise PluginUpdateError(error or "旧版本重新载入失败")
            registered = manager.context.get_registered_star(PLUGIN_NAME)
            restored_version = str(getattr(registered, "version", "") or "")
            if restored_version != PLUGIN_VERSION:
                raise PluginUpdateError(
                    f"回滚版本校验失败：期望 {PLUGIN_VERSION}，实际 {restored_version or '未注册'}"
                )
            await self._verify_update_health(
                manager, release, expected_version=PLUGIN_VERSION, connected_adapter_ids=connected_adapter_ids,
                page_was_ready=page_was_ready,
            )
        except Exception as exc:
            rollback_error = self._safe_update_error(exc)
            logger.exception("WhatsApp 插件自动回滚失败: %s", rollback_error)
        finally:
            if rollback_error is None:
                await asyncio.to_thread(shutil.rmtree, work_dir, True)

        message = f"新版本未通过健康检查，已恢复 v{PLUGIN_VERSION}：{reload_error}"
        if rollback_error:
            message = f"更新与自动回滚均失败：{reload_error}；回滚错误：{rollback_error}"
        try:
            self._write_update_state(
                {
                    "schemaVersion": 2,
                    "phase": "failed",
                    "message": message,
                    "transactionId": transaction_id,
                    "fromVersion": PLUGIN_VERSION,
                    "targetVersion": release.version,
                    "release": release.as_dict(),
                    "error": reload_error,
                    "rolledBack": rollback_error is None,
                    "rollbackError": rollback_error,
                    "backupDir": str(backup_dir),
                    "failedAt": time.time(),
                }
            )
        except Exception as state_exc:
            logger.error("回滚结果状态无法写入: %s", state_exc)

    def _update_state_path(self) -> Path:
        return self._data_dir() / "update-state.json"

    def _update_lock_path(self) -> Path:
        return self._data_dir() / "update-v2.lock"

    @staticmethod
    def _update_storage_root() -> Path:
        # PLUGIN_DIR is normally data/plugins/<name>.  Keep staging/backups one
        # level above data/plugins so AstrBot can never scan them as plugins.
        return PLUGIN_DIR.parent.parent

    def _update_work_root(self) -> Path:
        return self._update_storage_root() / ".plugin-updates" / PLUGIN_NAME

    def _update_backup_root(self) -> Path:
        return self._update_storage_root() / ".plugin-backups" / PLUGIN_NAME

    def _recover_interrupted_update_state(self) -> None:
        stale = recover_stale_update_transaction(self._update_lock_path())
        if stale is None:
            return
        state = self._read_update_state()
        if state.get("phase") not in _UPDATE_BUSY_PHASES:
            return
        try:
            self._write_update_state(
                {
                    **state,
                    "phase": "failed",
                    "message": "检测到上一 AstrBot 进程遗留的更新 transaction。backup/work 已保留，请检查当前版本后重新更新。",
                    "error": "previous updater process interrupted",
                    "interruptedLock": stale,
                    "failedAt": time.time(),
                }
            )
        except Exception as exc:
            logger.warning("无法记录上一进程的更新中断状态: %s", exc)

    def _read_update_state(self) -> dict[str, Any]:
        try:
            value = json.loads(self._update_state_path().read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def _write_update_state(self, state: dict[str, Any]) -> dict[str, Any]:
        normalized = {**state, "updatedAt": time.time()}
        path = self._update_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".tmp-{uuid.uuid4().hex[:8]}")
        temporary.write_text(
            json.dumps(normalized, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(path)
        return normalized

    @staticmethod
    def _safe_update_error(exc: BaseException) -> str:
        if isinstance(exc, PluginUpdateError):
            return str(exc)
        text = str(exc).strip() or exc.__class__.__name__
        return text[-2000:]

    @staticmethod
    def _update_payload(state: dict[str, Any]) -> dict[str, Any]:
        phase = str(state.get("phase") or "idle")
        release = state.get("release") if isinstance(state.get("release"), dict) else {}
        latest_version = str(release.get("version") or state.get("targetVersion") or "")
        available = False
        if latest_version:
            try:
                available = is_newer_version(latest_version, PLUGIN_VERSION)
            except PluginUpdateError:
                pass
        return {
            "ok": phase not in {"failed", "check_failed"},
            "phase": phase,
            "busy": phase in _UPDATE_BUSY_PHASES,
            "currentVersion": PLUGIN_VERSION,
            "latestVersion": latest_version or None,
            "updateAvailable": available,
            **state,
        }

    def _runtime_profile(self, adapter: WhatsAppPlatformAdapter | None = None) -> dict[str, str]:
        config = self.config if adapter is None else adapter.config
        return {
            "node": str(config.get("node_executable") or "node").strip(),
            "mode": "managed" if config.get("auto_start_gateway", True) else "external",
        }

    async def _runtime_requirements(self, adapter: WhatsAppPlatformAdapter | None = None) -> dict[str, Any]:
        profile = self._runtime_profile(adapter)
        async with self._runtime_lock:
            result = await inspect_gateway_requirements(
                PLUGIN_DIR, profile["node"], managed=profile["mode"] == "managed",
            )
            result["scope"] = self._management_scope(adapter)
            return result

    async def _ensure_page_gateway(self) -> None:
        # Status, QR, and action routes may overlap while the Gateway is slow to
        # start. Keep the health-check/start sequence single-flight.
        async with self._page_gateway_lock:
            await self._ensure_page_gateway_unlocked()

    def _bind_page_client_to_managed_gateway(self) -> GatewayProcess | None:
        """Prefer the credential of the process already owning this endpoint."""

        candidates: list[GatewayProcess | None] = [self.page_gateway_process]
        from .whatsapp_adapter import get_active_whatsapp_adapters

        for adapter in get_active_whatsapp_adapters():
            if str(getattr(adapter, "_base_url", "")).rstrip("/") != self._base_url:
                continue
            candidates.append(getattr(adapter, "gateway_process", None))
        # During a reload the owner may not be listed as an active adapter.
        candidates.append(gateway_endpoint_owner(self.config["gateway_host"], self.config["gateway_port"]))
        for process in candidates:
            child = getattr(process, "process", None) if process else None
            if child is not None and child.returncode is None:
                bind_gateway_client(self.page_client, process)
                return process
        return None

    async def _ensure_page_gateway_unlocked(self) -> None:
        if getattr(self, "_unloaded", False):
            raise WhatsAppGatewayError("WhatsApp 插件已卸载或正在重载", status_code=503)
        self._bind_page_client_to_managed_gateway()
        await self.page_client.start()
        try:
            health = await self.page_client.health()
            logger.debug("WhatsApp Gateway 已就绪（管理页）: %s", self._safe_status(health))
            return
        except WhatsAppGatewayError as exc:
            # A 401 proves a Gateway already owns the endpoint. Starting a
            # second process would only produce an address-in-use loop and can
            # never repair an unknown credential.
            if exc.status_code == 401:
                raise
            # The Gateway answered. Its socket can be unhealthy while the HTTP
            # process still owns the port and serves status and recovery actions.
            if exc.status_code == 503:
                return
        except Exception:
            pass
        # The adapter can claim the endpoint while the health request is pending.
        managed_gateway = self._bind_page_client_to_managed_gateway()
        if managed_gateway is not None and managed_gateway is not self.page_gateway_process:
            return
        if getattr(self, "_unloaded", False):
            raise WhatsAppGatewayError("WhatsApp 插件已卸载或正在重载", status_code=503)
        if not self.config.get("auto_start_gateway", True):
            logger.info("WhatsApp 管理页自动启动已关闭，Gateway 需外部运行于 %s", self._base_url)
            return
        if self.page_gateway_process and self.page_gateway_process.process:
            if self.page_gateway_process.process.returncode is None:
                # Process still running but unhealthy — stop it before restarting
                logger.info("WhatsApp Gateway 进程状态异常，正在停止")
                await self.page_gateway_process.stop()
        self.page_gateway_process = GatewayProcess(
            node_executable=str(self.config["node_executable"]),
            script_path=PLUGIN_DIR / "gateway" / "whatsapp-gateway.mjs",
            host=str(self.config["gateway_host"]),
            port=int(self.config["gateway_port"]),
            auth_dir=self._auth_dir(),
            log_level=str(self.config["log_level"]),
            data_dir=self._data_dir(),
            page_owned=True,
        )
        bind_gateway_client(self.page_client, self.page_gateway_process)
        logger.info("正在启动 WhatsApp Gateway（管理页）: %s", self._base_url)
        await self.page_gateway_process.start()
        if getattr(self, "_unloaded", False):
            # terminate() ran while the process was starting and could not stop it.
            await self.page_gateway_process.stop()
            raise WhatsAppGatewayError("WhatsApp 插件已卸载或正在重载", status_code=503)
        # 輪詢 Gateway 健康狀態，最長等待 30 秒
        health_client = WhatsAppGatewayClient(self._base_url, timeout=5.0)
        bind_gateway_client(health_client, self.page_gateway_process)
        try:
            last_error: Exception | None = None
            for attempt in range(1, 31):
                try:
                    health = await health_client.health()
                    logger.info(
                        "WhatsApp Gateway 健康检查通过（第 %s 次）: %s",
                        attempt,
                        self._safe_status(health),
                    )
                    break
                except Exception as exc:
                    last_error = exc
                    if getattr(self, "_unloaded", False):
                        raise
                    # An adapter may have taken the endpoint over meanwhile.
                    managed_gateway = self._bind_page_client_to_managed_gateway()
                    if managed_gateway is not None:
                        bind_gateway_client(health_client, managed_gateway)
                    await asyncio.sleep(1)
            else:
                logger.warning("WhatsApp Gateway 健康检查未通过: %s", last_error)
        finally:
            await health_client.close()

    def _auth_dir(self) -> Path:
        configured = str(self.config.get("auth_dir") or "").strip()
        if configured:
            return Path(configured).expanduser().resolve()
        return self._data_dir() / "whatsapp-auth"

    _migrated = False

    def _data_dir(self) -> Path:
        if not self.__class__._migrated:
            self._migrate_old_data()
            self.__class__._migrated = True
        return self._resolve_data_base() / PLUGIN_NAME

    @staticmethod
    def _resolve_data_base() -> Path:
        if _get_astrbot_data_path:
            return Path(_get_astrbot_data_path()) / "plugin_data"
        return Path.cwd() / "data" / "plugin_data"

    def _migrate_old_data(self) -> None:
        old_root = Path.cwd() / "data" / PLUGIN_NAME
        if not old_root.is_dir():
            return
        new_root = self._resolve_data_base() / PLUGIN_NAME
        if new_root.is_dir():
            return
        try:
            import shutil
            shutil.copytree(str(old_root), str(new_root), symlinks=False)
            logger.info("已迁移管理页数据: %s → %s", old_root, new_root)
        except Exception as exc:
            logger.warning("迁移管理页数据失败: %s → %s: %s", old_root, new_root, exc)

    def _root_config(self) -> dict[str, Any]:
        try:
            config = self.context.get_config()
            return dict(config or {})
        except Exception:
            return {}

    def _platform_configs(self) -> list[dict[str, Any]]:
        manager = getattr(self.context, "platform_manager", None)
        configs = getattr(manager, "platforms_config", None)
        return list(configs or [])

    def _adopt_legacy_platform_gateway_defaults(self) -> None:
        from .whatsapp_adapter import sanitize_whatsapp_platform_config
        manager = getattr(self.context, "platform_manager", None)
        root_store = getattr(manager, "astrbot_config", None)

        def save_plugin(values):
            save = getattr(self._config_store, "save_config", None)
            if not callable(save):
                raise RuntimeError("WhatsApp plugin configuration store cannot persist migration")
            save(values)

        def save_platforms(values):
            save = getattr(root_store, "save_config", None)
            if not callable(save):
                raise RuntimeError("AstrBot platform configuration store cannot persist migration")
            save({"platform": values})
            manager.platforms_config = root_store["platform"]

        self.config, self._config_migration_state = migrate_plugin_configuration(
            self.config, self._platform_configs(), self._data_dir() / "config-migration.json",
            save_plugin=save_plugin, save_platforms=save_platforms,
            sanitize_platform=sanitize_whatsapp_platform_config,
        )

    def _sync_runtime_policy(self) -> None:
        set_runtime_plugin_defaults(self.config)
        set_runtime_wake_prefixes(self._root_config().get("wake_prefix", ["/"]))

    def _safe_status(self, status: dict[str, Any]) -> dict[str, Any]:
        safe = dict(status)
        if "config" in safe and isinstance(safe["config"], dict):
            config = dict(safe["config"])
            if "allowFrom" in config:
                config["allowFrom"] = f"<{len(config.get('allowFrom') or [])} entries>"
            if "groupAllowFrom" in config:
                config["groupAllowFrom"] = f"<{len(config.get('groupAllowFrom') or [])} entries>"
            if "groups" in config:
                config["groups"] = f"<{len(config.get('groups') or [])} entries>"
            safe["config"] = config
        if safe.get("qr"):
            safe["qr"] = "<hidden>"
        if safe.get("qrDataUrl"):
            safe["qrDataUrl"] = "<hidden>"
        return safe

    async def reload_config(self, new_config: dict | None = None) -> None:
        if new_config:
            self.config = {**BASE_GATEWAY_CONFIG, **dict(new_config)}
        self._adopt_legacy_platform_gateway_defaults()
        self._sync_runtime_policy()
        logger.info("WhatsApp 插件配置已重载: gateway=%s", self._base_url)
        self.page_client.update_base_url(self._base_url)
        await self._reload_active_adapters()

    async def _reload_active_adapters(self, *, strict: bool = False) -> None:
        from .whatsapp_adapter import get_active_whatsapp_adapters

        errors: list[str] = []
        for adapter in get_active_whatsapp_adapters():
            try:
                await adapter.reload(adapter._platform_config)
            except Exception as exc:
                adapter_id = getattr(adapter.meta(), "id", None)
                logger.warning(
                    "Failed to propagate plugin config reload to WhatsApp adapter %s: %s",
                    adapter_id,
                    exc,
                )
                errors.append(f"{adapter_id}: {exc}")
        if strict and errors:
            raise PluginUpdateError("WhatsApp adapter reload 失败：" + "；".join(errors))

    async def initialize(self) -> None:
        await super().initialize()
        self._unloaded = False
        self._adopt_legacy_platform_gateway_defaults()
        self._sync_runtime_policy()
        self.page_client.update_base_url(self._base_url)
        update_state = self._read_update_state()
        strict_update_reload = (
            update_state.get("phase") in {"reloading", "health_checking"}
            and update_state.get("targetVersion") == PLUGIN_VERSION
        )
        await self._restore_platform_adapters(strict=strict_update_reload)
        await self._reload_active_adapters(strict=strict_update_reload)

    async def _restore_platform_adapters(self, *, strict: bool = False) -> None:
        """Hot-swap adapter classes after plugin reload.

        During an Updater v2 transaction this becomes strict: adapter restore
        errors fail plugin initialization so the updater can roll back instead of
        declaring a partially running version successful.
        """
        pm = getattr(self.context, "platform_manager", None)
        if pm is None or not pm.platform_insts:
            return
        from .whatsapp_adapter import (
            _ACTIVE_ADAPTERS,
            sanitize_whatsapp_platform_config,
        )
        from .whatsapp_adapter import WhatsAppPlatformAdapter as NewAdapter
        from .whatsapp_config_policy import extract_legacy_command_prefix

        errors: list[str] = []
        platform_configs = getattr(pm, "platforms_config", [])
        for idx, config in enumerate(platform_configs):
            if config.get("type") != "whatsapp" or not config.get("enable", False):
                continue
            pid = config.get("id")
            try:
                sanitized_config = sanitize_whatsapp_platform_config(config)
                if sanitized_config != config:
                    platform_configs[idx] = sanitized_config
                    config.clear()
                    config.update(sanitized_config)
                if not pid:
                    raise RuntimeError("enabled WhatsApp config has no id")
                inst = self.context.get_platform_inst(pid)
                if inst is None:
                    raise RuntimeError("platform instance missing")
                if type(inst) is NewAdapter:
                    continue
                logger.info("正在热替换 WhatsApp 适配器类: id=%s", pid)
                try:
                    await inst.terminate()
                except Exception as exc:
                    if strict:
                        raise RuntimeError(f"旧 adapter 无法干净终止: {exc}") from exc
                    logger.warning("终止旧 WhatsApp 适配器失败: id=%s error=%s", pid, exc)
                inst.__class__ = NewAdapter
                _ACTIVE_ADAPTERS.add(inst)
                inst._platform_config = sanitized_config
                inst._platform_settings = self.context.get_config().get("platform_settings", {})
                inst.config = inst._merged_config(sanitized_config)
                # terminate() closed the previous-generation client. Recreate
                # it from the current module so its transport wrappers and
                # per-process credential binding cannot straddle hot reloads.
                inst.client = WhatsAppGatewayClient(inst._base_url)
                inst._legacy_command_prefix = extract_legacy_command_prefix(sanitized_config)
                inst._registered_commands = []
                inst._refresh_registered_commands()
                inst.clear_errors()
                inst._stopped.clear()
                inst._reconnect_event.clear()
                inst._force_gateway_restart = True
                inst._restarting = False
                inst._run_task = asyncio.create_task(inst.run())
                logger.info("WhatsApp 适配器运行循环已重启: id=%s", pid)
            except Exception as exc:
                logger.warning("WhatsApp 适配器热替换失败: id=%s error=%s", pid, exc)
                errors.append(f"{pid}: {exc}")
        if strict and errors:
            raise PluginUpdateError("WhatsApp adapter 热替换失败：" + "；".join(errors))

    async def terminate(self):
        logger.info("正在终止 WhatsApp 适配器插件（适配器由 PlatformManager 管理，保持存活）")
        # A management request may still be running on this instance. It must not
        # open a Gateway that nobody stops.
        self._unloaded = True
        await self.page_client.close()
        if self.page_gateway_process:
            await self.page_gateway_process.stop()
