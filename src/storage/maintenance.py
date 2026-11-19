"""按在线保留期标记归档，定期保存一致的 SQLite 快照。"""

import sqlite3
from contextlib import closing
from datetime import date, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import LargeBinary, cast, func, select, update
from sqlalchemy.dialects.sqlite import insert

from .schema import attempts, maintenance, records


class MaintenanceRepository:
    def __init__(self, store):
        self.store = store

    def archive(self, now):
        """按年龄、条数和在线记忆容量归档。旧记录仍参与历史查询。"""
        record = records.c
        attempt = attempts.c
        with self.store.connection() as db:
            for kind, days in (
                ("decision", 7),
                ("input", 7),
                ("turn", 7),
                ("relation", 90),
                ("mini", self.store.conf.get("memory_fact_ttl_days", 30)),
                ("fact", self.store.conf.get("memory_fact_ttl_days", 30)),
            ):
                db.execute(
                    update(records)
                    .where(
                        record.kind == kind,
                        record.archived_at.is_(None),
                        record.at < now - days * 86400,
                    )
                    .values(archived_at=now)
                )
            for kind, partition, maximum in (
                ("decision", (), 100000),
                (
                    "affect",
                    (record.platform, func.json_extract(record.data, "$.persona")),
                    200,
                ),
                ("mini", (record.platform, record.session), 200),
            ):
                rank = (
                    func.row_number()
                    .over(
                        partition_by=partition,
                        order_by=(
                            record.at.desc(),
                            record.id.desc(),
                        ),
                    )
                    .label("rank")
                )
                ranked = (
                    select(record.id, rank)
                    .where(record.kind == kind, record.archived_at.is_(None))
                    .subquery()
                )
                db.execute(
                    update(records)
                    .where(
                        record.id.in_(
                            select(ranked.c.id).where(ranked.c.rank > maximum)
                        )
                    )
                    .values(archived_at=now)
                )
            db.execute(
                update(attempts)
                .where(
                    attempt.released.is_not(None),
                    attempt.archived_at.is_(None),
                    attempt.reserved < now - 7 * 86400,
                )
                .values(archived_at=now)
            )
            cap = self.store.conf.get("memory_max_db_mb", 50) * 1024 * 1024
            # 按字节计算文本容量。按时间倒序累计，优先保留最新记录。
            used = (
                func.sum(func.length(cast(record.data, LargeBinary)))
                .over(
                    order_by=(record.at.desc(), record.id.desc()),
                    rows=(None, 0),
                )
                .label("bytes")
            )
            sizes = (
                select(record.id, used)
                .where(
                    record.kind.in_(("mini", "fact")),
                    record.archived_at.is_(None),
                )
                .subquery()
            )
            db.execute(
                update(records)
                .where(record.id.in_(select(sizes.c.id).where(sizes.c.bytes > cap)))
                .values(archived_at=now)
            )

    def checkpoint(self, now):
        """使用 SQLite 在线备份接口复制主库。删除台账始终单独保存。"""
        local = datetime.fromtimestamp(now, ZoneInfo(self.store.conf["chime_timezone"]))
        if local.hour < 3:
            return
        day = date.toordinal(local.date())
        c = maintenance.c
        with self.store.connection(writing=False) as db:
            previous = db.scalar(select(c.value).where(c.name == "backup_day"))
        if previous is not None and previous >= day:
            return
        backups = self.store.directory / "backups"
        backups.mkdir(exist_ok=True)
        destination = backups / f"{local:%Y-%m-%d}.sqlite3"
        if not destination.exists():
            temporary = backups / f".{uuid4().hex}.sqlite3"
            # 备份是 SQLite 驱动操作，目标文件校验成功后再发布。
            with (
                closing(self.store.state_engine.raw_connection()) as source,
                closing(sqlite3.connect(temporary)) as target,
            ):
                source.driver_connection.backup(target)
                if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("Xinxiang snapshot verification failed")
            temporary.replace(destination)
        total = 0
        dated = sorted(backups.glob("????-??-??.sqlite3"), reverse=True)
        for index, path in enumerate(dated):
            total += path.stat().st_size
            if index >= 7 or total > 350 * 1024 * 1024:
                archive = backups / "archive"
                archive.mkdir(exist_ok=True)
                if not (archive / path.name).exists():
                    path.replace(archive / path.name)
        with self.store.connection() as db:
            statement = insert(maintenance).values(name="backup_day", value=day)
            db.execute(
                statement.on_conflict_do_update(
                    index_elements=[c.name], set_={"value": statement.excluded.value}
                )
            )
