"""读取 AstrBot 已知的群与会话，仅使用会话标识、别名和更新时间。"""

from astrbot.core.db.po import ConversationV2, UmoAlias
from astrbot.core.umo_alias import parse_umo
from sqlalchemy import func, or_, select, union_all


async def known_sessions(context, search, limit):
    db = context.get_db()
    conversations = ConversationV2.__table__.c
    alias_table = UmoAlias.__table__
    sources = union_all(
        select(conversations.user_id.label("umo"), conversations.updated_at),
        select(alias_table.c.umo, alias_table.c.updated_at),
    ).subquery()
    umo = sources.c.umo
    last_seen = func.max(sources.c.updated_at).label("last_seen")
    query = select(umo, last_seen).where(umo.is_not(None), umo != "")
    if search:
        alias = alias_table.c
        matches_alias = select(1).where(
            alias.umo == umo,
            or_(
                alias.user_alias.contains(search, autoescape=True),
                alias.auto_name.contains(search, autoescape=True),
            ),
        )
        query = query.where(
            or_(umo.contains(search, autoescape=True), matches_alias.exists())
        )
    query = query.group_by(umo).order_by(last_seen.desc()).limit(limit)
    async with db.get_db() as session:
        rows = (await session.execute(query)).all()
    aliases = await db.get_umo_aliases([row.umo for row in rows]) if rows else []
    by_umo = {alias.umo: alias for alias in aliases}
    results = []
    for value, modified in rows:
        parsed = parse_umo(value)
        name = ""
        if alias := by_umo.get(value):
            name = alias.user_alias or alias.auto_name or ""
        platform = parsed["platform"]
        group = ""
        if parsed["message_type"].lower() in {"group", "groupmessage"}:
            session_id = parsed["session_id"]
            # 从宿主补已知的共享群会话。隔离会话的真实群 ID 以心象观测为准。
            cfg = context.get_config(umo=value)
            isolated = cfg.get("platform_settings", {}).get("unique_session")
            if isolated is False and session_id.isdecimal():
                group = "group:" + session_id
            elif (
                isolated is False
                and ":" not in session_id
                and "_" not in session_id
                and "%" not in session_id
            ):
                group = "group:" + session_id
        results.append(
            {
                "platform": platform,
                "umo": value,
                "session": group,
                "name": name,
                "last_seen": modified.timestamp() if modified else None,
            }
        )
    return results
