"""通过 AstrBot 的视图 bridge 提供心象配置的读取和保存。"""

import asyncio
import hashlib
import json
from copy import deepcopy
from pathlib import Path

from astrbot.api.web import error_response, json_response, request
from astrbot.core import DEMO_MODE

from .rules import RULE_VERSION
from .provider_catalog import model_options
from .settings_fields import GROUPS, HINTS, LABELS, LIMITS, OPTIONS
from .settings_validation import validate_settings

PLUGIN_NAME = "astrbot_plugin_xinxiang"
SCHEMA_PATH = Path(__file__).resolve().parents[1] / "_conf_schema.json"


def _present(spec, path):
    """从原生配置说明生成表单描述，视图与 AstrBot 不重复维护默认值。"""
    result = {
        "key": path,
        "label": LABELS.get(path.split(".")[-1], spec["description"]),
        "type": spec["type"],
        "hint": HINTS.get(path, ""),
    }
    if path in {
        "wake_enabled_groups",
        "chime_enabled_groups",
        "whitelist",
        "blacklist",
        "graylist",
        "chime_calibrations",
    }:
        result["groupPicker"] = True
    if spec["type"] == "object":
        result["items"] = [
            _present(child, f"{path}.{key}") for key, child in spec["items"].items()
        ]
    else:
        result["default"] = spec["default"]
    if "options" in spec:
        result["options"] = [
            {"value": item, "label": OPTIONS[item]} for item in spec["options"]
        ]
    if path in LIMITS:
        result["min"], result["max"] = LIMITS[path]
    if path in {"wake_chat_provider_id", "wake_decision_provider_id"}:
        result["providerPicker"] = (
            "decision" if path == "wake_decision_provider_id" else "chat"
        )
    return result


