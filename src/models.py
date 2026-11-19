"""保留一条消息在 AstrBot 各个钩子之间使用的状态。"""

from dataclasses import dataclass, field

from .scene import Message


@dataclass
class Inbound:
    """归属单个 AstrBot 事件，保存评分时的状态代际和当前轮已经处理的请求。"""

    message: Message
    persona: str
    epoch: int
    direct: bool
    candidate: bool
    reason: str
    collaborative: bool
    requests: list = field(default_factory=list, repr=False)
    injection: tuple | None = field(default=None, repr=False)
    started: bool = False
    completed: bool = False
