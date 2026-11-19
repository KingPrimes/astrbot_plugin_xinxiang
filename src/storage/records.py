"""在线会话资料与历史记录的查询入口。"""

import json
from time import time
from uuid import uuid4

from sqlalchemy import Text, cast, func, literal, select, union_all

from .schema import attempts, encode, records


def _history_filters(columns, timestamp, platform, subject, start, end, mode):
    """历史文档和接话尝试共用身份、时间范围与可见性规则。"""
    scope = (
        columns.platform == platform,
        columns.subject == subject,
        timestamp >= start,
        timestamp < end,
    )
    status = {
        "active": (columns.deleted_at.is_(None), columns.archived_at.is_(None)),
        "deleted": (columns.deleted_at.is_not(None),),
        "archived": (columns.archived_at.is_not(None),),
    }
    return (*scope, *status.get(mode, ()))


class RecordRepository:
    def __init__(self, store):
        self.store = store

    def fact(self, message):
        """只从当前授权会话的在线资料读取一条事实。"""
        c = records.c
        cutoff = message.at - self.store.conf.get("memory_fact_ttl_days", 30) * 86400
        statement = (
            select(c.data)
            .where(
                c.kind == "fact",
                c.platform == message.platform,
                c.session == message.session,
                c.subject == message.subject,
                c.deleted_at.is_(None),
                c.archived_at.is_(None),
                c.at > cutoff,
                func.json_extract(c.data, "$.umo") == message.umo,
            )
            .order_by(c.at.desc())
            .limit(1)
        )
        with self.store.connection(writing=False) as db:
            data = db.scalar(statement)
        return json.loads(data)["text"] if data else ""

    def recent(self, message, limit):
        c = records.c
        statement = (
            select(
                c.msg,
                c.subject,
                c.at,
                func.json_extract(c.data, "$.text").label("text"),
            )
            .where(
                c.kind == "mini",
                c.platform == message.platform,
                c.session == message.session,
                c.at < message.at,
                c.at > message.at - 1800,
                c.deleted_at.is_(None),
                c.archived_at.is_(None),
                func.json_extract(c.data, "$.umo") == message.umo,
            )
            .order_by(c.at.desc(), c.id.desc())
            .limit(limit)
        )
        with self.store.connection(writing=False) as db:
            return [dict(row) for row in db.execute(statement).mappings()]

    def history(self, platform, subject, start, end, mode, page=0, actor=None):
        """在数据库内合并记录和接话账本，按同一顺序分页。"""
        record = records.c
        attempt = attempts.c
        scope = (platform, subject, start, end, mode)
        combined = union_all(
            select(
                cast(record.id, Text).label("id"),
                record.kind,
                record.at,
                record.data,
                record.deleted_at,
                record.archived_at,
            ).where(
                *_history_filters(record, record.at, *scope),
                record.kind.in_(("mini", "fact", "affect", "relation", "decision")),
            ),
            select(
                attempt.id,
                literal("attempt").label("kind"),
                attempt.reserved.label("at"),
                func.json_object(
                    "state", attempt.state, "delivery", attempt.delivery
                ).label("data"),
                attempt.deleted_at,
                attempt.archived_at,
            ).where(*_history_filters(attempt, attempt.reserved, *scope)),
        ).subquery()
        statement = (
            select(combined)
            .order_by(combined.c.at.desc(), combined.c.id.desc())
            .limit(11)
            .offset(10 * page)
        )
        with self.store.connection(writing=bool(actor)) as db:
            if actor:
                # 管理员查他人记录时，将审计项与历史查询纳入同一事务。
                epoch, _ = self.store.subject(db, platform, subject)
                db.execute(
                    records.insert().values(
                        kind="audit",
                        platform=platform,
                        session="",
                        subject=subject,
                        epoch=epoch,
                        msg=uuid4().hex,
                        at=time(),
                        data=encode({"actor": actor, "operation": "history"}),
                    )
                )
            rows = db.execute(statement).mappings().all()
        return [dict(row) for row in rows[:10]], len(rows) > 10
