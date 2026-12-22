import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from fcntl import fcntl

from sqlalchemy.exc import SQLAlchemyError

from app.agents.devops.v2.store import QueuedTurn, SessionEvent, SessionStore

logger = logging.getLogger(__name__)


class SessionQueue:
    """One executor thread for both entry points in a bot deployment."""

    def __init__(self, store: SessionStore, process: Callable[[QueuedTurn], Awaitable[None]]) -> None:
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
                    turn = self.store.claim()
                    if turn is None:
                        break
                    active.add(asyncio.create_task(self._run(turn)))
                if active:
                    _, active = await asyncio.wait(active, timeout=0.25, return_when=asyncio.FIRST_COMPLETED)
                else:
                    await asyncio.sleep(0.25)
            except SQLAlchemyError:
                logger.exception("读取 V2 Claude 会话队列失败")
                await asyncio.sleep(1)

    async def _run(self, turn: QueuedTurn) -> None:
        try:
            await self.process(turn)
        except Exception:
            logger.exception("处理 V2 Claude 会话消息失败: turn=%s", turn.id)
        finally:
            self.store.mark_done(turn.id)
