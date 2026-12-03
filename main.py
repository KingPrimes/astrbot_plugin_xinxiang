"""AstrBot 插件入口，负责注册消息钩子、模型钩子和运维命令。"""

from sys import maxsize

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star

from .src.overview_view import OverviewView
from .src.runtime import Runtime
from .src.settings_view import SettingsView


class XinxiangPlugin(Star):
    """将 AstrBot 生命周期委托给心象运行时。"""

    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.runtime = Runtime(context, config, self.logger)
        self.settings = SettingsView(
            config, self.runtime, self.logger, apply_settings=self.apply_settings
        )
        self.settings.register(context)
        self.overview = OverviewView(self.runtime, config)
        self.overview.register(context)

    async def initialize(self):
        await self.runtime.initialize()

    async def terminate(self):
        await self.runtime.terminate()

    async def apply_settings(self):
        """保存配置后重建心象服务，配置视图和消息钩子共用新的运行时。"""
        await self.runtime.terminate()
        self.runtime = Runtime(self.context, self.settings.config, self.logger)
        self.settings.runtime = self.runtime
        self.overview.runtime = self.runtime
        await self.runtime.initialize()

    @filter.event_message_type(filter.EventMessageType.ALL, priority=maxsize - 1)
    async def before_native(self, event: AstrMessageEvent):
        await self.runtime.incoming.before_native(event)

    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE, priority=maxsize - 3
    )
    async def after_native(self, event: AstrMessageEvent):
        await self.runtime.routing.after_native(event)

    @filter.on_waiting_llm_request()
    async def request_waiting(self, event: AstrMessageEvent):
        await self.runtime.routing.request_waiting(event)

    @filter.on_llm_request()
    async def inject_state(self, event: AstrMessageEvent, req: ProviderRequest):
        await self.runtime.requests.inject_state(event, req)

    @filter.on_agent_begin()
    async def agent_begin(self, event: AstrMessageEvent, run_context):
        await self.runtime.requests.agent_begin(event, run_context)

    @filter.on_agent_done()
    async def agent_done(
        self, event: AstrMessageEvent, run_context, response: LLMResponse
    ):
        await self.runtime.requests.agent_done(event, run_context, response)

    @filter.after_message_sent()
    async def after_sent(self, event: AstrMessageEvent):
        await self.runtime.routing.after_sent(event)

    @filter.command_group("心象")
    def commands(self):
        """心象状态与运维命令。"""

    @commands.command("状态")
    async def status_command(self, event: AstrMessageEvent):
        """在私聊查看关系档位和心象运行状态。"""
        async for result in self.runtime.commands.status_command(event):
            yield result

    @commands.command("历史")
    async def history_command(
        self,
        event: AstrMessageEvent,
        start: str = "",
        end: str = "",
        status: str = "all",
        page: int = 1,
    ):
        """按日期、状态和页码查看本人记录。"""
        async for result in self.runtime.commands.history_command(
            event, start, end, status, page
        ):
            yield result

    @commands.command("导出")
    async def export_command(
        self, event: AstrMessageEvent, start: str = "", end: str = "", page: int = 1
    ):
        """分页导出本人的有效记录。"""
        async for result in self.runtime.commands.export_command(
            event, start, end, page
        ):
            yield result

    @commands.command("历史用户")
    @filter.permission_type(filter.PermissionType.ADMIN)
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
        """管理员在私聊中按平台和主体查询历史，查询记入审计。"""
        async for result in self.runtime.commands.admin_history(
            event, platform, subject, start, end, status, page
        ):
            yield result

    @commands.command("删除")
    async def delete_command(self, event: AstrMessageEvent):
        """软删除本人记录，保留历史查询入口。"""
        async for result in self.runtime.commands.delete_command(event):
            yield result

    @commands.command("删除用户")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def admin_delete(self, event: AstrMessageEvent, platform: str, subject: str):
        """管理员在私聊中软删除指定主体的记录。"""
        async for result in self.runtime.commands.admin_delete(
            event, platform, subject
        ):
            yield result

    @commands.command("清理事件")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def purge_events(self, event: AstrMessageEvent):
        """软删除由平台事件生成的伪主体。"""
        async for result in self.runtime.commands.purge_events_command(event):
            yield result

    @commands.command("重建好感")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def rebuild_command(self, event: AstrMessageEvent):
        """从当前代际的有效历史重建好感投影。"""
        async for result in self.runtime.commands.rebuild_command(event):
            yield result

    @commands.command("影子概览")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def shadow_command(self, event: AstrMessageEvent, platform: str, group: str):
        """汇总指定群的影子判定及宿主接手次数。"""
        async for result in self.runtime.commands.shadow_command(
            event, platform, group
        ):
            yield result
