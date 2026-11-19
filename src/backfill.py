"""从符合当前群范围的宿主记录回填冷启动上下文。"""

import asyncio
import sqlite3
from dataclasses import replace
from datetime import timezone
from time import time


async def backfill_group(runtime, event, message):
    """原生处理后才补入历史。该消息已经评分，补入的数据仅供后续消息使用。"""
    history_id = event.get_extra("_current_platform_message_history_id")
    config = runtime.adapter._host_config(event) or {}
    if (
        not history_id
        or config.get("platform_settings", {}).get("unique_session") is not False
        or not config.get("provider_ltm_settings", {}).get(
            "group_message_history_enable"
        )
        or event.get_session_id() != event.get_group_id()
    ):
        return
    key = message.platform, message.session
    records = runtime.groups.records(key, time())
    if len(records) != 1 or records[0].message_id != message.message_id:
        return
    try:
        async with asyncio.timeout(0.10):
            # History has only the adapter sender ID, so use the strictest cutoff for the platform.
            cutoff = await runtime.store.call(
                runtime.store.privacy.platform_cutoff, message.platform
            )
            rows = await runtime.context.message_history_manager.get(
                message.platform, message.umo, page=1, page_size=30
            )
            if cutoff != await runtime.store.call(
                runtime.store.privacy.platform_cutoff, message.platform
            ):
                return
    except (TimeoutError, AttributeError, OSError, RuntimeError, sqlite3.Error):
        return
    if any(platform == message.platform for platform, _ in runtime.deleting):
        return
    older = []
    for row in rows:
        if not row.id or row.id >= history_id or row.user_id != message.umo:
            continue
        if row.content.get("type") != "user":
            continue
        created = row.created_at
        if not created:
            continue
        stamp = (
            created if created.tzinfo else created.replace(tzinfo=timezone.utc)
        ).timestamp()
        if not max(cutoff, time() - runtime.groups.idle) < stamp < message.at:
            continue
        text = "".join(
            str(item.get("text", ""))
            for item in row.content.get("message", ())
            if item.get("type") == "plain"
        ).strip()[:200]
        if text:
            older.append(
                replace(
                    message,
                    at=stamp,
                    text=text,
                    message_id=f"host-history:{row.id}",
                    subject="",
                    display_name="",
                    target="",
                    synthetic=True,
                    to_bot=False,
                )
            )
    runtime.groups.prepend(key, older, time())
