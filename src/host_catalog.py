"""通过宿主查询接口读取会话元数据，不绑定宿主数据库表结构。"""

from datetime import timezone

from astrbot.api.platform import MessageSession, MessageType


def _timestamp(value):
    if value is None:
        return 0.0
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


async def known_sessions(context, search, limit):
    db = context.get_db()
    conversations, _ = await db.get_filtered_conversations(
        page=1, page_size=limit, search_query=search, include_history=False
    )
    aliases = await db.get_umo_aliases()
    by_umo = {alias.umo: alias for alias in aliases}
    last_seen = {}
    for row in (*conversations, *aliases):
        umo = row.umo if hasattr(row, "umo") else row.user_id
        if umo:
            last_seen[umo] = max(last_seen.get(umo, 0), _timestamp(row.updated_at))
    results = []
    for value, modified in sorted(
        last_seen.items(), key=lambda item: item[1], reverse=True
    ):
        alias = by_umo.get(value)
        name = (alias.user_alias or alias.auto_name or "") if alias else ""
        if search and not any(
            search.casefold() in text.casefold()
            for text in (value, name, alias.auto_name or "" if alias else "")
        ):
            continue
        try:
            parsed = MessageSession.from_str(value)
        except ValueError:
            continue
        group = ""
        if parsed.message_type == MessageType.GROUP_MESSAGE:
            session_id = parsed.session_id
            # 从宿主补已知的共享群会话。隔离会话的真实群 ID 以心象观测为准。
            cfg = context.get_config(umo=value)
            isolated = cfg.get("platform_settings", {}).get("unique_session")
            if isolated is False and not any(char in session_id for char in ":_%"):
                group = "group:" + session_id
        results.append(
            {
                "platform": parsed.platform_id,
                "umo": value,
                "session": group,
                "name": name,
                "last_seen": modified or None,
            }
        )
        if len(results) >= limit:
            break
    return results
