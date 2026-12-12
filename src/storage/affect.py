"""情绪衰减、当前投影和余温消费。"""

from uuid import uuid4

from sqlalchemy import func, select, update

from ..rules import BASELINE, RULE_VERSION, clamp, decay
from .schema import affects


class AffectRepository:
    def __init__(self, store):
        self.store = store

    def affect_values(self, row, now):
        """按半衰期计算当前值，单纯查询不会更新投影。"""
        baseline = self.store.conf.get(
            "affect_baseline", dict(zip(("valence", "arousal", "patience"), BASELINE))
        )
        hours = self.store.conf.get("affect_half_life", {})
        keys = ("valence", "arousal", "patience")
        base = tuple(
            float(baseline.get(key, value)) for key, value in zip(keys, BASELINE)
        )
        if row is None:
            return base
        values = []
        for index, (key, field) in enumerate(zip(keys, ("v", "a", "p"))):
            half_life = float(hours.get(key, (2, 3, 1)[index])) * 3600
            if index != 1 and row[field] < base[index]:
                half_life *= self.store.conf.get("affect_negative_decay", 1.4)
            values.append(
                decay(row[field], base[index], now - row["updated"], max(1, half_life))
            )
        return tuple(values)

    @staticmethod
    def affect_row(db, platform, persona):
        return (
            db.execute(
                select(affects).where(
                    affects.c.platform == platform,
                    affects.c.persona == persona,
                    affects.c.deleted_at.is_(None),
                )
            )
            .mappings()
            .first()
        )

    def update_affect(
        self, db, message, epoch, persona, delta, reasons, *, kind="input"
    ):
        """在调用方的事务中写事件及投影，消息重放不会重复累加。"""
        current = self.affect_row(db, message.platform, persona)
        # updated 允许为空（历史行），乱序消息也不应把投影的时间轴往回拨。
        stamped = current["updated"] or message.at if current else message.at
        effective_at = max(message.at, stamped)
        values = self.affect_values(current, effective_at)
        if (
            not persona
            or not any(delta)
            or not message.subject
            or not message.message_id
        ):
            return
        limit = self.store.conf.get("affect_max_delta_per_turn", 0.15)
        clamped_delta = tuple(clamp(change, -limit, limit) for change in delta)
        updated = tuple(
            clamp(value + change, -1 if i == 0 else 0, 1)
            for i, (value, change) in enumerate(zip(values, clamped_delta))
        )
        applied = tuple(new - old for new, old in zip(updated, values))
        if not self.store.append(
            db,
            "affect",
            message,
            epoch,
            {
                "persona": persona,
                "delta": applied,
                "reason": reasons,
                "rules": RULE_VERSION,
            },
            logical=f"{kind}:{message.message_id}",
        ):
            return
        residual, remaining = (
            (current["residual"], current["remaining"]) if current else (None, 0)
        )
        # 使用限幅后的意图增量而非贴边截断后的 applied，避免极端情绪在边界处无法触发余温。
        if max(map(abs, clamped_delta)) >= 0.12 - 1e-9:
            residual, remaining = (
                uuid4().hex,
                self.store.conf.get("affect_residual_turns", 3),
            )
        c = affects.c
        scope = (c.platform == message.platform, c.persona == persona)
        valence, arousal, patience = updated
        values = {
            "v": valence,
            "a": arousal,
            "p": patience,
            "updated": effective_at,
            "residual": residual,
            "remaining": remaining,
        }
        if current:
            db.execute(
                update(affects)
                .where(*scope, c.revision == current["revision"])
                .values(**values)
            )
        else:
            # 已软删除的旧投影占用原版本号，新投影从后续版本开始。
            revision = db.scalar(
                select(func.coalesce(func.max(c.revision), 0) + 1).where(*scope)
            )
            db.execute(
                affects.insert().values(
                    platform=message.platform,
                    persona=persona,
                    revision=revision,
                    **values,
                )
            )

    def consume(self, message, persona, epoch, residual):
        """模型开始时扣除余温。同一逻辑轮次、同一代余温至多扣一次。"""
        if not message.message_id:
            return False
        with self.store.connection() as db:
            current, _ = self.store.subject(db, message.platform, message.subject)
            if current == epoch and self.store.append(
                db, "turn", message, epoch, {"persona": persona}
            ):
                c = affects.c
                if residual is not None:
                    db.execute(
                        update(affects)
                        .where(
                            c.platform == message.platform,
                            c.persona == persona,
                            c.residual == residual,
                            c.remaining > 0,
                            c.deleted_at.is_(None),
                        )
                        .values(remaining=c.remaining - 1)
                    )
                return True
            return False
