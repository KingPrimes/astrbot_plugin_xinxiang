"""消息、场景快照和有界的会话窗口。"""

from collections import OrderedDict, deque
from dataclasses import dataclass

from .rules import QUESTION, jaccard, topic_overlap


@dataclass(frozen=True)
class Message:
    """同时保存真实群标识和宿主会话标识，分别用于接话评分与可见范围校验。"""

    platform: str
    session: str
    umo: str
    subject: str
    message_id: str
    text: str
    at: float
    group: bool
    display_name: str = ""
    target: str = ""
    own: bool = False
    synthetic: bool = False
    to_bot: bool = False
    group_name: str = ""
    platform_event: bool = False


@dataclass(frozen=True)
class Scene:
    topic: str = ""
    questions: tuple[str, ...] = ()
    ready: bool = False
    directed: bool = False
    answered: bool = False


class Windows:
    """保留短期消息和独立摘要缓存，按会话闲置时间和容量回收。"""

    def __init__(self, size, sample, idle_seconds, refresh_seconds):
        self.size = max(12, size)
        self.sample = max(1, sample)
        self.idle = idle_seconds
        self.refresh = refresh_seconds
        self.windows = OrderedDict()
        self.summaries = {}

    def records(self, key, now):
        rows = self.windows.get(key)
        if rows and now - rows[-1].at < self.idle:
            return tuple(row for row in rows if now - row.at < self.idle)
        self.windows.pop(key, None)
        self.summaries.pop(key, None)
        return ()

    def add(self, key, message):
        self.records(key, message.at)
        rows = self.windows.setdefault(key, deque(maxlen=self.size))
        if message.message_id and any(
            row.message_id == message.message_id for row in rows
        ):
            return
        rows.append(message)
        self.windows.move_to_end(key)
        if len(self.windows) > 100:
            evicted, _ = self.windows.popitem(last=False)
            self.summaries.pop(evicted, None)
        cached = self.summaries.get(key)
        if cached is None or cached[2] >= 19 or message.at - cached[0] >= self.refresh:
            self.summaries[key] = (message.at, self.summarize(rows), 0)
        else:
            self.summaries[key] = cached[0], cached[1], cached[2] + 1

    def remove_subject(self, platform, subject):
        """软删除时从窗口中剔除主体与身份映射不明的历史回填项。"""
        for key, rows in tuple(self.windows.items()):
            if key[0] != platform:
                continue
            filtered = deque(
                (
                    row
                    for row in rows
                    if row.subject != subject
                    and not row.message_id.startswith("host-history:")
                ),
                maxlen=self.size,
            )
            if len(filtered) < len(rows):
                self.windows[key] = filtered
                self.summaries.pop(key, None)

    def prepend(self, key, older, now):
        existing = self.records(key, now)
        if not older or not existing:
            return
        keys = {row.message_id for row in existing}
        self.windows[key] = deque(
            [*(row for row in older if row.message_id not in keys), *existing],
            maxlen=self.size,
        )
        self.summaries.pop(key, None)

    @staticmethod
    def summarize(rows):
        recent = [row.text for row in rows if row.text and not row.own][-12:]
        if not recent:
            return "", ()
        topic = max(
            recent, key=lambda text: (sum(jaccard(text, x) for x in recent), len(text))
        )
        questions = tuple(
            dict.fromkeys(text[:80] for text in recent[-4:] if QUESTION.search(text))
        )[-3:]
        return topic[:80], questions

    def scene(self, key, now, current=None):
        rows = self.records(key, now)
        if not rows:
            return Scene()
        cached = self.summaries.get(key)
        if cached is not None:
            topic, questions = cached[1]
        else:
            topic, questions = self.summarize(rows[-self.sample :])
        ready = (
            sum(
                not row.synthetic or row.message_id.startswith("host-history:")
                for row in rows
            )
            >= 12
        )
        directed = ready and current is not None and bool(current.target)
        sent = [row.text for row in rows if row.own][-10:]
        # 与评分共用覆盖率尺度，阈值同步从 Jaccard 语境的 0.72 下调到 0.60：
        # 该尺度下 0.60 已表示消息六成二元组出现在机器人发言中，且不会把
        # 换了观点的同类讨论误判成“已经答过”。
        answered = current is not None and any(
            topic_overlap(current.text, text) > 0.60 for text in sent
        )
        return Scene(topic, questions, ready, directed, answered)
