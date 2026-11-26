"""与宿主和数据库解耦的评分、唤醒匹配和状态计算规则。"""

import re
from datetime import datetime, time
from unicodedata import normalize
from zoneinfo import ZoneInfo

RULE_VERSION = "v3.4.1"
TIERS = ("陌生", "眼熟", "熟", "亲近", "自己人")
BASELINE = (0.15, 0.45, 0.60)
EVENT_SENDER = "qq_notice_response:"
EVENT_LABEL = "QQ 平台事件"
EVENT_BODY = "[QQ 平台事件|"
NOTICE_POST_TYPES = frozenset(("notice", "request", "meta_event"))
THANKS = re.compile("谢谢|感谢|辛苦了|帮大忙|做得好|厉害|真棒")
HOSTILE = re.compile("闭嘴|滚开|废物|蠢货|讨厌你|别再回复|别跟我说话")
REFUSAL = re.compile("讨厌你|别再回复|别跟我说话")
QUESTION = re.compile(r"[？?]|有没有|怎么|为什么|谁知道|能不能|请问")
FACT = re.compile(r"^我(叫|喜欢|不喜欢)([^。！？!?\r\n]{1,25})[。！!]?$")


def is_platform_event(raw, sender, nickname, text, parts):
    """识别被宿主或插件包装成消息的平台通知，避免为通知字段建立主体。"""
    if str(sender).startswith(EVENT_SENDER):
        return True
    if EVENT_LABEL in (nickname, text) or text.startswith(EVENT_BODY):
        return True
    if not parts and not text:
        return True
    return (
        isinstance(raw, dict)
        and str(raw.get("post_type") or "message") in NOTICE_POST_TYPES
    )


def clamp(value, minimum=0.0, maximum=1.0):
    return max(minimum, min(maximum, value))


def decay(value, base, age, half_life):
    return base + (value - base) * 0.5 ** (max(0, age) / half_life)


def tier(value, previous=None):
    """应用进入与退出阈值，避免锚点接近阈值时档位反复切换。"""
    thresholds = (0, 20, 40, 60, 80)
    if previous is None:
        return max(
            index for index, threshold in enumerate(thresholds) if value >= threshold
        )
    while previous < 4 and value >= thresholds[previous + 1]:
        previous += 1
    while previous > 0 and value < thresholds[previous] - 5:
        previous -= 1
    return previous


def normalize_text(text):
    return (
        normalize("NFKC", text)
        .translate(dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff")))
        .casefold()
        .strip()
    )


def jaccard(left, right):
    def bigrams(text):
        text = re.sub(r"[\W_]", "", normalize_text(text))
        return set(zip(text, text[1:])) or set(text)

    a, b = bigrams(left), bigrams(right)
    return len(a & b) / len(a | b) if a or b else 0.0


def _name_matches(text, names):
    """只在可见文本中查找名字，并保留英文与单字名称的边界约束。"""
    text = normalize_text(
        re.sub(r"```.*?```|`[^`]*`|https?://\S+", "", text, flags=re.S)
    )
    for name in sorted(
        set(map(normalize_text, names)) - {""}, key=lambda n: (-len(n), n)
    ):
        for match in re.finditer(re.escape(name), text):
            before, after = text[: match.start()], text[match.end() :]
            bounded = (not before or not before[-1].isalnum()) and (
                not after or not after[0].isalnum()
            )
            if (name.isascii() or len(name) == 1) and not bounded:
                continue
            yield name, before, after


def mentioned_names(text, names):
    """返回实际提到的名称，普通叙述中的中文名字也交给模型判断。"""
    return tuple(dict.fromkeys(name for name, _, _ in _name_matches(text, names)))


def called_name(text, names, known_people, loose=False):
    """先去除链接与代码，再区分呼语、同名成员和普通文本。"""
    for name, before, after in _name_matches(text, names):
        if loose and len(name) >= 2 and name not in known_people:
            return True
        if (not before or before.rstrip().endswith(("。", "！", "!", "？", "?"))) and (
            not after or after[0] in " ,，、。!！?？:：啊呀呢嘛你"
        ):
            return True
        if after and after[0] in ",，、!！?？:：啊呀呢嘛":
            return True
        if name not in known_people and not before and ("你" in after[:10]):
            return True
    return False


def score(message, scene, affect, effective, current_tier, base_threshold):
    """返回总分、各因子与门禁原因，供影子模式和正式接话共用。"""
    topic = " ".join(x for x in (scene.topic, *scene.questions) if x)
    valence, arousal, patience = affect
    factors = {
        "topic": jaccard(message.text, topic) if topic else 0.3,
        "directedness": 0.6 if re.search("你|大家|有没有人", message.text) else 0.0,
        "affect": (0.6 * arousal + 0.4 * patience) * (0.6 if patience < 0.3 else 1.0),
        "relation": (current_tier + 1) / 5,
        "penalty": 0.0 if any(c.isalnum() for c in message.text) else 0.30,
    }
    value = clamp(
        0.35 * factors["topic"]
        + 0.20 * factors["directedness"]
        + 0.20 * factors["affect"]
        + 0.25 * factors["relation"]
        - factors["penalty"]
    )
    threshold = clamp(
        base_threshold + (-0.04 if effective >= 60 else 0.06 if effective < 20 else 0.0)
    )
    reason = (
        "directed_chat"
        if scene.directed
        else "already_answered"
        if scene.answered
        else "affect_out_of_range"
        if valence < -0.85 or arousal > 0.95
        else "above_threshold"
        if value >= threshold
        else "below_threshold"
    )
    return value, factors, reason


def time_window(now, timezone: ZoneInfo, hours):
    """按配置时区判断活跃时段，并给出小时和自然日的配额起点。"""
    local = datetime.fromtimestamp(now, timezone)
    opening, closing = (
        24 * 60
        if value == "24:00"
        else ((clock := time.fromisoformat(value)).hour * 60 + clock.minute)
        for value in hours
    )
    minute = local.hour * 60 + local.minute
    allowed = (
        opening <= minute < closing
        if opening <= closing
        else minute >= opening or minute < closing
    )
    return (
        allowed,
        local.replace(minute=0, second=0, microsecond=0).timestamp(),
        local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp(),
    )
