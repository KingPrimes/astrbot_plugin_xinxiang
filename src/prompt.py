"""根据当前状态渲染受长度约束的模型附加内容。"""

import re
from hashlib import sha256

from .rules import TIERS

MOODS = (
    ("心情偏低", "情绪偏沉", "心情有些低落"),
    ("心情平静", "情绪平稳", "心态平和"),
    ("心情不错", "情绪偏暖", "心情轻松"),
)


BEHAVIORS = ("简短回应", "少展开，少追问", "保持平常语气", "可以展开或问一句")


def render(affect, effective, rank, bond, turns, scene, fact, limit, *, mood):
    """按优先级写入行为、情绪、关系和场景，超出预算时整段省略。"""
    valence, arousal, patience = affect
    willingness = (
        0.45 * (valence + 1) / 2 + 0.20 * (patience + arousal) + 0.15 * effective / 100
    )
    behavior = sum(willingness >= item for item in (0.35, 0.52, 0.70))
    blocks = [(f"[回应倾向] {BEHAVIORS[behavior]}", 40), (f"[此刻] {mood}", 40)]
    if turns is not None:
        trust = (
            "，可以自然聊些心事" if bond >= 55 else "，可以聊日常" if bond >= 30 else ""
        )
        blocks.append((f"[关系] {TIERS[rank]}{trust}", 40))
    if scene.topic or fact:
        # External text is scoped by the caller and labelled as conversational data.
        detail = "；未结：" + " / ".join(scene.questions) if scene.questions else ""
        context = f"话题「{scene.topic}」{detail}" if scene.topic else ""
        context += f"；对方自述「{fact}」" if fact else ""
        blocks.append(("[对话背景] " + re.sub(r"[\r\n`\[\]]", " ", context)[:181], 200))
    result = []
    for block, cap in blocks:
        if len(block) <= cap and len("\n".join([*result, block])) <= limit:
            result.append(block)
    return "\n".join(result), behavior


def mood_text(persona, turns, valence):
    """根据人格和轮次选择稳定文案，便于请求之间复用。"""
    seed = int.from_bytes(sha256(f"{persona}:{turns}".encode()).digest()[:4])
    return MOODS[int(valence > 0.35) + int(valence >= -0.15)][seed % 3]
