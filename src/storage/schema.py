"""SQLAlchemy 表及索引定义，与首版 SQLite 文件的结构兼容。"""

import json

from sqlalchemy import (
    CheckConstraint,
    Column,
    Float,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    text,
)

SCHEMA_VERSION = 1
state_schema = MetaData()
ledger_schema = MetaData()

subjects = Table(
    "subject",
    state_schema,
    Column("platform", Text, primary_key=True),
    Column("subject", Text, primary_key=True),
    Column("marker", Text, unique=True, nullable=False),
    Column("epoch", Integer, nullable=False, server_default="0"),
    Column("cutoff", Float, nullable=False, server_default="0"),
)

records = Table(
    "record",
    state_schema,
    Column("id", Integer, primary_key=True),
    Column("kind", Text, nullable=False),
    Column("platform", Text, nullable=False),
    Column("session", Text, nullable=False),
    Column("subject", Text, nullable=False),
    Column("epoch", Integer, nullable=False),
    Column("msg", Text, nullable=False),
    Column("at", Float, nullable=False),
    Column("data", Text, nullable=False),
    Column("deleted_at", Float),
    Column("archived_at", Float),
    UniqueConstraint("kind", "platform", "session", "msg"),
)
Index(
    "record_subject_time",
    records.c.platform,
    records.c.subject,
    records.c.at,
    records.c.id,
)
Index("record_kind_time", records.c.kind, records.c.archived_at, records.c.at)
Index(
    "record_session",
    records.c.kind,
    records.c.platform,
    records.c.session,
    records.c.archived_at,
    records.c.at,
)

affects = Table(
    "affect",
    state_schema,
    Column("platform", Text, primary_key=True),
    Column("persona", Text, primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("v", Float),
    Column("a", Float),
    Column("p", Float),
    Column("updated", Float),
    Column("residual", Text),
    Column("remaining", Integer),
    Column("deleted_at", Float),
)
# 同一人格只有一条在线投影，软删除保留的旧版本不参与唯一性检查。
Index(
    "affect_live",
    affects.c.platform,
    affects.c.persona,
    unique=True,
    sqlite_where=affects.c.deleted_at.is_(None),
)

relations = Table(
    "relation",
    state_schema,
    Column("platform", Text, primary_key=True),
    Column("subject", Text, primary_key=True),
    Column("epoch", Integer, primary_key=True),
    Column("data", Text),
    Column("deleted_at", Float),
)

attempts = Table(
    "attempt",
    state_schema,
    Column("id", Text, primary_key=True),
    Column("platform", Text),
    Column("session", Text),
    Column("subject", Text),
    Column("epoch", Integer),
    Column("msg", Text),
    Column("reserved", Float),
    Column("state", Text),
    Column("delivery", Text, server_default=text("'not_observed'")),
    Column("started", Float),
    Column("generated", Float),
    Column("finished", Float),
    Column("observed", Float),
    Column("stalled", Float),
    Column("released", Float),
    Column("reason", Text),
    Column("deleted_at", Float),
    Column("archived_at", Float),
    UniqueConstraint("platform", "session", "msg"),
)
# 占位由数据库兜底，已软删除但仍在运行的尝试也占用本群席位。
Index(
    "pending_group",
    attempts.c.platform,
    attempts.c.session,
    unique=True,
    sqlite_where=attempts.c.released.is_(None),
)
Index(
    "attempt_group_time", attempts.c.platform, attempts.c.session, attempts.c.reserved
)
Index("attempt_user_time", attempts.c.platform, attempts.c.subject, attempts.c.reserved)
Index("attempt_global_time", attempts.c.reserved)

maintenance = Table(
    "maintenance",
    state_schema,
    Column("name", Text, primary_key=True),
    Column("value", Float),
)

key_material = Table(
    "key_material",
    ledger_schema,
    Column("id", Integer, CheckConstraint("id=1"), primary_key=True),
    Column("secret", LargeBinary, nullable=False),
)

tombstones = Table(
    "tombstone",
    ledger_schema,
    Column("marker", Text, primary_key=True),
    Column("epoch", Integer, primary_key=True),
    Column("cutoff", Float),
    Column("actor", Text),
)


def encode(value):
    """保持历史 JSON 文本及主体签名所用字节的序列化格式。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
