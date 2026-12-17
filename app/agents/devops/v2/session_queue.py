"""Persistent inbox shared by the Feishu and Jenkins entry points."""

import asyncio
import fcntl
import json
import logging
import sqlite3
import threading
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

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


class SessionStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS sessions (
                    conversation TEXT PRIMARY KEY,
                    claude_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY,
                    conversation TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    event TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued',
                    card TEXT,
                    build TEXT,
                    result TEXT,
                    action TEXT,
                    UNIQUE (conversation, event_id)
                );
                CREATE INDEX IF NOT EXISTS turns_state ON turns(state, id);
                CREATE INDEX IF NOT EXISTS turns_conversation ON turns(conversation, id);
                CREATE INDEX IF NOT EXISTS turns_card ON turns(conversation, card);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, event: SessionEvent) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO turns (conversation, event_id, event) VALUES (?, ?, ?)",
                (event.conversation, event.event_id, json.dumps(asdict(event), ensure_ascii=False)),
            )

    def recover(self) -> None:
        with self.connect() as db:
            db.execute("UPDATE turns SET state = 'queued' WHERE state = 'running'")

    def claim(self):
        with self.connect() as db:
            return db.execute("""
                UPDATE turns SET state = 'running'
                WHERE id = (
                    SELECT t.id FROM turns AS t WHERE t.state = 'queued'
                    AND NOT EXISTS (
                        SELECT 1 FROM turns AS r
                        WHERE r.conversation = t.conversation AND r.state = 'running'
                    )
                    ORDER BY t.id LIMIT 1
                )
                RETURNING *
            """).fetchone()

    def mark_done(self, turn: int) -> None:
        with self.connect() as db:
            db.execute("UPDATE turns SET state = 'done' WHERE id = ?", (turn,))

    def card(self, turn: int, card: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE turns SET card = ? WHERE id = ?", (card, turn))

    def build(self, turn: int, build: dict) -> None:
        with self.connect() as db:
            db.execute("UPDATE turns SET build = ? WHERE id = ?", (json.dumps(build), turn))

    def reply_build(self, event: SessionEvent) -> dict | None:
        with self.connect() as db:
            for reply_id in event.reply_ids:
                result = db.execute(
                    """SELECT build FROM turns WHERE conversation = ?
                       AND (event_id = ? OR card = ?) AND build IS NOT NULL""",
                    (event.conversation, reply_id, reply_id),
                ).fetchone()
                if result:
                    return json.loads(result["build"])
        return None

    def session(self, conversation: str) -> str | None:
        with self.connect() as db:
            result = db.execute(
                "SELECT claude_id FROM sessions WHERE conversation = ?",
                (conversation,),
            ).fetchone()
            return result["claude_id"] if result else None

    def save_result(self, turn: int, conversation: str, session: str | None, result: dict) -> None:
        with self.connect() as db:
            if session:
                db.execute("INSERT OR IGNORE INTO sessions VALUES (?, ?)", (conversation, session))
            db.execute("UPDATE turns SET result = ? WHERE id = ?", (json.dumps(result, ensure_ascii=False), turn))

    def reserve_action(self, turn: int) -> bool:
        with self.connect() as db:
            return db.execute(
                "UPDATE turns SET action = 'submitting' WHERE id = ? AND action IS NULL",
                (turn,),
            ).rowcount == 1

    def action_result(self, turn: int) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT action FROM turns WHERE id = ?", (turn,)).fetchone()
            return row["action"] if row else None

    def action(self, turn: int, value: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE turns SET action = ? WHERE id = ?", (value, turn))


class SessionQueue:
    """One executor thread for both entry points in a bot deployment."""

    def __init__(self, store: SessionStore, process: Callable[[sqlite3.Row], Awaitable[None]]) -> None:
        self.store = store
        self.process = process
        self._start_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._worker_lock = None

    def start(self) -> None:
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._worker_lock is None:
                lock = self.store.path.with_suffix(".worker.lock").open("a")
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    lock.close()
                    raise RuntimeError("session directory already has a worker") from exc
                self._worker_lock = lock
            self.store.recover()
            self._thread = threading.Thread(
                target=lambda: asyncio.run(self._work()),
                name="claude-sessions",
                daemon=True,
            )
            self._thread.start()

    def enqueue(self, event: SessionEvent) -> None:
        self.store.enqueue(event)
        self.start()

    async def _work(self) -> None:
        active: set[asyncio.Task] = set()
        while True:
            try:
                while len(active) < 4:
                    row = self.store.claim()
                    if row is None:
                        break
                    active.add(asyncio.create_task(self._run(row)))
                if active:
                    _, active = await asyncio.wait(active, timeout=0.25, return_when=asyncio.FIRST_COMPLETED)
                else:
                    await asyncio.sleep(0.25)
            except sqlite3.Error:
                logger.exception("读取 V2 Claude 会话队列失败")
                await asyncio.sleep(1)

    async def _run(self, row: sqlite3.Row) -> None:
        try:
            await self.process(row)
        except Exception:
            logger.exception("处理 V2 Claude 会话消息失败: turn=%s", row["id"])
        finally:
            self.store.mark_done(row["id"])
