"""把设置页的输入限制在配置声明和运行时接受的范围内。"""

import math
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .settings_fields import LIMITS

TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
GROUP = re.compile(r"(?:[^/\s]+/)?group:[^/\s=]+")
SUBJECT = re.compile(r"(?:[^/\s]+/)?(?:user|member):[^/\s=]+")
CALIBRATION = re.compile(
    r"[^/\s=]+/group:[^/\s=]+=[0-9A-Za-z._-]+@(?:0\.[0-9]{3}|1\.000)"
)
GROUP_LISTS = {"wake_enabled_groups", "chime_enabled_groups", "whitelist"}
OPTIONAL_PROVIDER_IDS = {"wake_chat_provider_id", "wake_decision_provider_id"}


def validate_field(path, spec, value, errors):
    """逐字段收集错误，避免表单只显示第一个问题。"""
    kind = spec["type"]
    label = spec["description"]
    if kind == "object":
        if not isinstance(value, dict) or value.keys() != spec["items"].keys():
            errors[path] = f"请完整填写「{label}」中的各项。"
        else:
            for key, item in spec["items"].items():
                validate_field(f"{path}.{key}", item, value[key], errors)
        return
    if kind == "bool":
        valid = type(value) is bool
    elif kind == "int":
        valid = type(value) is int
    elif kind == "float":
        valid = (type(value) is int and value.bit_length() < 1024) or (
            type(value) is float and math.isfinite(value)
        )
    elif kind == "list":
        valid = (
            isinstance(value, list)
            and len(value) <= 100
            and all(
                isinstance(item, str) and 0 < len(item) <= 180 and item.strip() == item
                for item in value
            )
        )
    else:
        valid = (
            isinstance(value, str)
            and (
                0 <= len(value) <= 180
                if path in OPTIONAL_PROVIDER_IDS
                else 0 < len(value) <= 180
            )
            and value.strip() == value
        )
    if not valid:
        errors[path] = f"「{label}」的格式不正确。"
        return
    if spec.get("options") and value not in spec["options"]:
        errors[path] = f"请选择「{label}」提供的选项。"
    elif path in LIMITS and not LIMITS[path][0] <= value <= LIMITS[path][1]:
        lower, upper = LIMITS[path]
        errors[path] = f"取值范围为 {lower} 至 {upper}。"
    elif path == "chime_active_hours" and (
        len(value) != 2
        or not TIME.fullmatch(value[0])
        or not (value[1] == "24:00" or TIME.fullmatch(value[1]))
        or value[0] == value[1]
    ):
        errors[path] = "请填写不同的起止时间，格式为 HH:MM。"
    elif path in GROUP_LISTS and not all(GROUP.fullmatch(item) for item in value):
        errors[path] = "每行填写一个「平台 ID/group:群号」或「group:群号」。"
    elif path in {"blacklist", "graylist"} and not all(
        GROUP.fullmatch(item) or SUBJECT.fullmatch(item) for item in value
    ):
        errors[path] = "每行填写一个群或一个 user: / member: 主体，可加平台前缀。"
    elif path == "chime_calibrations" and not all(
        CALIBRATION.fullmatch(item) for item in value
    ):
        errors[path] = "每行填写「平台 ID/group:群号=评分版本@阈值（3 位小数）」。"
    elif path == "chime_timezone":
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            errors[path] = "未找到该时区。请填写例如 Asia/Shanghai 的 IANA 时区。"


def validate_settings(schema, changes, current):
    """仅接受明确声明的键，并检查两项依赖同一约束的设置。"""
    errors = {}
    for key, value in changes.items():
        if key not in schema:
            errors[key] = "未声明的配置项。"
            continue
        validate_field(key, schema[key], value, errors)
    candidate = current | changes
    if not errors and {"scene_window_messages", "scene_buffer_size"} & changes.keys():
        if candidate["scene_window_messages"] > candidate["scene_buffer_size"]:
            errors["scene_window_messages"] = "评分采样条数不能大于窗口容量。"
    if not errors and {"wake_match_mode", "wake_chat_provider_id"} & changes.keys():
        if (
            candidate["wake_match_mode"] == "provider"
            and not candidate["wake_chat_provider_id"]
        ):
            errors["wake_chat_provider_id"] = "请选择用于判断的聊天模型。"
    return errors