class SettingsView:
    """给视图提供插件自身的配置，不返回宿主配置、消息或凭证。"""

    def __init__(self, config, runtime, logger):
        self.config = config
        self.runtime = runtime
        self.logger = logger
        self.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        self.groups = [
            {
                "id": ident,
                "label": label,
                "description": description,
                "fields": [_present(self.schema[key], key) for key in keys],
            }
            for ident, label, description, keys in GROUPS
        ]
        self.lock = asyncio.Lock()

    def register(self, context):
        """使用插件专属路由，鉴权由 AstrBot Dashboard 负责。"""
        context.register_web_api(
            f"/{PLUGIN_NAME}/settings", self.get, ["GET"], "读取心象设置"
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/settings/save", self.save, ["POST"], "保存心象设置"
        )

    def _values(self, config):
        values = {}
        for key, item in self.schema.items():
            if item["type"] == "object":
                current = config.get(key)
                values[key] = {
                    name: current.get(name, child["default"])
                    if isinstance(current, dict)
                    else child["default"]
                    for name, child in item["items"].items()
                }
            else:
                values[key] = config.get(key, item["default"])
        return deepcopy(values)

    @staticmethod
    def _revision(values):
        content = json.dumps(
            values, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(content.encode()).hexdigest()

    def _summary(self, values):
        return {
            "values": values,
            "revision": self._revision(values),
            "reloadRequired": values != self._values(self.runtime.options)
            or bool(getattr(self.runtime, "degraded", None)),
            "ruleVersion": RULE_VERSION,
        }

    def _registered(self):
        return self.runtime.context.get_registered_star(PLUGIN_NAME)

    async def _apply_saved_settings(self):
        """使用宿主的单插件重载流程，并以新实例确认配置已生效。"""
        context = self.runtime.context
        manager = getattr(context, "_star_manager", None)
        registered = self._registered()
        # AstrBot 在找不到目标时会重载全部插件，调用前必须确认心象仍是当前实例。
        if (
            registered is not None
            and registered.module_path
            and getattr(registered.star_cls, "settings", None) is self
            and callable(getattr(manager, "reload", None))
        ):
            try:
                success, error = await manager.reload(PLUGIN_NAME)
                current = self._registered()
                active = getattr(getattr(current, "star_cls", None), "settings", None)
                if success and active is not None and active is not self:
                    summary = active._summary(active._values(active.config))
                    if not summary["reloadRequired"]:
                        return summary
                self.logger.warning(
                    "Xinxiang settings reload did not apply: %s",
                    error or "inactive or degraded runtime",
                )
            except Exception:
                self.logger.exception("Failed to reload Xinxiang after saving settings")
        return {
            **self._summary(self._values(self.config)),
            "reloadRequired": True,
            "reloadError": "设置已保存，但心象重载失败。可以重试应用；如持续失败，请查看 AstrBot 日志。",
        }

    async def get(self):
        values = self._values(self.config)
        groups = deepcopy(self.groups)
        for group in groups:
            for field in group["fields"]:
                if "providerPicker" not in field:
                    continue
                try:
                    options = model_options(
                        self.runtime.context, field["providerPicker"]
                    )
                except (AttributeError, ValueError, RuntimeError):
                    self.logger.debug(
                        "Xinxiang model catalog unavailable", exc_info=True
                    )
                    options = [{"value": "", "label": "模型列表暂不可用"}]
                selected = values[field["key"]]
                if selected and all(item["value"] != selected for item in options):
                    options.append(
                        {"value": selected, "label": f"{selected}（当前未加载）"}
                    )
                field["options"] = options
        return json_response(
            {
                **self._summary(values),
                "groups": groups,
                "readOnly": DEMO_MODE
                or not callable(getattr(self.config, "save_config_async", None)),
            }
        )

    async def save(self):
        if DEMO_MODE or not callable(getattr(self.config, "save_config_async", None)):
            return error_response("当前实例不允许修改插件设置。", status_code=403)
        if len(await request.body()) > 128 * 1024:
            return error_response("提交的设置过大。", status_code=413)
        payload = await request.json()
        if not isinstance(payload, dict) or not isinstance(
            payload.get("changes"), dict
        ):
            return error_response("设置请求格式不正确。", status_code=400)

        async with self.lock:
            registered = self._registered()
            if (
                registered is None
                or getattr(registered.star_cls, "settings", None) is not self
            ):
                return json_response(
                    {
                        "conflict": True,
                        "message": "心象实例已重载。请读取最新设置后再操作。",
                    }
                )
            current = self._values(self.config)
            if payload.get("revision") != self._revision(current):
                return json_response(
                    {
                        "conflict": True,
                        "message": "设置已在别处修改。读取最新设置后再保存。",
                    }
                )
            changes = payload["changes"]
            errors = validate_settings(self.schema, changes, current)
            if errors:
                # 返回字段级错误，bridge 会把普通 JSON 原样交给表单。
                return json_response({"errors": errors})
            updates = {
                key: value for key, value in changes.items() if value != current[key]
            }
            if not updates:
                if self._summary(current)["reloadRequired"]:
                    return json_response(await self._apply_saved_settings())
                return json_response(self._summary(current))
            previous = deepcopy(
                {key: self.config[key] for key in updates if key in self.config}
            )
            try:
                saved = await self.config.save_config_async(updates)
            except OSError:
                # AstrBot 在写盘前会合并内存快照；失败时只还原本次仍可识别的变更。
                for key, value in updates.items():
                    if self.config.get(key) == value:
                        if key in previous:
                            self.config[key] = previous[key]
                        else:
                            self.config.pop(key, None)
                self.logger.exception("Failed to save Xinxiang settings")
                return error_response(
                    "写入设置失败，请检查 AstrBot 日志后重试。", status_code=500
                )
            if not saved:
                return json_response(
                    {
                        "conflict": True,
                        "message": "另一次保存已覆盖本次操作，请读取最新设置。",
                    }
                )
            return json_response(await self._apply_saved_settings())
