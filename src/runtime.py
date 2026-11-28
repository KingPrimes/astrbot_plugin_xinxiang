"""绑定各项服务，并维护插件生命周期内的任务和会话缓存。"""

import asyncio
import sqlite3
from collections import defaultdict, deque
from time import time
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

from astrbot.api.star import Context, StarTools

from .adapter import EventAdapter
from .commands import CommandService
from .debounce import Fragments
from .incoming import InboundService
from .requests import RequestService
from .routing import RoutingService
from .rules import time_window
from .scene import Windows
from .storage import Store
from .wake import WakeService


class Runtime:
    def __init__(self, context: Context, config: dict, logger):
        self.context = context
        self.logger = logger
        self.options = {
            "enable": True,
            "inject_enabled": True,
            "chime_enabled": False,
            "shadow_mode": True,
            "wake_enabled": False,
            "chime_timezone": "Asia/Shanghai",
            "chime_active_hours": ["08:00", "24:00"],
            **config,
        }
        shape = (
            self.options.get("scene_buffer_size", 50),
            self.options.get("scene_window_messages", 12),
            60 * self.options.get("scene_idle_expire_minutes", 30),
            60 * self.options.get("scene_refresh_minutes", 10),
        )
        self.groups, self.prompts = Windows(*shape), Windows(*shape)
        self.inbound = WeakKeyDictionary()
        self.wakes = defaultdict(deque)
        self.active = defaultdict(set)
        self.occupants = {}
        self.moods = {}
        self.coverage = {}
        self.blocking = {}
        self.deleting = set()
        self.generations = {}
        self.privacy_revisions = defaultdict(int)
        self.work = set()
        self.timers = set()
        self.maintenance = None
        self.store = None
        self.degraded = None
        self.started_at = time()
        self.adapter = EventAdapter(self)
        self.wake = WakeService(self)
        self.incoming = InboundService(self)
        self.routing = RoutingService(self)
        self.requests = RequestService(self)
        self.commands = CommandService(self)
        self.fragments = Fragments(self)

    async def initialize(self):
        """在 AstrBot 的插件数据目录加载状态库。数据库不可用时让宿主继续运行。"""
        if not self.options["enable"]:
            return
        try:
            self.timezone = ZoneInfo(self.options["chime_timezone"])
            time_window(time(), self.timezone, self.options["chime_active_hours"])
            self.store = Store(
                StarTools.get_data_dir("astrbot_plugin_xinxiang"), self.options
            )
            await self.store.call(self.store.initialize)
        except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
            if self.store:
                await self.store.close()
                self.store = None
            self.degraded = type(exc).__name__
            self.logger.warning("Xinxiang initialization degraded: %s", self.degraded)
            return
        self.maintenance = asyncio.create_task(self._maintain())

    async def terminate(self):
        """停止维护任务和超时计时器，并等待已提交的写入任务收尾。"""
        if self.maintenance:
            self.maintenance.cancel()
            await asyncio.gather(self.maintenance, return_exceptions=True)
        for timer in tuple(self.timers):
            timer.cancel()
        if self.work:
            await asyncio.gather(*tuple(self.work), return_exceptions=True)
        if self.store:
            store, self.store = self.store, None
            await store.close()

    async def _maintain(self):
        while self.store is not None:
            try:
                await self.store.call(self.store.maintenance.archive, time())
                await self.store.call(self.store.maintenance.checkpoint, time())
            except (OSError, RuntimeError, sqlite3.Error) as exc:
                self.logger.warning(
                    "Xinxiang maintenance failed: %s", type(exc).__name__
                )
            await asyncio.sleep(300)

    def _schedule(self, awaitable):
        task = asyncio.create_task(awaitable)
        self.work.add(task)
        task.add_done_callback(self.work.discard)
        return task

    def current_generation(self, message, epoch):
        """异步操作恢复时核对主体代际，拒绝继续使用软删除前取得的状态。"""
        key = message.platform, message.subject
        return key not in self.deleting and epoch >= self.generations.get(key, 0)
