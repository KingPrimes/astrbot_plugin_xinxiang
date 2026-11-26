"""软删除、独立删除台账与启动时的幂等重放。"""

from time import time

from sqlalchemy import func, select, update

from ..rules import EVENT_SENDER
from .schema import affects, attempts, records, relations, subjects, tombstones


class PrivacyRepository:
    def __init__(self, store):
        self.store = store

    def platform_cutoff(self, platform):
        """为缺少稳定主体映射的宿主历史提供平台级保守边界。"""
        with self.store.connection(writing=False) as db:
            return db.scalar(
                select(func.coalesce(func.max(subjects.c.cutoff), 0)).where(
                    subjects.c.platform == platform
                )
            )

    def event_subjects(self, platform):
        """列出仍带有效记录的伪主体，供一次性清理使用。"""
        c = subjects.c
        live = (
            select(records.c.id)
            .where(
                records.c.platform == c.platform,
                records.c.subject == c.subject,
                records.c.deleted_at.is_(None),
            )
            .exists()
        )
        with self.store.connection(writing=False) as db:
            return list(
                db.scalars(
                    select(c.subject).where(
                        c.platform == platform,
                        c.subject.contains(EVENT_SENDER),
                        live,
                    )
                )
            )

    def apply_delete(self, db, marker, epoch, cutoff):
        """只标记旧代际。记录内容和主键继续供历史查询使用。"""
        row = db.execute(
            select(subjects.c.platform, subjects.c.subject, subjects.c.epoch).where(
                subjects.c.marker == marker
            )
        ).first()
        if row is None or row.epoch >= epoch:
            return
        platform, subject = row.platform, row.subject
        c = records.c
        personas = (
            select(func.json_extract(c.data, "$.persona"))
            .where(
                c.kind == "affect",
                c.platform == platform,
                c.subject == subject,
                c.epoch < epoch,
                c.deleted_at.is_(None),
            )
            .distinct()
        )
        # 人格投影汇总了多位用户的影响。失效后让下次读取从情绪基线开始。
        db.execute(
            update(affects)
            .where(
                affects.c.platform == platform,
                affects.c.persona.in_(personas),
                affects.c.deleted_at.is_(None),
            )
            .values(deleted_at=cutoff)
        )
        for table in (records, attempts, relations):
            columns = table.c
            db.execute(
                update(table)
                .where(
                    columns.platform == platform,
                    columns.subject == subject,
                    columns.epoch < epoch,
                    columns.deleted_at.is_(None),
                )
                .values(deleted_at=cutoff)
            )
        db.execute(
            update(subjects)
            .where(subjects.c.marker == marker)
            .values(epoch=epoch, cutoff=cutoff)
        )

    def delete_subject(self, platform, subject, actor):
        """先提交独立台账。即使状态事务中断，启动时也能补做软删除。"""
        with self.store.connection() as db:
            epoch, _ = self.store.subject(db, platform, subject)
            marker = self.store.marker(platform, subject)
            cutoff = time()
            with self.store.connection(ledger=True) as ledger:
                highest = ledger.scalar(
                    select(func.coalesce(func.max(tombstones.c.epoch), 0)).where(
                        tombstones.c.marker == marker
                    )
                )
                epoch = max(epoch, highest) + 1
                ledger.execute(
                    tombstones.insert().values(
                        marker=marker,
                        epoch=epoch,
                        cutoff=cutoff,
                        actor=actor,
                    )
                )
            self.apply_delete(db, marker, epoch, cutoff)
            return epoch
