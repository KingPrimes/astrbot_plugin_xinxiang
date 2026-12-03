"""根据当前状态渲染受长度约束的模型附加内容。"""

import re
from hashlib import sha256

MOODS = (
    ("Subdued.", "A little down.", "Low-key."),
    ("Calm.", "Even-tempered.", "At ease."),
    ("In good spirits.", "Warm.", "Relaxed."),
)

BEHAVIORS = (
    "Give a brief, direct answer.",
    "Be brief. Ask only if needed.",
    "Use your usual voice.",
    "Elaborate or ask if useful.",
)
RAPPORT = ("Just met", "Familiar face", "Familiar", "Close", "Inner circle")


def render(affect, effective, rank, bond, turns, scene, fact, limit, *, mood):
    """按优先级写入行为、情绪、关系和场景，超出预算时整段省略。"""
    valence, arousal, patience = affect
    willingness = (
        0.45 * (valence + 1) / 2 + 0.20 * (patience + arousal) + 0.15 * effective / 100
    )
    behavior = sum(willingness >= item for item in (0.35, 0.52, 0.70))
    blocks = [(f"[Reply] {BEHAVIORS[behavior]}", 40), (f"[Mood] {mood}", 40)]
    if turns is not None:
        trust = (
            " Open to personal topics."
            if bond >= 55
            else " Casual chat is fine."
            if bond >= 30
            else ""
        )
        blocks.append((f"[Rapport] {RAPPORT[rank]}.{trust}", 50))
    if scene.topic or fact:
        # External text is scoped by the caller and labelled as conversational data.
        context = []
        if scene.topic:
            context.append(f'Topic: "{scene.topic}"')
            if scene.questions:
                context.append("Open questions: " + " / ".join(scene.questions))
        if fact:
            context.append(f'User shared: "{fact}"')
        detail = re.sub(r"[\r\n`\[\]]", " ", "; ".join(context))
        blocks.append(("[Context] " + detail[:181], 200))
    result = []
    for block, cap in blocks:
        if len(block) <= cap and len("\n".join([*result, block])) <= limit:
            result.append(block)
    return "\n".join(result), behavior


def mood_text(persona, turns, valence):
    """根据人格和轮次选择稳定文案，便于请求之间复用。"""
    seed = int.from_bytes(sha256(f"{persona}:{turns}".encode()).digest()[:4])
    return MOODS[int(valence > 0.35) + int(valence >= -0.15)][seed % 3]
