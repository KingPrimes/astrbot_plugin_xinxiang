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
            raw, mentions_bot = self.runtime.adapter._message(event)
            if not raw.platform or (not raw.group and not event.is_private_chat()):
                return
            if raw.platform_event:
                return
            if raw.message_id:
                key = raw.platform, raw.session, raw.message_id
                if key in self.processing:
                    return
                self.processing.add(key)
                processing_key = key
            group_key = (raw.platform, raw.session)
            rows = (
                self.runtime.groups.records(group_key, raw.at) if raw.group else ()
            )
            scene = (
                self.runtime.groups.scene(group_key, raw.at, raw)
                if raw.group
                else Scene()
            )
            if raw.own:
                if raw.group and raw.text:
                    self.runtime.groups.add(group_key, raw)
                return
            command = self.runtime.adapter._command(event)

            # 分段消息防抖：按心象自己的真实身份键缓冲，不用宿主原始 session_id，
            # 避免群里不同发言人被误拼成一句话。
            fragment_key = (
                (raw.platform, raw.session, raw.subject) if raw.subject else None
            )
            replay = fragment_key is not None and self.runtime.fragments.consume_replay(
                raw.message_id
            )
            merged = None
            if fragment_key is not None and not replay:
                if (
                    command
                    or event.is_stopped()
                    or not self.runtime.options.get("debounce_enabled")
                ):
                    self.runtime.fragments.release(fragment_key)
                else:
                    merged = self.runtime.fragments.absorb(fragment_key, raw)
            message = merged if merged is not None else raw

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
                if raw.group and self.runtime.adapter._listed(
                    "chime_enabled_groups", raw
                ):
                    await self.runtime.store.call(
                        self.runtime.store.chime.decision,
                        raw,
                        {
                            "rules": RULE_VERSION,
                            "reason": "command" if command else "stopped",
                            "source": "shadow"
                            if self.runtime.options["shadow_mode"]
                            else "score",
                        },
                    )
                return
            # 情绪与 mini 记忆只使用本条真实消息的原文（raw），不受分段合并影响，
            # 避免同一句话被拆成多条时重复计入已经记过的那一段。
            delta, reasons = [0.0, 0.0, 0.0], []
            if not replay:
                if direct and HOSTILE.search(raw.text):
                    delta = [-0.08, 0.08, -0.08]
                    reasons.append("hostility")
                elif direct and THANKS.search(raw.text):
                    delta[0] += 0.07
                    reasons.append("thanks")
                recent = [
                    row
                    for row in rows
                    if raw.subject
                    and row.subject == raw.subject
                    and raw.at - row.at <= 90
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
                if raw.subject and raw.message_id and persona:
                    previous = await self.runtime.store.call(
                        self.runtime.store.state.read_state, raw, persona
                    )
                    if (
                        previous
                        and previous["last_interaction"]
                        and raw.at - previous["last_interaction"] > 21600
                    ):
                        if not any(row.subject == raw.subject for row in rows):
                            delta[0] -= 0.04
                            delta[1] += 0.05
                            reasons.append("absence")
                if set(reasons) & {"hostility", "flood", "unanswered", "absence"}:
                    delta = [
                        item * self.runtime.options.get("affect_negative_gain", 1.5)
                        for item in delta
                    ]
            if not raw.message_id or not persona:
                delta = [0, 0, 0]
            mini = False
            if not replay and self.runtime.adapter._mini_enabled():
                fact = FACT.fullmatch(raw.text)
                mini = f"{fact[1]}{fact[2]}" if fact else True
            state, fresh = await self.runtime.store.call(
                self.runtime.store.state.observe, raw, persona, delta, reasons, mini
            )
            if (
                state is None
                or not fresh
                or not self.runtime.current_generation(raw, state["epoch"])
            ):
                return
            if raw.group:
                self.runtime.groups.add(group_key, raw)
            self.runtime.prompts.add((raw.platform, raw.umo), raw)
            collaborative = (
                direct
                and sum(
                    not row.own
                    and row.subject == raw.subject
                    and jaccard(row.text, raw.text) > 0.4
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

            # 真正会触发回复的只有三种信号：心象自己判定唤醒、宿主已经唤醒
            # （真实 @、私聊默认皆属此类），或接话评分过了阈值——只在这三种
            # 情况下才值得为"说完没有"额外跑一次分类器，避免普通群消息也被拦一道。
            debounce_candidate = bool(
                wake or event.is_at_or_wake_command or reason == "above_threshold"
            )
            if (
                fragment_key is not None
                and not replay
                and self.runtime.options.get("debounce_enabled")
            ):
                if debounce_candidate:
                    complete = await self.runtime.fragments.classify(message.text)
                    limit = self.runtime.options.get("debounce_max_fragments", 6)
                    if (
                        not complete
                        and self.runtime.fragments.count(fragment_key) < limit
                    ):
                        if event.is_at_or_wake_command:
                            # 宿主已经默认唤醔（私聊或真实 @），心象要按住就必须
                            # 主动撤销这个标志，否则宿主仍会按半句话继续回复。
                            event.is_at_or_wake_command = False
                        self.runtime.fragments.hold(
                            fragment_key, message, event, state["epoch"]
                        )
                        return
                    self.runtime.fragments.release(fragment_key)
                elif merged is not None:
                    # 合并后仍不构成候选，放弃这条已经等待中的线索。
                    self.runtime.fragments.release(fragment_key)

            if wake:
                event.is_at_or_wake_command = True
                event.set_extra("xinxiang_source", wake_decision.source)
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
