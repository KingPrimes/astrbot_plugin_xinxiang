"""处理状态、历史和软删除命令，并检查私聊身份及管理员权限。"""

import json
from datetime import date, datetime, timedelta
from time import time

from astrbot.api.event import AstrMessageEvent

from .rules import TIERS


class CommandService:
    def __init__(self, runtime):
        self.runtime = runtime

    async def status_command(self, event: AstrMessageEvent):
        if not event.is_private_chat():
            yield event.plain_result("请在私聊查看心象状态。")
            return
        if not self.runtime.store:
            yield event.plain_result(
                f"心象存储不可用。{self.runtime.degraded or '插件已停用'}"
            )
            return
        message, _ = self.runtime.adapter._message(event)
        state = await self.runtime.store.call(
            self.runtime.store.state.read_state, message, ""
        )
        rank = TIERS[state["rank"]] if state and message.subject else "身份未确认"
        report = [
            f"关系档位 {rank}",
            f"影子模式 {'开启' if self.runtime.options['shadow_mode'] else '关闭'}",
        ]
        if event.is_admin():
            report.append(f"近期观察到非 @ 消息的群数 {len(self.runtime.coverage)}")
            report.extend(
                f"{platform}/{group} {reason}"
                for (platform, group), reason in self.runtime.blocking.items()
            )
            for attempt in await self.runtime.store.read(
                self.runtime.store.chime.status
            ):
                age = int(time() - attempt["reserved"])
                report.append(
                    f"{attempt['id']} {attempt['state']} {age} 秒"
                    + ("，超时待宿主结束" if attempt["stalled"] else "")
                )
        yield event.plain_result("\n".join(report))

    def _private_subject(self, event):
        if self.runtime.store is None or not event.is_private_chat():
            return None
        message, _ = self.runtime.adapter._message(event)
        return message if message.subject and message.platform else None

    def _period(self, start, end):
        left = (
            datetime.combine(
                date.fromisoformat(start), datetime.min.time(), self.runtime.timezone
            ).timestamp()
            if start
            else 0
        )
        right = (
            datetime.combine(
                date.fromisoformat(end) + timedelta(days=1),
                datetime.min.time(),
                self.runtime.timezone,
            ).timestamp()
            if end
            else time() + 1
        )
        if left >= right:
            raise ValueError("Invalid date range")
        return left, right

    async def _history_report(
        self, platform, subject, start, end, status, page, actor=None, *, as_json=False
    ):
        """使用相同的日期和分页规则生成历史输出或本人导出的 JSON。"""
        if (
            status not in ("all", "active", "deleted", "archived")
            or not 1 <= page <= 10000
        ):
            return "状态可选 all、active、deleted 或 archived，页码从 1 开始。"
        try:
            left, right = self._period(start, end)
        except ValueError:
            return "日期请用 YYYY-MM-DD，结束日期不能早于起始日期。"
        # 管理员代查（actor 非空）要写审计记录，走写入队列；自助查询是纯读，
        # 走独立的只读线程池，不必排在聊天写入后面。
        executor = self.runtime.store.call if actor else self.runtime.store.read
        rows, more = await executor(
            self.runtime.store.records.history,
            platform,
            subject,
            left,
            right,
            status,
            page - 1,
            actor,
        )
        if as_json:
            # 管理员代查他人（actor 非空）时不暴露第三方对话原文，
            # 和下面纯文本分支的 actor is None 判断保持一致。
            fields = {
                "mini": () if actor is not None else ("text",),
                "fact": () if actor is not None else ("text",),
                "affect": ("delta", "rules"),
                "relation": ("delta", "rules"),
                "decision": ("reason", "score", "factors"),
                "attempt": ("state", "delivery"),
            }
            for row in rows:
                data = json.loads(row["data"])
                row["data"] = {
                    key: data[key] for key in fields[row["kind"]] if key in data
                }
            return json.dumps(
                {"page": page, "has_more": more, "records": rows}, ensure_ascii=False
            )
        labels = {
            "mini": "消息",
            "fact": "自述",
            "affect": "情绪更新",
            "relation": "关系更新",
            "decision": "判定",
            "attempt": "接话尝试",
        }
        output = []
        for row in rows:
            when = datetime.fromtimestamp(row["at"], self.runtime.timezone).strftime(
                "%Y-%m-%d %H:%M"
            )
            flags = [
                f"{text} {datetime.fromtimestamp(row[field], self.runtime.timezone):%Y-%m-%d %H:%M}"
                for field, text in (("deleted_at", "软删除"), ("archived_at", "归档"))
                if row[field] is not None
            ]
            output.append(
                f"#{row['id']} {when} {labels[row['kind']]} {' / '.join(flags) or '有效'}"
            )
            if row["kind"] in ("mini", "fact") and actor is None:
                output.append(json.loads(row["data"]).get("text", ""))
        if more:
            output.append(f"还有后续记录，下一页 {page + 1}。")
        return "\n".join(output) or "该范围没有记录。"

    async def history_command(
        self,
        event: AstrMessageEvent,
        start: str = "",
        end: str = "",
        status: str = "all",
        page: int = 1,
    ):
        message = self._private_subject(event)
        result = (
            await self._history_report(
                message.platform, message.subject, start, end, status, page
            )
            if message
            else "请在私聊以可验证身份查询本人历史。"
        )
        yield event.plain_result(result)

    async def export_command(
        self, event: AstrMessageEvent, start: str = "", end: str = "", page: int = 1
    ):
        message = self._private_subject(event)
        result = (
            await self._history_report(
                message.platform,
                message.subject,
                start,
                end,
                "active",
                page,
                as_json=True,
            )
            if message
            else "请在私聊以可验证身份导出本人数据。"
        )
        yield event.plain_result(result)

    async def admin_history(
        self,
        event: AstrMessageEvent,
        platform: str,
        subject: str,
        start: str,
        end: str,
        status: str = "all",
        page: int = 1,
    ):
        actor = self._private_subject(event)
        result = (
            await self._history_report(
                platform,
                subject,
                start,
                end,
                status,
                page,
                self.runtime.store.marker(actor.platform, actor.subject),
            )
            if actor and event.is_admin()
            else "此命令仅限宿主管理员在私聊使用。"
        )
        yield event.plain_result(result)

    async def _delete_subject(self, platform, subject, actor):
        """先使内存视图失效，再提交删除操作，阻止尚未完成的请求使用旧视图。"""
        key = platform, subject
        if key in self.runtime.deleting:
            return "此身份已有软删除操作正在处理。"
        self.runtime.deleting.add(key)
        self.runtime.privacy_revisions[platform] += 1
        self.runtime.groups.remove_subject(platform, subject)
        self.runtime.prompts.remove_subject(platform, subject)
        try:
            self.runtime.generations[key] = await self.runtime.store.call(
                self.runtime.store.privacy.delete_subject,
                platform,
                subject,
                self.runtime.store.marker(actor.platform, actor.subject),
            )
        finally:
            self.runtime.privacy_revisions[platform] += 1
            self.runtime.moods = {
                key: value
                for key, value in self.runtime.moods.items()
                if key[0] != platform
            }
            self.runtime.deleting.discard(key)
        return "记录已软删除。原始记录保留，可通过 /心象 历史 查询。"

    async def delete_command(self, event: AstrMessageEvent):
        actor = self._private_subject(event)
        result = (
            await self._delete_subject(actor.platform, actor.subject, actor)
            if actor
            else "请在私聊以可验证身份软删除本人记录。"
        )
        yield event.plain_result(result)

    async def admin_delete(self, event: AstrMessageEvent, platform: str, subject: str):
        actor = self._private_subject(event)
        result = (
            await self._delete_subject(platform, subject, actor)
            if actor and event.is_admin()
            else "此命令仅限宿主管理员在私聊使用。"
        )
        yield event.plain_result(result)

    async def purge_events_command(self, event: AstrMessageEvent):
        """软删除平台事件生成的伪主体，历史记录仍可通过后台查询。"""
        actor = self._private_subject(event)
        if actor is None or not event.is_admin():
            yield event.plain_result("此命令仅限宿主管理员在私聊使用。")
            return
        found = await self.runtime.store.read(
            self.runtime.store.privacy.event_subjects, actor.platform
        )
        for subject in found:
            await self._delete_subject(actor.platform, subject, actor)
        yield event.plain_result(
            f"已软删除 {len(found)} 个平台事件主体。"
            if found
            else "没有需要清理的平台事件主体。"
        )

    async def rebuild_command(self, event: AstrMessageEvent):
        if (
            not event.is_admin()
            or not event.is_private_chat()
            or not self.runtime.store
        ):
            yield event.plain_result("此命令仅限宿主管理员在私聊使用，且需存储可用。")
            return
        count = await self.runtime.store.call(self.runtime.store.relationship.rebuild)
        yield event.plain_result(f"已重建 {count} 个当前有效关系状态。")

    async def shadow_command(self, event: AstrMessageEvent, platform: str, group: str):
        if (
            not self.runtime.store
            or not event.is_admin()
            or not event.is_private_chat()
        ):
            yield event.plain_result("此命令仅限宿主管理员在私聊使用。")
            return
        session = group if group.startswith("group:") else f"group:{group}"
        rows = await self.runtime.store.read(
            self.runtime.store.chime.shadow_report, platform, session
        )
        lines = [
            f"{row['reason']} {row['count']} 条，其中宿主已接手 {row['native']} 条"
            for row in rows
        ]
        yield event.plain_result("\n".join(lines) or "该群暂时没有影子样本。")
