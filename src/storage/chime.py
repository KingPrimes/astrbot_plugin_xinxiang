"""接话试算记录、配额检查与占位生命周期。"""

from time import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select, true, update

from ..rules import time_window
from .schema import attempts, encode, records


class ChimeRepository:
    def __init__(self, store):
        self.store = store

    def decision(self, message, details):
        """试算只写观察记录，不分配占位或消耗额度。"""
        with self.store.connection() as db:
            epoch, cutoff = self.store.subject(db, message.platform, message.subject)
            if message.at > cutoff:
                self.store.append(
                    db,
                    "decision",
                    message,
                    epoch,
                    {**details, "umo": message.umo},
                    logical=message.message_id or uuid4().hex,
                )

    def decision_outcome(self, message, updates):
        with self.store.connection() as db:
            db.execute(
                update(records)
                .where(
                    records.c.kind == "decision",
                    records.c.platform == message.platform,
                    records.c.session == message.session,
                    records.c.msg == message.message_id,
                    records.c.deleted_at.is_(None),
                    records.c.archived_at.is_(None),
                )
                .values(data=func.json_patch(records.c.data, encode(updates)))
            )

    def reserve(self, message, epoch):
        """在同一写事务内检查身份、占位、冷却和额度，并写入账本。"""
        now = time()
        if not message.message_id or not message.subject:
            return None, "missing_identity"
        if now - message.at > 300:
            return None, "stale_message"
        c = attempts.c
        group_scope = (c.platform == message.platform) & (c.session == message.session)
        user_scope = (c.platform == message.platform) & (c.subject == message.subject)
        with self.store.connection() as db:
            current, cutoff = self.store.subject(db, message.platform, message.subject)
            if current != epoch or message.at <= cutoff:
                return None, "deleted_generation"
            lookup = select(c.id).where(group_scope).limit(1)
            if db.scalar(lookup.where(c.msg == message.message_id)):
                return None, "duplicate"
            if db.scalar(lookup.where(c.released.is_(None))):
                return None, "occupied"
            allowed, hour, day = time_window(
                now,
                ZoneInfo(self.store.conf["chime_timezone"]),
                self.store.conf["chime_active_hours"],
            )
            if not allowed:
                return None, "off_hours"
            # 已软删除的尝试在原时间窗内照常占用额度和冷却。
            for name, scope, default in (
                ("global", true(), 60),
                ("session", group_scope, 20),
                ("user", user_scope, 120),
            ):
                # 与额度一致：-1 表示不限，0 表示不设间隔，两者都不拦截。
                cool = self.store.conf.get(f"chime_cooldown_{name}", default)
                if cool > 0 and db.scalar(
                    select(c.id).where(scope, c.reserved > now - cool).limit(1)
                ):
                    return None, f"cooldown_{name}"
            for label, boundary, default in (("hour", hour, 6), ("day", day, 30)):
                used = db.scalar(
                    select(func.count())
                    .select_from(attempts)
                    .where(
                        group_scope,
                        c.reserved.between(boundary, now),
                    )
                )
                # -1 表示不限；0 表示禁止该时段接话，其余为次数上限。
                budget = self.store.conf.get(f"chime_budget_{label}", default)
                if budget >= 0 and used >= budget:
                    return None, f"budget_{label}"
            attempt = uuid4().hex
            db.execute(
                attempts.insert().values(
                    id=attempt,
                    platform=message.platform,
                    session=message.session,
                    subject=message.subject,
                    epoch=epoch,
                    msg=message.message_id,
                    reserved=now,
                    state="reserved",
                )
            )
            return attempt, "reserved"

    def attempt_event(self, attempt, action, reason=None):
        """只更新匹配占位的尝试，收尾时保留已确定的终态。"""
        now = time()
        c = attempts.c
        pending = c.state.in_(("reserved", "started"))
        statement = update(attempts).where(c.id == attempt, c.released.is_(None))
        with self.store.connection() as db:
            if action == "release":
                # 软删除后仍可释放占位，避免该群永久被旧任务阻塞。
                final_state = (
                    "failed"
                    if reason in ("cancelled", "route_changed", "follow_up")
                    else "unknown"
                )
                db.execute(
                    statement.values(
                        released=now,
                        finished=func.coalesce(c.finished, now),
                        reason=func.coalesce(c.reason, reason),
                        state=case((pending, final_state), else_=c.state),
                    )
                )
                return
            actions = {
                "started": (
                    c.state == "reserved",
                    {"state": "started", "started": now},
                ),
                "completed": (
                    pending,
                    {"state": "completed", "generated": now, "reason": reason},
                ),
                "failed": (
                    pending,
                    {"state": "failed", "generated": now, "reason": reason},
                ),
                "observed": (
                    c.delivery == "not_observed",
                    {"delivery": "unknown", "observed": now},
                ),
                "stalled": (c.stalled.is_(None), {"stalled": now}),
            }
            condition, values = actions[action]
            db.execute(
                statement.where(c.deleted_at.is_(None), condition).values(**values)
            )

    def status(self):
        c = attempts.c
        statement = select(
            c.id, c.platform, c.session, c.reserved, c.state, c.stalled
        ).where(c.released.is_(None))
        with self.store.connection(writing=False) as db:
            return [dict(row) for row in db.execute(statement).mappings()]

    def shadow_report(self, platform, session):
        c = records.c
        reason = func.json_extract(c.data, "$.reason").label("reason")
        count = func.count().label("count")
        native = func.sum(
            func.coalesce(func.json_extract(c.data, "$.host_processed"), 0)
        ).label("native")
        statement = (
            select(reason, count, native)
            .where(
                c.kind == "decision",
                c.platform == platform,
                c.session == session,
                c.deleted_at.is_(None),
                c.archived_at.is_(None),
                func.json_extract(c.data, "$.source") == "shadow",
            )
            .group_by(reason)
            .order_by(count.desc())
        )
        with self.store.connection(writing=False) as db:
            return [dict(row) for row in db.execute(statement).mappings()]
