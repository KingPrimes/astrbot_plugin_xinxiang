"""与宿主和数据库解耦的评分、唤醒匹配和状态计算规则。"""

import re
from datetime import datetime, time
from unicodedata import normalize
from zoneinfo import ZoneInfo

RULE_VERSION = "v3.4.3"
TIERS = ("陌生", "眼熟", "熟", "亲近", "自己人")
BASELINE = (0.15, 0.45, 0.60)
EVENT_SENDER = "qq_notice_response:"
EVENT_LABEL = "QQ 平台事件"
EVENT_BODY = "[QQ 平台事件|"
NOTICE_POST_TYPES = frozenset(("notice", "request", "meta_event"))

THANKS = re.compile(
    "谢谢|感谢|多谢|谢啦|辛苦了|帮大忙|做得好|干得好|干得漂亮|厉害|真棒|太强了|牛逼|牛批|赞一个|爱了|好评"
)
HOSTILE = re.compile(
    "闭嘴|滚开|滚蛋|爬开|爬走|给爷爬|爬吧你|废物|蠢货|傻逼|弱智|智障|脑残|脑子有病|你有病|有病吧你|神经病|人工智障|讨厌你|烦死你|别再回复|别跟我说话|别插嘴"
)
REFUSAL = re.compile(
    "讨厌你|烦死你|别再回复|别跟我说话|别理我|别回我|少管我|不用你管|滚一边去|闭嘴别说话"
)
QUESTION = re.compile(
    r"[？?]|有没有|是不是|能不能|可不可以|行不行|会不会|怎么|为啥|为什么|谁知道|请问|求问|求助|懂不懂|知道吗"
)
# "是/在"只保留自我介绍式的用法，排除“我是说的”“我在想”这类口语，避免把
# 句子片段当成用户事实写进 mini 记忆。
FACT = re.compile(
    r"^我(?:叫|喜欢|爱吃|讨厌|不喜欢|住在|来自|是(?!说|想|觉得|认为|看|问|用|要|在|不)|在(?!想|说|看|做|忙|等|这|那|哪))([^。！？!?\r\n]{1,25})[。！!]?$"
)
DIRECT_GROUP = re.compile(
    "大家|你们|您们|有没有人|各位|请问|谁知道|有人吗|家人们|兄弟们|群友"
)
# 明确的第二人称指向；问候语（你好/您早/晚安）和复数（你们）不算直呼机器人。
DIRECT_SECOND_PERSON = re.compile(r"(?<![迷你])你(?!好|早|晚|们)|您(?!好|早|晚|们)")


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


def _bigrams(text):
    cleaned = re.sub(r"[\W_]", "", normalize_text(text))
    return set(zip(cleaned, cleaned[1:])) or set(cleaned)


def jaccard(left, right):
    a, b = _bigrams(left), _bigrams(right)
    return len(a & b) / len(a | b) if a or b else 0.0


def topic_overlap(message_text, topic_text):
    """对称覆盖率：用较短一侧的二元组数作分母，避免长句被自身字数摊薄。"""
    a, b = _bigrams(message_text), _bigrams(topic_text)
    if not a or not b:
        return 0.0
    # 平滑项固定为 2，既不让 1-2 字消息偶然命中就满分，也不像按消息长度摊薄那样
    # 惩罚表达完整的句子。
    return len(a & b) / (min(len(a), len(b)) + 2)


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


def _affect_score(valence, arousal, patience):
    """综合情绪倾向、倒 U 型活跃度与耐心，避免高唤醒推高分却在 0.95 处突变截断。"""
    v_norm = clamp((valence + 1.0) * 0.5)
    # 活跃度在 0.70 左右接话意愿最高；超过后按 1.2 倍回落并保留 0.15 地板，
    # 既不奖励过载，也不让极度激动时的情绪信号被完全抹平。
    a_score = arousal if arousal <= 0.70 else max(0.15, 0.70 - (arousal - 0.70) * 1.2)
    base_affect = 0.35 * v_norm + 0.35 * a_score + 0.30 * patience
    return base_affect * (0.6 if patience < 0.3 else 1.0)


def score(message, scene, affect, effective, current_tier, base_threshold):
    """返回总分、各因子与门禁原因，供影子模式和正式接话共用。"""
    topic = " ".join(x for x in (scene.topic, *scene.questions) if x)
    valence, arousal, patience = affect
    directedness = (
        0.35
        if DIRECT_GROUP.search(message.text)
        else 0.60
        if DIRECT_SECOND_PERSON.search(message.text)
        else 0.0
    )
    factors = {
        "topic": topic_overlap(message.text, topic) if topic else 0.08,
        "directedness": directedness,
        "affect": _affect_score(valence, arousal, patience),
        "relation": (current_tier + 1) / 5,
        "penalty": 0.0 if any(c.isalnum() for c in message.text) else 0.30,
    }
    value = clamp(
        0.40 * factors["topic"]
        + 0.20 * factors["directedness"]
        + 0.20 * factors["affect"]
        + 0.20 * factors["relation"]
        - factors["penalty"]
    )
    # 阈值调优同步绑定带滞后带的 current_tier，避免在 20/60 边界附近因连续值抖动。
    threshold = clamp(
        base_threshold
        + (-0.04 if current_tier >= 3 else 0.06 if current_tier == 0 else 0.0)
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
