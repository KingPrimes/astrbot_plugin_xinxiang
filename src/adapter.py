"""将 AstrBot 平台事件转换为心象的消息与主体标识。"""

import asyncio
from datetime import datetime
from time import time

from astrbot.api.message_components import At, ButtonInteraction, Face, Plain, Poke, Reply
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter

from .rules import called_name, is_platform_event, normalize_text
from .scene import Message


class EventAdapter:
    def __init__(self, runtime):
        self.runtime = runtime

    def _host_config(self, event):
        try:
            return self.runtime.context.get_config(umo=event.unified_msg_origin)
        except (AttributeError, KeyError, RuntimeError):
            return None

    @staticmethod
    def _message(event):
        """统一按平台账号识别主体，并标记宿主包装出来的平台事件。"""
        raw = event.message_obj
        group_id = str(event.get_group_id() or "") if event.get_group_id() else ""
        platform = str(event.get_platform_id() or "")
        sender = str(event.get_sender_id() or "")
        self_id = str(event.get_self_id() or "")
        external = getattr(raw, "raw_message", None)
        author = (
            external.get("author")
            if isinstance(external, dict)
            else getattr(external, "author", None)
        )
        author_id = (
            author.get("id")
            if isinstance(author, dict)
            else getattr(author, "id", None)
        )
        account = str(author_id or sender or "")
        subject = f"user:{account}" if account else ""
        parts = event.get_messages()
        text = "".join(part.text for part in parts if isinstance(part, Plain))
        if not text.strip() and any(isinstance(part, Face) for part in parts):
            text = "◉"
        if not text and not parts:
            text = event.message_str or ""
        name = str(event.get_sender_name() or "")
        observed = is_platform_event(external, sender, name, text, parts) or (
            # 戳一戳和跨平台按钮回调都是 UI 交互、没有正文的通知，不是聊天消息。
            # lark/dingtalk/kook/slack/wecom/wecom_ai_bot/line/satori 等平台的
            # 按钮点击都会生成只含 ButtonInteraction 组件的事件。
            bool(parts)
            and not text
            and all(isinstance(part, (Poke, ButtonInteraction)) for part in parts)
        )
        mentions = {str(part.qq) for part in parts if isinstance(part, At)}
        replies = {
            str(part.sender_id)
            for part in parts
            if isinstance(part, Reply)
            and getattr(part, "sender_id", None) not in (None, "", 0, "0")
        }
        targets = mentions | replies
        other = (
            (targets - {self_id, "all", "0"}).pop()
            if targets - {self_id, "all", "0"}
            else ""
        )
        stamp = (
            external.get("timestamp")
            if isinstance(external, dict)
            else getattr(external, "timestamp", None)
        )
        if isinstance(stamp, str):
            try:
                parsed = datetime.fromisoformat(stamp)
                stamp = parsed.timestamp() if parsed.tzinfo is not None else None
            except ValueError:
                stamp = None
        if not isinstance(stamp, (float, int)) and event.get_platform_name() not in (
            "qq_official",
            "qq_official_webhook",
        ):
            stamp = getattr(raw, "timestamp", None)
        if isinstance(stamp, (float, int)) and stamp > 10**12:
            stamp /= 1000
        reliable = isinstance(stamp, (float, int)) and 0 < stamp <= time() + 60
        return Message(
            platform=platform,
            session=f"group:{group_id}" if group_id else f"c2c:{subject}",
            umo=event.unified_msg_origin,
            subject=subject,
            message_id=str(getattr(raw, "message_id", "") or ""),
            text=text.strip()[:200],
            at=min(stamp, time()) if reliable else time(),
            group=bool(group_id),
            display_name=name,
            target=other,
            own=bool(self_id and (sender == self_id or str(author_id) == self_id)),
            synthetic=not reliable,
            to_bot=bool(self_id and self_id in targets),
            group_name=str(
                getattr(getattr(raw, "group", None), "group_name", "") or ""
            )[:120],
            platform_event=observed,
        ), bool(self_id and self_id in targets)

    async def _persona(self, event, cfg):
        """优先采用宿主已经选定的人格，预评分阶段只等待短时查询。"""
        known = event.get_extra("_trace_persona_id")
        if known:
            return str(known)
        if (
            cfg is None
            or self.runtime.context.persona_manager is None
            or self.runtime.context.conversation_manager is None
        ):
            return ""
        umo = event.unified_msg_origin
        try:
            async with asyncio.timeout(0.08):
                manager = self.runtime.context.conversation_manager
                conversation_id = await manager.get_curr_conversation_id(umo)
                conversation = (
                    await manager.get_conversation(umo, conversation_id)
                    if conversation_id
                    else None
                )
                (
                    persona,
                    *_,
                ) = await self.runtime.context.persona_manager.resolve_selected_persona(
                    umo=umo,
                    conversation_persona_id=conversation.persona_id
                    if conversation
                    else None,
                    platform_name=event.get_platform_name(),
                    provider_settings=cfg.get("provider_settings", {}),
                )
                return str(persona or "")
        except (TimeoutError, AttributeError, ValueError, KeyError):
            return ""

    @staticmethod
    def _command(event):
        if (event.message_str or "").lstrip().startswith("/"):
            return True
        return any(
            isinstance(item, (CommandFilter, CommandGroupFilter))
            for handler in event.get_extra("activated_handlers", []) or []
            for item in handler.event_filters
        )

    def _listed(self, option, message, *, subject=False):
        choices = self.runtime.options.get(option) or []
        candidate = {message.session, f"{message.platform}/{message.session}"}
        if subject and message.subject:
            candidate |= {message.subject, f"{message.platform}/{message.subject}"}
            # 升级前的群成员键仍参与匹配，避免已有名单失效。
            if message.group and message.subject.startswith("user:"):
                member = f"member:{message.session.removeprefix('group:')}"
                candidate.add(f"{member}:{message.subject.removeprefix('user:')}")
        return any(item in candidate for item in choices if isinstance(item, str))

    def _wake_names(self, persona):
        """复用显式别名及已解析的人格名称，不读取人格提示词。"""
        names = [
            text
            for text in self.runtime.options.get("wake_names", [])
            if isinstance(text, str)
        ]
        if (
            persona
            and not persona.isascii()
            and self.runtime.options.get("wake_names_from_persona_id", True)
        ):
            names.append(persona)
        return names

    def _wake(self, message, persona, rows):
        """解析候选名称，并使用群内最近记录限制同名误唤醒和重复回调。"""
        if not self.runtime.options["wake_enabled"] or not self._listed(
            "wake_enabled_groups", message
        ):
            return False
        names = self._wake_names(persona)
        people = {normalize_text(row.display_name) for row in rows if not row.own}
        people |= {normalize_text(message.display_name)}
        busy_names = {
            normalize_text(name)
            for name in names
            if any(normalize_text(name) in person for person in people)
        }
        if not called_name(
            message.text,
            names,
            busy_names,
            self.runtime.options.get("wake_match_mode") == "loose",
        ):
            return False
        return self._accept_wake(message)

    def _accept_wake(self, message):
        """名称规则与模型判断共享每群速率及消息去重约束。"""
        key = message.platform, message.session
        limit = self.runtime.wakes[key]
        now = time()
        while limit and now - limit[0][0] >= 60:
            limit.popleft()
        if len(limit) >= self.runtime.options.get("wake_max_per_minute", 3) or (
            message.message_id and any(msg == message.message_id for _, msg in limit)
        ):
            return False
        limit.append((now, message.message_id))
        return True

    def _mini_enabled(self):
        """由宿主注册状态判断 LivingMemory 是否接管记忆。"""
        if self.runtime.options.get("memory_provider", "auto") == "livingmemory":
            return False
        try:
            other = self.runtime.context.get_registered_star(
                "astrbot_plugin_livingmemory"
            )
            return other is None or not other.activated
        except (AttributeError, LookupError):
            return False
