"""面向管理视图的状态汇总。查询不返回消息正文或已删除主体的资料。"""

import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select

from ..rules import TIERS, time_window
from .schema import attempts, records, relations


class OverviewRepository:
    def __init__(self, store):
        self.store = store

    def catalog(self, kind, search="", limit=100):
        """按最近活动列出群、用户或 UMO。旧记录从 MiniMemory 尽量补齐 UMO。"""
        c = records.c
        umo = func.json_extract(c.data, "$.umo")
        name_key = "$.group_name" if kind == "groups" else "$.name"
        name = func.json_extract(c.data, name_key)
        base = select(
            c.platform,
            c.session,
            c.subject,
            umo.label("umo"),
            name.label("name"),
            c.at,
            c.id,
        ).where(
            c.kind.in_(("input", "mini", "relation", "decision")),
            c.deleted_at.is_(None),
        )
        if kind == "groups":
            base = base.where(c.session.startswith("group:"))
            keys = (c.platform, c.session)
        elif kind == "users":
            base = base.where(c.subject != "")
            keys = (c.platform, c.subject)
        else:
            base = base.where(umo.is_not(None), umo != "")
            keys = (c.platform, umo)
        # 先按标识或曾记录的名称匹配，再从相同范围取最近一行。
        if search:
            base = base.where(
                or_(
                    *(
                        field.contains(search, autoescape=True)
                        for field in (*keys, name)
                    )
                )
            )
        # 使用时间和记录号作为稳定的排序键，并独立计算最近活动。
        rank = func.row_number().over(
            partition_by=keys,
            order_by=(
                (name.is_not(None) & (name != "")).desc(),
                c.at.desc(),
                c.id.desc(),
            ),
        )
        ranked = base.add_columns(
            rank.label("rank"),
            func.max(c.at)
            .over(
                partition_by=keys,
            )
            .label("last_seen"),
        ).subquery()
        statement = (
            select(ranked)
            .where(ranked.c.rank == 1)
            .order_by(
                ranked.c.last_seen.desc(),
                ranked.c.id.desc(),
            )
            .limit(limit)
        )
        with self.store.connection(writing=False) as db:
            return [dict(row) for row in db.execute(statement).mappings()]

    def details(self, kind, platform, key, now, session=""):
        c = records.c
        a = attempts.c
        common = (c.platform == platform, c.deleted_at.is_(None))
        if kind == "groups":
            scope = c.session == key
        elif kind == "users":
            scope = c.subject == key
        else:
            scope = func.json_extract(c.data, "$.umo") == key
        active = (*common, scope)
        with self.store.connection(writing=False) as db:
            stats = (
                db.execute(
                    select(
                        c.kind,
                        func.count().label("count"),
                        func.max(c.at).label("latest"),
                    )
                    .where(*active)
                    .group_by(c.kind)
                )
                .mappings()
                .all()
            )
            result = {
                "counts": {row.kind: row.count for row in stats},
                "latest": max((row.latest for row in stats), default=None),
            }
            if kind == "users":
                result.update(self._relationship(db, platform, key, now, session))
            if kind == "sessions":
                result.update(self._session(db, active, platform, now))
            # 冷却和预算仍会计入已软删除的尝试。列表仅展示有效尝试。
            if kind == "sessions":
                matching_input = select(1).where(
                    *active,
                    c.kind.in_(("input", "mini")),
                    c.session == a.session,
                    c.msg == a.msg,
                )
                attempt_scope = (a.platform == platform, matching_input.exists())
            else:
                attempt_scope = (
                    a.platform == platform,
                    a.session == key if kind == "groups" else a.subject == key,
                )
            if kind == "groups":
                _, hour, day = time_window(
                    now,
                    ZoneInfo(self.store.conf["chime_timezone"]),
                    self.store.conf["chime_active_hours"],
                )
                result["hourUsed"] = db.scalar(
                    select(func.count()).where(*attempt_scope, a.reserved >= hour)
                )
                result["dayUsed"] = db.scalar(
                    select(func.count()).where(*attempt_scope, a.reserved >= day)
                )
                result["participants"] = db.scalar(
                    select(func.count(func.distinct(c.subject))).where(
                        *active,
                        c.kind == "input",
                        c.subject != "",
                        c.at >= day,
                    )
                )
            result["attempts"] = [
                dict(row)
                for row in db.execute(
                    select(
                        a.reserved,
                        a.state,
                        a.delivery,
                        a.reason,
                        a.stalled,
                    )
                    .where(*attempt_scope, a.deleted_at.is_(None))
                    .order_by(a.reserved.desc())
                    .limit(8)
                ).mappings()
            ]
            decision = (
                select(c.at, c.data)
                .where(*active, c.kind == "decision")
                .order_by(
                    c.at.desc(),
                    c.id.desc(),
                )
                .limit(10)
            )
            result["decisions"] = []
            for row in db.execute(decision).mappings():
                value = json.loads(row.data)
                result["decisions"].append(
                    {
                        "at": row.at,
                        **{
                            field: value.get(field)
                            for field in (
                                "score",
                                "reason",
                                "execution",
                                "source",
                                "judge_provider",
                                "host_processed",
                            )
                        },
                    }
                )
            return result

    def _relationship(self, db, platform, subject, now, session):
        c = relations.c
        raw = db.scalar(
            select(c.data)
            .where(
                c.platform == platform,
                c.subject == subject,
                c.deleted_at.is_(None),
            )
            .order_by(c.epoch.desc())
            .limit(1)
        )
        if not raw:
            return {}
        value = json.loads(raw)
        sessions = [session] if session else [""]
        if not session:
            sessions.extend(sorted(value["offsets"])[:20])
        rows = []
        for key in sessions:
            base, bond, offset, effective, rank, _ = (
                self.store.relationship.relationship(
                    value,
                    SimpleNamespace(session=key, at=now),
                )
            )
            rows.append(
                {
                    "session": key,
                    "affinity": round(base, 2),
                    "bond": round(bond, 2),
                    "offset": round(offset, 2),
                    "effective": round(effective, 2),
                    "tier": TIERS[rank],
                }
            )
        return {"relationships": rows, "completedTurns": value["turns"]}

    def _session(self, db, scope, platform, now):
        c = records.c
        persona = func.json_extract(c.data, "$.persona")
        row = db.execute(
            select(c.session, persona.label("persona"))
            .where(
                *scope,
                c.kind.in_(("input", "mini")),
            )
            .order_by(persona.is_not(None).desc(), c.at.desc())
            .limit(1)
        ).first()
        if not row:
            return {}
        affect = (
            self.store.affect.affect_row(db, platform, row.persona)
            if row.persona
            else None
        )
        people = db.scalar(
            select(func.count(func.distinct(c.subject))).where(
                *scope,
                c.kind == "input",
                c.subject != "",
            )
        )
        return {
            "session": row.session,
            "persona": row.persona,
            "participants": people,
            "affect": [
                round(item, 3) for item in self.store.affect.affect_values(affect, now)
            ]
            if row.persona
            else None,
        }
