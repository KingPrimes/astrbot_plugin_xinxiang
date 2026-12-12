"""关系增长、额度约束与当前代际的投影重建。"""

import json
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert

from ..rules import RULE_VERSION, clamp, decay, tier, time_window
from .schema import encode, records, relations, subjects


class RelationshipRepository:
    def __init__(self, store):
        self.store = store

    def read_relation(self, db, message, epoch):
        c = relations.c
        data = db.scalar(
            select(c.data).where(
                c.platform == message.platform,
                c.subject == message.subject,
                c.epoch == epoch,
                c.deleted_at.is_(None),
            )
        )
        if data:
            return json.loads(data)
        default = self.store.conf.get("affinity_default", 30)
        return {
            "value": default,
            "peak": default,
            "bond": 0,
            "rank": tier(default),
            "turns": 0,
            "at": message.at,
            "frozen": 0,
            "offsets": {},
            "day": None,
            "gains": [0, 0],
        }

    def relationship(self, value, message):
        """根据当前时间计算自然衰减和会话偏移。"""
        floor = min(value["value"], value["peak"] / 2)
        base = decay(
            value["value"],
            floor,
            message.at - value["at"],
            max(1, self.store.conf.get("affinity_half_life_days", 30)) * 86400,
        )
        bond = decay(
            value["bond"],
            0,
            message.at - value["at"],
            max(1, self.store.conf.get("bond_half_life_days", 60)) * 86400,
        )
        global_rank = tier(base, value["rank"])
        previous = (
            value["offsets"].get(message.session)
            if self.store.conf.get("affinity_session_offset", True)
            else None
        )
        offset = (
            decay(previous[0], 0, message.at - previous[1], 14 * 86400)
            if previous
            else 0
        )
        effective = clamp(base + offset, 0, 100)
        # 会话首次出现按当前分值直接定位，不继承全局滞后带（可能因为另一个
        # 会话早已把档位抬高/压低）；之后同一会话才按自己的滞后带调整。
        rank = tier(effective, previous[2]) if previous else tier(effective)
        return base, bond, offset, effective, rank, global_rank

    def complete(self, message, persona, epoch, gain, trust, refusal, collaborative):
        """在一个事务内写入关系事件和投影，重复完成回调不会重复记账。"""
        if not message.subject or not message.message_id:
            return
        with self.store.connection() as db:
            current, cutoff = self.store.subject(db, message.platform, message.subject)
            if current != epoch or message.at <= cutoff:
                return
            old = self.read_relation(db, message, epoch)
            effective_at = max(message.at, old.get("at") or message.at)
            base, bond, offset, _, rank, global_rank = self.relationship(old, message)
            day = time_window(
                message.at,
                ZoneInfo(self.store.conf["chime_timezone"]),
                self.store.conf["chime_active_hours"],
            )[2]
            gains = (old.get("gains") or [0, 0]) if old.get("day") == day else [0, 0]
            if refusal:
                gain = trust = -10
            elif message.at < (old.get("frozen") or 0):
                gain = trust = 0
            else:
                gain = min(
                    gain,
                    self.store.conf.get("affinity_gain_per_turn", 1),
                    max(0, self.store.conf.get("affinity_gain_per_day", 5) - gains[0]),
                )
                trust = min(
                    trust,
                    max(0, self.store.conf.get("bond_gain_per_day", 2) - gains[1]),
                )
            offsets = dict(old.get("offsets") or {})
            cap = self.store.conf.get("affinity_session_offset_limit", 15)
            if self.store.conf.get("affinity_session_offset", True):
                # 清理已随半衰期衰减归零的旧会话条目，防止 JSON 无界膨胀；
                # 历史条目可能缺少时间戳字段，先做结构校验再计算。
                offsets = {
                    sess: entry
                    for sess, entry in offsets.items()
                    if sess == message.session
                    or (
                        isinstance(entry, (list, tuple))
                        and len(entry) >= 2
                        and abs(decay(entry[0], 0, effective_at - entry[1], 14 * 86400))
                        >= 0.05
                    )
                }
                # 偏移到上限后，多余的变动落到基础好感。
                new_offset = clamp(offset + gain * 0.3, -cap, cap)
            else:
                offsets = {}
                new_offset = 0
            change = new_offset - offset
            new_base = clamp(base + gain - change, 0, 100)
            new_bond = clamp(bond + trust, 0, 100)
            if self.store.conf.get("affinity_session_offset", True):
                offsets[message.session] = [
                    new_offset,
                    effective_at,
                    tier(clamp(new_base + new_offset, 0, 100), rank),
                ]
            state = {
                "value": new_base,
                "peak": max(old["peak"], new_base),
                "bond": new_bond,
                "rank": tier(new_base, global_rank),
                "turns": old["turns"] + 1,
                "at": effective_at,
                "frozen": effective_at + 86400 if refusal else old["frozen"],
                "offsets": offsets,
                "day": day,
                "gains": [
                    gains[0] + max(0, new_base - base) + max(0, change),
                    gains[1] + max(0, new_bond - bond),
                ],
            }
            if self.store.append(
                db,
                "relation",
                message,
                epoch,
                {
                    "projection": state,
                    "delta": [new_base - base, change, new_bond - bond],
                    "persona": persona,
                    "rules": RULE_VERSION,
                },
            ):
                self.project(db, message.platform, message.subject, epoch, state)
                if collaborative:
                    self.store.affect.update_affect(
                        db,
                        message,
                        epoch,
                        persona,
                        (0, 0, 0.05),
                        ["collaboration"],
                        kind="completion",
                    )

    @staticmethod
    def project(db, platform, subject, epoch, value):
        statement = insert(relations).values(
            platform=platform, subject=subject, epoch=epoch, data=encode(value)
        )
        db.execute(
            statement.on_conflict_do_update(
                index_elements=relations.primary_key.columns,
                set_={"data": statement.excluded.data},
                where=relations.c.deleted_at.is_(None),
            )
        )

    def rebuild(self):
        """使用最新的有效累计状态重建投影，历史档案可以参与恢复。"""
        r = records.c
        s = subjects.c
        latest = (
            select(func.max(r.id))
            .where(r.kind == "relation", r.deleted_at.is_(None))
            .group_by(
                r.platform,
                r.subject,
                r.epoch,
            )
        )
        current_generation = (
            (s.platform == r.platform) & (s.subject == r.subject) & (s.epoch == r.epoch)
        )
        statement = (
            select(r.platform, r.subject, r.epoch, r.data)
            .join(
                subjects,
                current_generation,
            )
            .where(r.id.in_(latest))
        )
        with self.store.connection() as db:
            rows = db.execute(statement).mappings().all()
            for row in rows:
                self.project(
                    db,
                    row["platform"],
                    row["subject"],
                    row["epoch"],
                    json.loads(row["data"])["projection"],
                )
            return len(rows)
