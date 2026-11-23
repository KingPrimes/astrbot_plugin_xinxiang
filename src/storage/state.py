"""在同一事务中读取状态快照，或登记新消息及其状态变更。"""

from sqlalchemy import select

from .schema import records


class StateRepository:
    def __init__(self, store):
        self.store = store

    def snapshot(self, db, message, persona, epoch):
        row = self.store.affect.affect_row(db, message.platform, persona)
        relation = self.store.relationship.read_relation(db, message, epoch)
        _, bond, _, effective, rank, _ = self.store.relationship.relationship(
            relation, message
        )
        return {
            "affect": self.store.affect.affect_values(row, message.at),
            "bond": bond,
            "effective": effective,
            "rank": rank,
            "turns": relation["turns"],
            "last_interaction": relation["at"] if relation["turns"] else 0,
            "residual": row["residual"] if row and row["remaining"] else None,
            "epoch": epoch,
        }

    def read_state(self, message, persona):
        with self.store.connection() as db:
            epoch, cutoff = self.store.subject(db, message.platform, message.subject)
            return (
                self.snapshot(db, message, persona, epoch)
                if message.at > cutoff
                else None
            )

    def has_input(self, message):
        """名称判断前排除已登记的重复投递，归档和软删除不撤销消息去重。"""
        if not message.message_id:
            return False
        c = records.c
        with self.store.connection(writing=False) as db:
            return (
                db.scalar(
                    select(c.id)
                    .where(
                        c.kind == "input",
                        c.platform == message.platform,
                        c.session == message.session,
                        c.msg == message.message_id,
                    )
                    .limit(1)
                )
                is not None
            )

    def observe(self, message, persona, delta, reasons, mini):
        """以消息键去重。先登记输入，再写入情绪和记忆。"""
        with self.store.connection() as db:
            epoch, cutoff = self.store.subject(db, message.platform, message.subject)
            if message.at <= cutoff or (cutoff and message.synthetic):
                return None, False
            if message.message_id:
                if not self.store.append(
                    db,
                    "input",
                    message,
                    epoch,
                    {
                        "umo": message.umo,
                        "name": message.display_name[:120],
                        "group_name": message.group_name,
                        "persona": persona,
                    },
                ):
                    return self.snapshot(db, message, persona, epoch), False
                self.store.affect.update_affect(
                    db, message, epoch, persona, delta, reasons
                )
                if mini and message.subject and message.text:
                    self.store.append(
                        db,
                        "mini",
                        message,
                        epoch,
                        {"text": message.text, "umo": message.umo},
                    )
                    if mini is not True:
                        self.store.append(
                            db,
                            "fact",
                            message,
                            epoch,
                            {"text": mini, "umo": message.umo},
                        )
            return self.snapshot(db, message, persona, epoch), True
