"""Persistent inbox shared by the Feishu and Jenkins entry points."""

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from sqlalchemy import URL, Index, Text, UniqueConstraint, create_engine, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import DeclarativeBase, Mapped, aliased, mapped_column, sessionmaker

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SessionEvent:
    bot: str
    receive_type: Literal["chat_id", "open_id"]
    receive_id: str
    event_id: str
    actor: str
    kind: Literal["text", "image", "jenkins"]
    content: str
    reply_ids: tuple[str, ...] = ()
    alias: str | None = None
    build_number: int | None = None

    @property
    def conversation(self) -> str:
        return json.dumps([self.bot, self.receive_type, self.receive_id], ensure_ascii=False)


@dataclass(frozen=True)
class QueuedTurn:
    id: int
    event: SessionEvent
    card_id: str | None
    build: dict | None
    result: dict | None


class _Base(DeclarativeBase):
    pass


class _SessionRecord(_Base):
    __tablename__ = "sessions"

    conversation: Mapped[str] = mapped_column(Text, primary_key=True)
    claude_id: Mapped[str] = mapped_column(Text)


class _TurnRecord(_Base):
    __tablename__ = "turns"
    __table_args__ = (
        UniqueConstraint("conversation", "event_id"),
        Index("turns_state", "state", "id"),
        Index("turns_conversation", "conversation", "id"),
        Index("turns_card", "conversation", "card"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation: Mapped[str] = mapped_column(Text)
    event_id: Mapped[str] = mapped_column(Text)
    event: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, server_default="queued")
    card: Mapped[str | None] = mapped_column(Text)
    build: Mapped[str | None] = mapped_column(Text)
    result: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str | None] = mapped_column(Text)


class SessionStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._engine = create_engine(URL.create("sqlite+pysqlite", database=str(path.resolve())))
        with self._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql("PRAGMA journal_mode = WAL")
        _Base.metadata.create_all(self._engine)
        self._sessions = sessionmaker(self._engine, expire_on_commit=False)

    def close(self) -> None:
        self._engine.dispose()

    def enqueue(self, event: SessionEvent) -> None:
        statement = (
            insert(_TurnRecord)
            .values(
                conversation=event.conversation,
                event_id=event.event_id,
                event=json.dumps(asdict(event), ensure_ascii=False),
            )
            .on_conflict_do_nothing(index_elements=[_TurnRecord.conversation, _TurnRecord.event_id])
        )
        with self._sessions.begin() as session:
            session.execute(statement)

    def recover(self) -> None:
        with self._sessions.begin() as session:
            session.execute(update(_TurnRecord).where(_TurnRecord.state == "running").values(state="queued"))

    def claim(self) -> QueuedTurn | None:
        candidate = aliased(_TurnRecord)
        running = aliased(_TurnRecord)
        conversation_is_running = (
            select(running.id)
            .where(running.conversation == candidate.conversation, running.state == "running")
            .correlate(candidate)
            .exists()
        )
        next_id = (
            select(candidate.id)
            .where(candidate.state == "queued", ~conversation_is_running)
            .order_by(candidate.id)
            .limit(1)
            .scalar_subquery()
        )
        # The first statement in this transaction is the UPDATE. SQLite makes
        # the eligibility check and claim together under the same writer lock.
        statement = (
            update(_TurnRecord)
            .where(_TurnRecord.id == next_id)
            .values(state="running")
            .returning(_TurnRecord)
            .execution_options(synchronize_session=False)
        )
        with self._sessions.begin() as session:
            record = session.scalars(statement).one_or_none()
        if record is None:
            return None

        try:
            event = json.loads(record.event)
            event["reply_ids"] = tuple(event.get("reply_ids", ()))
            return QueuedTurn(
                id=record.id,
                event=SessionEvent(**event),
                card_id=record.card,
                build=json.loads(record.build) if record.build else None,
                result=json.loads(record.result) if record.result else None,
            )
        except AttributeError, TypeError, ValueError:
            logger.error("V2 会话队列记录无法读取: turn=%s", record.id)
            self.mark_done(record.id)
            return None

    def mark_done(self, turn: int) -> None:
        with self._sessions.begin() as session:
            session.execute(update(_TurnRecord).where(_TurnRecord.id == turn).values(state="done"))

    def card(self, turn: int, card: str) -> None:
        with self._sessions.begin() as session:
            session.execute(update(_TurnRecord).where(_TurnRecord.id == turn).values(card=card))

    def build(self, turn: int, build: dict) -> None:
        with self._sessions.begin() as session:
            session.execute(update(_TurnRecord).where(_TurnRecord.id == turn).values(build=json.dumps(build)))

    def reply_build(self, event: SessionEvent) -> dict | None:
        if not event.reply_ids:
            return None
        with self._sessions() as session:
            for reply_id in event.reply_ids:
                build = session.scalar(
                    select(_TurnRecord.build).where(
                        _TurnRecord.conversation == event.conversation,
                        or_(_TurnRecord.event_id == reply_id, _TurnRecord.card == reply_id),
                        _TurnRecord.build.is_not(None),
                    )
                )
                if build is not None:
                    return json.loads(build)
        return None

    def session(self, conversation: str) -> str | None:
        with self._sessions() as session:
            return session.scalar(select(_SessionRecord.claude_id).where(_SessionRecord.conversation == conversation))

    def save_result(self, turn: int, conversation: str, session: str | None, result: dict) -> None:
        with self._sessions.begin() as db:
            if session:
                db.execute(
                    insert(_SessionRecord)
                    .values(
                        conversation=conversation,
                        claude_id=session,
                    )
                    .on_conflict_do_nothing(index_elements=[_SessionRecord.conversation])
                )
            db.execute(
                update(_TurnRecord)
                .where(_TurnRecord.id == turn)
                .values(
                    result=json.dumps(result, ensure_ascii=False),
                )
            )

    def reserve_action(self, turn: int) -> bool:
        statement = (
            update(_TurnRecord)
            .where(_TurnRecord.id == turn, _TurnRecord.action.is_(None))
            .values(action="submitting")
            .returning(_TurnRecord.id)
            .execution_options(synchronize_session=False)
        )
        with self._sessions.begin() as session:
            return session.scalars(statement).one_or_none() is not None

    def action_result(self, turn: int) -> str | None:
        with self._sessions() as session:
            return session.scalar(select(_TurnRecord.action).where(_TurnRecord.id == turn))

    def action(self, turn: int, value: str) -> None:
        with self._sessions.begin() as session:
            session.execute(update(_TurnRecord).where(_TurnRecord.id == turn).values(action=value))
