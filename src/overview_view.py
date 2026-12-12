"""把心象状态、当前窗口和 AstrBot 已知会话提供给 WebUI。"""

import asyncio
import sqlite3
from time import time

from astrbot.api.web import error_response, json_response, request
from astrbot.core import DEMO_MODE
from sqlalchemy.exc import SQLAlchemyError

from .host_catalog import known_sessions
from .rules import RULE_VERSION
from .settings_view import PLUGIN_NAME

KINDS = {"users", "groups", "sessions"}
GROUP_SETTINGS = (
    "chime_enabled_groups",
    "wake_enabled_groups",
    "whitelist",
    "graylist",
    "blacklist",
)


class OverviewView:
    def __init__(self, runtime, config):
        self.runtime = runtime
        self.config = config

    def register(self, context):
        context.register_web_api(
            f"/{PLUGIN_NAME}/overview/catalog",
            self.catalog,
            ["GET"],
            "查阅心象的群、用户和会话",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/overview/detail", self.detail, ["GET"], "查阅心象状态明细"
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/overview/distributions",
            self.distributions,
            ["GET"],
            "查阅各群评分分布",
        )

    @staticmethod
    def _window():
        window = request.query.get("window", "7d")
        return window if window in ("24h", "7d", "all") else "7d"

    def _params(self):
        kind = request.query.get("kind", "")
        if kind not in KINDS:
            return None
        return kind

    async def catalog(self):
        if DEMO_MODE:
            return error_response("演示实例不展示用户和会话数据。", status_code=403)
        kind = self._params()
        query = request.query.get("q", "").strip()[:120]
        if kind is None:
            return error_response("未知的列表类型。", status_code=400)
        options = {}
        store = self.runtime.store
        try:
            if store:
                for row in await store.read(store.overview.catalog, kind, query):
                    self._option(options, kind, row)
            if kind != "users":
                if kind == "groups":
                    self._configured(options, query)
                try:
                    async with asyncio.timeout(1.5):
                        rows = await known_sessions(self.runtime.context, query, 150)
                    for row in rows:
                        if not query or any(
                            query.casefold() in str(value or "").casefold()
                            for value in (row["name"], row["umo"], row["session"])
                        ):
                            self._option(options, kind, row, "AstrBot")
                except (
                    TimeoutError,
                    AttributeError,
                    OSError,
                    SQLAlchemyError,
                    RuntimeError,
                ):
                    self.runtime.logger.debug(
                        "AstrBot session catalog unavailable", exc_info=True
                    )
            result = sorted(
                options.values(), key=lambda item: item["lastSeen"] or 0, reverse=True
            )
            return json_response({"items": result[:100], "limited": len(result) >= 100})
        except (RuntimeError, OSError, sqlite3.Error):
            return error_response("心象状态暂时无法读取。", status_code=503)

    @staticmethod
    def _option(options, kind, row, source="心象"):
        key = row[{"groups": "session", "users": "subject", "sessions": "umo"}[kind]]
        if not key or (kind == "groups" and not key.startswith("group:")):
            return
        platform = row["platform"]
        code = f"{platform}/{key}"
        previous = options.get(code) or {}
        if not previous or (row.get("name") and not previous.get("name")):
            options[code] = {
                "key": key,
                "platform": platform,
                "value": code,
                "name": row.get("name") or "",
                "source": source,
                "lastSeen": previous.get("lastSeen") or row.get("last_seen"),
            }

    def _configured(self, options, query):
        for key in GROUP_SETTINGS:
            for value in self.config.get(key, []):
                if not isinstance(value, str) or (
                    query and query.casefold() not in value.casefold()
                ):
                    continue
                if value.startswith("group:"):
                    options.setdefault(
                        value,
                        {
                            "key": value,
                            "platform": "",
                            "value": value,
                            "name": "",
                            "source": "配置",
                            "lastSeen": None,
                        },
                    )
                    continue
                platform, _, session = value.partition("/")
                if platform and session.startswith("group:"):
                    self._option(
                        options,
                        "groups",
                        {"platform": platform, "session": session},
                        "配置",
                    )

    async def detail(self):
        if DEMO_MODE:
            return error_response("演示实例不展示用户和会话数据。", status_code=403)
        kind = self._params()
        platform = request.query.get("platform", "").strip()
        key = request.query.get("key", "").strip()
        if (
            kind is None
            or not platform
            or not key
            or len(platform) > 180
            or len(key) > 512
        ):
            return error_response("请选择一条包含平台的有效记录。", status_code=400)
        if not self.runtime.store:
            return json_response({"counts": {}, "stateUnavailable": True})
        now = time()
        try:
            result = await self.runtime.store.read(
                self.runtime.store.overview.details, kind, platform, key, now
            )
        except (RuntimeError, OSError, sqlite3.Error):
            return error_response("心象状态暂时无法读取。", status_code=503)
        if kind == "groups":
            result["settings"] = self._group_state(platform, key)
            threshold = self.runtime.options.get("chime_threshold", 0.40)
            try:
                result["distribution"] = await self.runtime.store.read(
                    self.runtime.store.overview.distribution,
                    platform,
                    key,
                    now,
                    self._window(),
                    threshold,
                )
            except (RuntimeError, OSError, sqlite3.Error):
                result["distribution"] = None
            result["knownGroup"] = bool(
                result["counts"] or self.runtime.coverage.get((platform, key))
            )
        if kind in {"groups", "sessions"}:
            window = self.runtime.groups if kind == "groups" else self.runtime.prompts
            rows = window.records((platform, key), now)
            scene = window.scene((platform, key), now)
            result["window"] = {"messages": len(rows), "ready": scene.ready}
        if kind == "sessions" and result.get("session", "").startswith("group:"):
            result["settings"] = self._group_state(platform, result["session"])
        return json_response(result)

    async def distributions(self):
        if DEMO_MODE:
            return error_response("演示实例不展示用户和会话数据。", status_code=403)
        if not self.runtime.store:
            return json_response({"groups": []})
        threshold = self.runtime.options.get("chime_threshold", 0.40)
        try:
            return json_response(
                await self.runtime.store.read(
                    self.runtime.store.overview.distributions,
                    time(),
                    self._window(),
                    threshold,
                )
            )
        except (RuntimeError, OSError, sqlite3.Error):
            return error_response("评分分布暂时无法读取。", status_code=503)

    def _group_state(self, platform, key):
        opts = self.runtime.options
        full = f"{platform}/{key}"

        def includes(field):
            configured = opts.get(field, [])
            return key in configured or full in configured

        threshold = opts.get("chime_threshold", 0.40)
        return {
            "wake": opts["wake_enabled"] and includes("wake_enabled_groups"),
            "target": includes("chime_enabled_groups"),
            "shadow": opts["shadow_mode"],
            "chime": opts["chime_enabled"],
            "threshold": threshold,
            "blocked": includes("blacklist") or includes("graylist"),
            "whitelisted": not opts.get("whitelist") or includes("whitelist"),
            "calibrated": f"{full}={RULE_VERSION}@{threshold:.3f}"
            in opts.get("chime_calibrations", []),
            "ruleVersion": RULE_VERSION,
            "calibrationKey": f"{full}={RULE_VERSION}@{threshold:.3f}",
            "nativeConflict": self.runtime.blocking.get((platform, key)),
            "nonMentionSeen": self.runtime.coverage.get((platform, key)),
            "hourLimit": opts.get("chime_budget_hour", 6),
            "dayLimit": opts.get("chime_budget_day", 30),
        }
