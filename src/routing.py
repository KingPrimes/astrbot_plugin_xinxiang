"""检查宿主接话门槛并跟踪已预留的尝试。"""

import asyncio
import sqlite3

from astrbot.api.event import AstrMessageEvent

from .backfill import backfill_group
from .rules import RULE_VERSION


class RoutingService:
    def __init__(self, runtime):
        self.runtime = runtime

    def _execution_block(self, event, message):
        """读取目标会话的生效配置，判断当前消息能否由心象接手。"""
        cfg = self.runtime.adapter._host_config(event)
        group_key = message.platform, message.session
        native = (
            (cfg or {})
            .get("provider_ltm_settings", {})
            .get("active_reply", {})
            .get("enable")
        )
        if native is not False:
            self.runtime.blocking[group_key] = "宿主原生随机接话未明确关闭"
            return "native_active_reply"
        self.runtime.blocking.pop(group_key, None)
        if (
            not self.runtime.options["chime_enabled"]
            or self.runtime.options["shadow_mode"]
        ):
            return "shadow_or_disabled"
        if not self.runtime.adapter._listed("chime_enabled_groups", message):
            return "not_target"
        version = (
            f"{RULE_VERSION}@{self.runtime.options.get('chime_threshold', 0.60):.3f}"
        )
        if (
            f"{message.platform}/{message.session}={version}"
            not in self.runtime.options.get("chime_calibrations", [])
        ):
            return "calibration_required"
        if self.runtime.adapter._listed(
            "blacklist", message, subject=True
        ) or self.runtime.adapter._listed("graylist", message, subject=True):
            return "blocked"
        if self.runtime.options.get("whitelist") and not self.runtime.adapter._listed(
            "whitelist", message
        ):
            return "not_whitelisted"
        if self.runtime.active.get(group_key):
            return "active_run"
        if (
            event.is_at_or_wake_command
            or event.is_stopped()
            or event.call_llm
            or event.get_extra("provider_request") is not None
            or event._has_send_oper
        ):
            return "host_handled"
        if not cfg.get("provider_settings", {}).get("enable", True):
            return "provider_disabled"
        prefix = cfg.get("provider_settings", {}).get("wake_prefix", "")
        for bot_prefix in cfg.get("wake_prefix", []):
            if prefix.startswith(bot_prefix):
                prefix = prefix[len(bot_prefix) :]
        text = event.message_str or ""
        if event.get_platform_name() == "lark":
            text = text.lstrip()
        if (
            prefix
            and event.get_platform_name() != "webchat"
            and not text.startswith(prefix)
        ):
            return "provider_prefix"
        return ""

    async def after_native(self, event: AstrMessageEvent):
        """在原生处理之后复查路由条件，通过后由数据库分配唯一群占位。"""
        inbound = self.runtime.inbound.get(event)
        if self.runtime.store is None or inbound is None:
            return
        message = inbound.message
        try:
            await backfill_group(self.runtime, event, message)
            if not inbound.candidate or not self.runtime.current_generation(
                message, inbound.epoch
            ):
                return
            if event.call_llm or event.get_extra("provider_request") is not None:
                await self.runtime.store.call(
                    self.runtime.store.chime.decision_outcome,
                    message,
                    {"host_processed": True},
                )
                return
            gate = self._execution_block(event, message)
            if inbound.reason != "above_threshold" or gate:
                if gate and not self.runtime.options["shadow_mode"]:
                    await self.runtime.store.call(
                        self.runtime.store.chime.decision_outcome,
                        message,
                        {"execution": gate},
                    )
                return
            task = asyncio.current_task()
            if task is None or not getattr(
                task.get_coro(), "__qualname__", ""
            ).endswith("PipelineScheduler.execute"):
                await self.runtime.store.call(
                    self.runtime.store.chime.decision_outcome,
                    message,
                    {"execution": "untracked_task"},
                )
                return
            reserve_task = self.runtime._schedule(
                self.runtime.store.call(
                    self.runtime.store.chime.reserve, message, inbound.epoch
                )
            )
            try:
                attempt, outcome = await asyncio.shield(reserve_task)
            except asyncio.CancelledError:

                async def release_if_reserved():
                    try:
                        attempt_id, _ = await reserve_task
                        if attempt_id and self.runtime.store:
                            await self.runtime.store.call(
                                self.runtime.store.chime.attempt_event,
                                attempt_id,
                                "release",
                                "cancelled",
                            )
                    except (RuntimeError, OSError, sqlite3.Error):
                        self.runtime.logger.warning(
                            "Xinxiang could not account for an interrupted reservation"
                        )

                self.runtime._schedule(release_if_reserved())
                raise
            if not attempt:
                await self.runtime.store.call(
                    self.runtime.store.chime.decision_outcome,
                    message,
                    {"execution": outcome},
                )
                return
            gate = self._execution_block(event, message)
            if gate or not self.runtime.current_generation(message, inbound.epoch):
                await self.runtime.store.call(
                    self.runtime.store.chime.attempt_event,
                    attempt,
                    "release",
                    "route_changed",
                )
                return
            event.set_extra("xinxiang_attempt", attempt)
            event.set_extra("xinxiang_source", "score")
            event.is_at_or_wake_command = True
            self._track(event, message)
        except (
            AttributeError,
            ValueError,
            RuntimeError,
            OSError,
            sqlite3.Error,
        ) as exc:
            self.runtime.logger.warning(
                "Xinxiang chime skipped: %s", type(exc).__name__
            )

    def _track(self, event, message):
        """占位持续到整个事件任务退出，包括模型生成结束后的发送阶段。"""
        if event.get_extra("xinxiang_tracked"):
            return
        task = asyncio.current_task()
        if task is None:
            return
        key = message.platform, message.session
        event.set_extra("xinxiang_tracked", True)
        self.runtime.active[key].add(task)
        attempt = event.get_extra("xinxiang_attempt")
        timer = None
        if attempt:

            async def stall():
                await asyncio.sleep(
                    self.runtime.options.get("chime_stalled_after_seconds", 120)
                )
                if self.runtime.store is not None and not task.done():
                    try:
                        await self.runtime.store.call(
                            self.runtime.store.chime.attempt_event, attempt, "stalled"
                        )
                    except (RuntimeError, sqlite3.Error, OSError):
                        self.runtime.logger.warning(
                            "Xinxiang could not record a stalled attempt"
                        )

            timer = self.runtime._schedule(stall())
            self.runtime.timers.add(timer)
            timer.add_done_callback(self.runtime.timers.discard)
            self.runtime.occupants[attempt] = task

        def done(finished):
            self.runtime.active[key].discard(finished)
            if not self.runtime.active[key]:
                self.runtime.active.pop(key, None)
            if timer:
                timer.cancel()
            if attempt:
                self.runtime.occupants.pop(attempt, None)
                reason = (
                    "cancelled"
                    if finished.cancelled()
                    else "follow_up"
                    if event.get_extra("_follow_up_captured")
                    else "pipeline_finished"
                )
                if self.runtime.store is not None:
                    self.runtime._schedule(
                        self._attempt_update_id(attempt, "release", reason)
                    )

        task.add_done_callback(done)

    async def _attempt_update(self, event, phase, reason=None):
        await self._attempt_update_id(
            event.get_extra("xinxiang_attempt"), phase, reason
        )

    async def _attempt_update_id(self, attempt, phase, reason=None):
        if self.runtime.store is not None and attempt:
            try:
                await self.runtime.store.call(
                    self.runtime.store.chime.attempt_event, attempt, phase, reason
                )
            except (RuntimeError, sqlite3.Error, OSError):
                self.runtime.logger.warning(
                    "Xinxiang could not update attempt phase %s", phase
                )

    async def request_waiting(self, event: AstrMessageEvent):
        inbound = self.runtime.inbound.get(event)
        if self.runtime.store is not None and inbound and inbound.message.group:
            self._track(event, inbound.message)

    async def after_sent(self, event: AstrMessageEvent):
        """记录宿主发送阶段已触发。平台是否送达由接话账本单独记录。"""
        await self._attempt_update(event, "observed")
