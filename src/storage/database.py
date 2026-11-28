"""管理两个 SQLite 引擎、单写工作线程与数据库初始化。"""

import asyncio
import hmac
import os
import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from time import time

from sqlalchemy import URL, case, create_engine, event, func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from .affect import AffectRepository
from .chime import ChimeRepository
from .maintenance import MaintenanceRepository
from .overview import OverviewRepository
from .privacy import PrivacyRepository
from .records import RecordRepository
from .relationship import RelationshipRepository
from .schema import (
    SCHEMA_VERSION,
    attempts,
    encode,
    key_material,
    ledger_schema,
    records,
    state_schema,
    subjects,
    tombstones,
)
from .state import StateRepository


def sqlite_engine(path: Path):
    """给每条连接应用相同的 SQLite 选项，关闭时立即释放文件句柄。"""
    engine = create_engine(
        URL.create("sqlite+pysqlite", database=str(path)),
        connect_args={"timeout": 2, "isolation_level": None},
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def configure(dbapi_connection, _connection_record):
        with closing(dbapi_connection.cursor()) as cursor:
            cursor.execute("PRAGMA busy_timeout=2000")
            cursor.execute("PRAGMA foreign_keys=ON")

    @event.listens_for(engine, "begin")
    def begin(connection):
        # SQLite 写事务先取得写入许可，让检查额度与写入账本共享一个快照。
        connection.exec_driver_sql(
            "BEGIN IMMEDIATE"
            if connection.get_execution_options().get("xinxiang_write")
            else "BEGIN"
        )

    return engine


class Store:
    """把仓储方法串行提交到工作线程，避免在 AstrBot 事件循环中执行磁盘操作。"""

    def __init__(self, directory: Path, conf: dict):
        self.directory = directory
        self.path = directory / "xinxiang.sqlite3"
        self.ledger = directory / "deletion-ledger.sqlite3"
        self.conf = conf
        self.worker = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="xinxiang-db"
        )
        # 只读查询（管理面板、历史查询）走独立线程池，依赖 WAL 的并发读快照，
        # 不必排在聊天热路径的写入后面；所有写入仍然只走上面的单线程 worker。
        self.readers = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="xinxiang-db-read"
        )
        self.pending = 0
        self.closing = False
        self.secret = b""
        self.lease = None
        self.state_engine = sqlite_engine(self.path)
        self.ledger_engine = sqlite_engine(self.ledger)
        self.state = StateRepository(self)
        self.affect = AffectRepository(self)
        self.relationship = RelationshipRepository(self)
        self.chime = ChimeRepository(self)
        self.records = RecordRepository(self)
        self.privacy = PrivacyRepository(self)
        self.maintenance = MaintenanceRepository(self)
        self.overview = OverviewRepository(self)

    async def call(self, method, *args):
        """写入与需要强一致性的查询走单线程 worker，按提交顺序串行执行。"""
        return await self._submit(self.worker, method, args)

    async def read(self, method, *args):
        """纯只读查询走独立线程池，可与写入及彼此并行，不排队等待聊天写入。"""
        return await self._submit(self.readers, method, args)

    async def _submit(self, executor, method, args):
        """限制排队长度。调用方取消等待时，已提交的事务仍由工作线程完成。"""
        if self.closing or self.pending >= 64:
            raise RuntimeError("Xinxiang storage queue unavailable")
        self.pending += 1
        future = asyncio.get_running_loop().run_in_executor(executor, method, *args)

        def finished(done):
            self.pending -= 1
            if not done.cancelled():
                done.exception()

        future.add_done_callback(finished)
        try:
            return await asyncio.shield(future)
        except SQLAlchemyError as exc:
            # 保持宿主钩子原有的存储错误处理路径，并保留底层异常链。
            raise sqlite3.DatabaseError("Xinxiang storage operation failed") from exc

    async def close(self):
        """先等待写入队列排空，再释放数据库引擎与进程锁。"""
        self.closing = True
        await asyncio.to_thread(self.worker.shutdown, wait=True)
        await asyncio.to_thread(self.readers.shutdown, wait=True)
        self.state_engine.dispose()
        self.ledger_engine.dispose()
        if self.lease is not None:
            self.lease.close()
            self.lease = None

    @contextmanager
    def connection(self, *, writing=True, ledger=False):
        """在一个事务内提供 Core 连接，异常退出时由 SQLAlchemy 回滚。"""
        engine = self.ledger_engine if ledger else self.state_engine
        with (
            engine.connect().execution_options(xinxiang_write=writing) as db,
            db.begin(),
        ):
            yield db

    def initialize(self):
        """检查文件与版本，再重放删除台账和收尾旧进程遗留的占位。"""
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and not self.ledger.is_file():
            raise sqlite3.DatabaseError("Xinxiang deletion ledger is missing")
        self._acquire_lease()
        for is_ledger, engine, schema in (
            (True, self.ledger_engine, ledger_schema),
            (False, self.state_engine, state_schema),
        ):
            # journal_mode 只能在事务之外设置。表和索引由 MetaData 在事务内创建。
            with (
                closing(engine.raw_connection()) as raw,
                closing(raw.cursor()) as cursor,
            ):
                if cursor.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("Xinxiang integrity check failed")
                cursor.execute("PRAGMA journal_mode=WAL").fetchone()
            with self.connection(ledger=is_ledger) as db:
                version = db.exec_driver_sql("PRAGMA user_version").scalar_one()
                if not is_ledger and version not in (0, SCHEMA_VERSION):
                    raise sqlite3.DatabaseError(
                        "Xinxiang schema version is unsupported"
                    )
                schema.create_all(db)
                if not is_ledger and version == 0:
                    db.exec_driver_sql("PRAGMA user_version=1")

        with self.connection(ledger=True) as db:
            db.execute(
                insert(key_material)
                .values(id=1, secret=secrets.token_bytes(32))
                .on_conflict_do_nothing()
            )
            self.secret = db.scalar(
                select(key_material.c.secret).where(key_material.c.id == 1)
            )
            deleted = db.execute(
                select(
                    tombstones.c.marker, tombstones.c.epoch, tombstones.c.cutoff
                ).order_by(tombstones.c.cutoff, tombstones.c.epoch)
            ).all()
        with self.connection() as db:
            example = (
                db.execute(
                    select(
                        subjects.c.platform, subjects.c.subject, subjects.c.marker
                    ).limit(1)
                )
                .mappings()
                .first()
            )
            if (
                example
                and self.marker(example["platform"], example["subject"])
                != example["marker"]
            ):
                raise sqlite3.DatabaseError(
                    "Xinxiang deletion ledger does not match state"
                )
            for row in deleted:
                self.privacy.apply_delete(db, *row)
            now = time()
            db.execute(
                update(attempts)
                .where(attempts.c.released.is_(None))
                .values(
                    released=now,
                    finished=func.coalesce(attempts.c.finished, now),
                    reason=func.coalesce(attempts.c.reason, "restart"),
                    state=case(
                        (attempts.c.state.in_(("reserved", "started")), "unknown"),
                        else_=attempts.c.state,
                    ),
                )
            )

    def _acquire_lease(self):
        self.lease = (self.directory / "instance.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self.lease.seek(0)
                msvcrt.locking(self.lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lease.close()
            self.lease = None
            raise

    def marker(self, platform, subject):
        """生成跨快照可重算的主体标记，删除台账仅保存该标记。"""
        return hmac.digest(
            self.secret, encode([platform, subject]).encode(), "sha256"
        ).hex()

    def subject(self, db, platform, subject):
        """读取主体代际。新建投影前先检查独立台账里的删除边界。"""
        if not subject:
            return 0, 0
        row = db.execute(
            select(subjects.c.epoch, subjects.c.cutoff).where(
                subjects.c.platform == platform,
                subjects.c.subject == subject,
            )
        ).first()
        if row is not None:
            return row.epoch, row.cutoff
        marker = self.marker(platform, subject)
        with self.connection(writing=False, ledger=True) as ledger:
            deleted = ledger.execute(
                select(tombstones.c.epoch, tombstones.c.cutoff)
                .where(tombstones.c.marker == marker)
                .order_by(tombstones.c.epoch.desc())
                .limit(1)
            ).first()
        epoch, cutoff = deleted or (0, 0)
        db.execute(
            subjects.insert().values(
                platform=platform,
                subject=subject,
                marker=marker,
                epoch=epoch,
                cutoff=cutoff,
            )
        )
        return epoch, cutoff

    @staticmethod
    def append(db, kind, message, epoch, data, *, logical=None):
        """用记录类型和消息键去重，供调用仓储在当前事务中写入。"""
        statement = (
            insert(records)
            .values(
                kind=kind,
                platform=message.platform,
                session=message.session,
                subject=message.subject,
                epoch=epoch,
                msg=logical or message.message_id,
                at=message.at,
                data=encode(data),
            )
            .on_conflict_do_nothing(
                index_elements=[
                    records.c.kind,
                    records.c.platform,
                    records.c.session,
                    records.c.msg,
                ]
            )
        )
        return db.execute(statement).rowcount == 1
