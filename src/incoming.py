"""在 AstrBot 原生接话之前收集消息、计算状态和记录影子样本。"""

import sqlite3
from time import time

from astrbot.api.event import AstrMessageEvent

from .models import Inbound
from .rules import FACT, HOSTILE, RULE_VERSION, THANKS, jaccard, score
from .scene import Scene
from .wake import WakeDecision


class InboundService:
    def __init__(self, runtime):
        self.runtime = runtime
        self.processing = set()

    async def before_native(self, event: AstrMessageEvent):
        """用当前消息写入前的群窗口评分，随后才把它加入群窗口和注入窗口。"""
        if self.runtime.store is None or event in self.runtime.inbound:
            return
        processing_key = None
        try:
            message, mentions_bot = self.runtime.adapter._message(event)
            if not message.platform or (
                not message.group and not event.is_private_chat()
            ):
                return
            if message.platform_event:
                return
            if message.message_id:
                key = message.platform, message.session, message.message_id
                if key in self.processing:
                    return
                self.processing.add(key)
                processing_key = key
            group_key = (message.platform, message.session)
            rows = (
                self.runtime.groups.records(group_key, message.at)
                if message.group
                else ()
            )
            scene = (
                self.runtime.groups.scene(group_key, message.at, message)
                if message.group
                else Scene()
            )
            if message.own:
                if message.group and message.text:
                    self.runtime.groups.add(group_key, message)
                return
            command = self.runtime.adapter._command(event)
            direct = bool(
                event.is_at_or_wake_command or mentions_bot or not message.group
            )
            if message.group and not direct:
                self.runtime.coverage[group_key] = time()
            cfg = self.runtime.adapter._host_config(event)
            persona = await self.runtime.adapter._persona(event, cfg)
            wake_decision = WakeDecision()
            if (
                message.group
                and not direct
                and not command
                and not message.target
                and not event.is_stopped()
            ):
                wake_decision = await self.runtime.wake.decide(
                    event, message, persona, rows, cfg
                )
            if wake_decision.skip_input:
                return
            wake = wake_decision.wake
            direct = direct or wake
            if command or event.is_stopped():
                if message.group and self.runtime.adapter._listed(
                    "chime_enabled_groups", message
                ):
                    await self.runtime.store.call(
                        self.runtime.store.chime.decision,
                        message,
                        {
                            "rules": RULE_VERSION,
                            "reason": "command" if command else "stopped",
                            "source": "shadow"
                            if self.runtime.options["shadow_mode"]
                            else "score",
                        },
                    )
                return
            delta, reasons = [0.0, 0.0, 0.0], []
            if direct and HOSTILE.search(message.text):
                delta = [-0.08, 0.08, -0.08]
                reasons.append("hostility")
            elif direct and THANKS.search(message.text):
                delta[0] += 0.07
                reasons.append("thanks")
            recent = [
                row
                for row in rows
                if message.subject
                and row.subject == message.subject
                and message.at - row.at <= 90
            ]
            if len(recent) == 4:
                delta[2] -= 0.06
                reasons.append("flood")
            own_index = next(
                (i for i in range(len(rows) - 1, -1, -1) if rows[i].own), -1
            )
            if (
                own_index >= 0
                and len(rows) - own_index == 3
                and not direct
                and not any(row.to_bot for row in rows[own_index + 1 :])
            ):
                delta[2] -= 0.05
                reasons.append("unanswered")
            if message.subject and message.message_id and persona:
                previous = await self.runtime.store.call(
                    self.runtime.store.state.read_state, message, persona
                )
                if (
                    previous
                    and previous["last_interaction"]
                    and message.at - previous["last_interaction"] > 21600
                ):
                    if not any(row.subject == message.subject for row in rows):
                        delta[0] -= 0.04
                        delta[1] += 0.05
                        reasons.append("absence")
            if set(reasons) & {"hostility", "flood", "unanswered", "absence"}:
                delta = [
                    item * self.runtime.options.get("affect_negative_gain", 1.5)
                    for item in delta
                ]
            if not message.message_id or not persona:
                delta = [0, 0, 0]
            mini = False
            if self.runtime.adapter._mini_enabled():
                fact = FACT.fullmatch(message.text)
                mini = f"{fact[1]}{fact[2]}" if fact else True
            state, fresh = await self.runtime.store.call(
                self.runtime.store.state.observe, message, persona, delta, reasons, mini
            )
            if (
                state is None
                or not fresh
                or not self.runtime.current_generation(message, state["epoch"])
            ):
                return
            if wake:
                event.is_at_or_wake_command = True
                event.set_extra("xinxiang_source", wake_decision.source)
            if message.group:
                self.runtime.groups.add(group_key, message)
            self.runtime.prompts.add((message.platform, message.umo), message)
            collaborative = (
                direct
                and sum(
                    not row.own
                    and row.subject == message.subject
                    and jaccard(row.text, message.text) > 0.4
                    for row in rows[-8:]
                )
                >= 2
            )
            target = message.group and self.runtime.adapter._listed(
                "chime_enabled_groups", message
            )
            reason, value, factors = wake_decision.reason or "not_target", None, {}
            if target:
                if direct:
                    reason = wake_decision.reason or ("name" if wake else "host_wake")
                elif wake_decision.reason:
                    # 名称判断已决定不触发，评分路径不覆盖这个结果。
                    reason = wake_decision.reason
                elif not message.text:
                    reason = "empty_message"
                else:
                    value, factors, reason = score(
                        message,
                        scene,
                        state["affect"],
                        state["effective"],
                        state["rank"],
                        self.runtime.options.get("chime_threshold", 0.60),
                    )
            self.runtime.inbound[event] = Inbound(
                message,
                persona,
                state["epoch"],
                direct,
                target,
                reason,
                collaborative,
            )
            if target or wake or wake_decision.reason:
                await self.runtime.store.call(
                    self.runtime.store.chime.decision,
                    message,
                    {
                        "rules": RULE_VERSION,
                        "reason": reason,
                        "score": value,
                        "factors": factors,
                        "judge_provider": wake_decision.provider_id,
                        "coverage": "ready" if scene.ready else "warmup",
                        "source": wake_decision.source
                        if wake or wake_decision.reason
                        else "shadow"
                        if self.runtime.options["shadow_mode"]
                        else "score",
                    },
                )
        except (
            ValueError,
            TypeError,
            AttributeError,
            RuntimeError,
            OSError,
            sqlite3.Error,
        ) as exc:
            self.runtime.logger.warning(
                "Xinxiang input skipped: %s", type(exc).__name__
            )
        finally:
            if processing_key is not None:
                self.processing.discard(processing_key)
