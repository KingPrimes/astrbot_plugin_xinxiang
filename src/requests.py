"""向模型请求注入临时状态，并在 agent 开始和完成时更新进度。"""

import asyncio
import sqlite3
from dataclasses import replace
from time import time

from astrbot.api.event import AstrMessageEvent
from astrbot.api.agents import TextPart
from astrbot.api.provider import LLMResponse, ProviderRequest

from .prompt import mood_text, render
from .rules import REFUSAL, THANKS
from .scene import Scene


class RequestService:
    def __init__(self, runtime):
        self.runtime = runtime

    async def inject_state(self, event: AstrMessageEvent, req: ProviderRequest):
        """确认请求可见范围，再生成受长度约束的临时附加内容。"""
        inbound = self.runtime.inbound.get(event)
        if (
            self.runtime.store is None
            or not self.runtime.options["inject_enabled"]
            or inbound is None
        ):
            return
        if any(req is existing for existing in inbound.requests):
            return
        try:
            message = replace(inbound.message, at=time())
            privacy_revision = self.runtime.privacy_revisions[message.platform]
            cfg = self.runtime.adapter._host_config(event)
            persona = await self.runtime.adapter._persona(event, cfg)
            if not persona:
                return
            inbound.persona = persona
            state = await self.runtime.store.call(
                self.runtime.store.state.read_state, message, persona
            )
            if state is None or state["epoch"] != inbound.epoch:
                return
            has_scope = bool(
                req.conversation and req.conversation.user_id == message.umo
            )
            scene = (
                self.runtime.prompts.scene((message.platform, message.umo), message.at)
                if has_scope
                else Scene()
            )
            fact = ""
            if has_scope and self.runtime.adapter._mini_enabled(cfg):
                try:
                    async with asyncio.timeout(
                        self.runtime.options.get("memory_read_timeout_ms", 50) / 1000
                    ):
                        fact = await self.runtime.store.call(
                            self.runtime.store.records.fact, message
                        )
                        if not scene.topic:
                            recent = await self.runtime.store.call(
                                self.runtime.store.records.recent, message, 20
                            )
                            summary = self.runtime.prompts.summarize(
                                replace(
                                    message, text=row["text"], subject=row["subject"]
                                )
                                for row in reversed(recent)
                            )
                            scene = Scene(topic=summary[0], questions=summary[1])
                except TimeoutError:
                    pass
            if not self.runtime.current_generation(message, inbound.epoch):
                return
            if privacy_revision != self.runtime.privacy_revisions[message.platform]:
                return
            locked = self.runtime.moods.get((message.platform, persona))
            current_mood = mood_text(persona, state["turns"], state["affect"][0])
            turns = (
                state["turns"]
                if state["turns"]
                >= self.runtime.options.get("affinity_cold_start_turns", 3)
                else None
            )
            args = (
                state["affect"],
                state["effective"],
                state["rank"],
                state["bond"],
                turns,
                scene,
                fact,
                min(320, self.runtime.options.get("inject_budget_chars", 320)),
            )
            _, behavior = render(*args, mood=current_mood)
            if (
                locked
                and locked["left"] > 0
                and locked["behavior"] == behavior
                and max(abs(a - b) for a, b in zip(locked["affect"], state["affect"]))
                <= 0.12
            ):
                current_mood = locked["text"]
            else:
                locked = {
                    "text": current_mood,
                    "behavior": behavior,
                    "affect": state["affect"],
                    "left": self.runtime.options.get("affect_lock_turns", 3),
                }
                self.runtime.moods[(message.platform, persona)] = locked
            mood = current_mood + (" Still settling." if state["residual"] else "")
            block, _ = render(*args, mood=mood)
            if not block:
                return
            part = TextPart(text=block)
            part.mark_as_temp()
            req.extra_user_content_parts.append(part)
            inbound.requests.append(req)
            inbound.injection = (persona, state["residual"], locked)
        except (
            AttributeError,
            ValueError,
            RuntimeError,
            OSError,
            sqlite3.Error,
        ) as exc:
            self.runtime.logger.warning(
                "Xinxiang injection skipped: %s", type(exc).__name__
            )

    async def agent_begin(self, event: AstrMessageEvent, run_context):
        """真正开始生成时才消耗文案锁和余温，重复回调按同一轮处理。"""
        inbound = self.runtime.inbound.get(event)
        if not self.runtime.store or inbound is None or inbound.started:
            return
        inbound.started = True
        if inbound.message.group:
            self.runtime.routing._track(event, inbound.message)
        if (
            inbound.candidate
            and not inbound.direct
            and not event.get_extra("xinxiang_attempt")
        ) or event.get_extra("xinxiang_source") in {
            "name",
            "name_llm",
            "name_provider",
            "name_decision",
        }:
            try:
                await self.runtime.store.call(
                    self.runtime.store.chime.decision_outcome,
                    inbound.message,
                    {"host_processed": True},
                )
            except (RuntimeError, OSError, sqlite3.Error):
                pass
        await self.runtime.routing._attempt_update(event, "started")
        if injection := inbound.injection:
            persona, residual, locked = injection
            try:
                consumed = await self.runtime.store.call(
                    self.runtime.store.affect.consume,
                    inbound.message,
                    persona,
                    inbound.epoch,
                    residual,
                )
                if consumed:
                    locked["left"] = max(0, locked["left"] - 1)
            except (RuntimeError, OSError, sqlite3.Error):
                pass

    async def agent_done(
        self, event: AstrMessageEvent, run_context, response: LLMResponse
    ):
        """最终助手输出可用时提交关系更新和生成结果。"""
        inbound = self.runtime.inbound.get(event)
        if not self.runtime.store or inbound is None or not inbound.started:
            return
        if inbound.completed:
            return
        inbound.completed = True
        complete = bool(
            response
            and response.role == "assistant"
            and not response.is_chunk
            and (
                (response.completion_text or "").strip()
                or getattr(response.result_chain, "chain", None)
            )
        )
        if not complete or event.is_stopped():
            await self.runtime.routing._attempt_update(
                event, "failed", "empty_or_interrupted"
            )
            return
        await self.runtime.routing._attempt_update(
            event, "completed", "generation_complete"
        )
        message = replace(inbound.message, at=time())
        positive = inbound.direct and bool(THANKS.search(message.text))
        gain = 0.5 * sum((inbound.direct, positive, inbound.collaborative))
        trust = 0.1 * inbound.direct + 0.2 * positive + 0.8 * inbound.collaborative
        try:
            await self.runtime.store.call(
                self.runtime.store.relationship.complete,
                message,
                inbound.persona,
                inbound.epoch,
                gain,
                trust,
                inbound.direct and bool(REFUSAL.search(message.text)),
                inbound.collaborative,
            )
        except (RuntimeError, OSError, sqlite3.Error) as exc:
            self.runtime.logger.warning(
                "Xinxiang interaction update skipped: %s", type(exc).__name__
            )
