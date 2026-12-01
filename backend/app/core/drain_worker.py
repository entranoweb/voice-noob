"""A gunicorn worker that drains live calls on SIGTERM before it shuts down.

``uvicorn_worker.UvicornWorker`` hands SIGTERM to uvicorn, whose shutdown closes
every websocket straight away: a deploy cut every call in progress. This subclass
intercepts SIGTERM in the uvicorn server, runs ``app.services.drain.run_drain``
(new calls refused, live calls left to finish, up to ``CALL_DRAIN_TIMEOUT_S``)
and only then passes the signal on. The listening socket stays open meanwhile,
so the carrier's webhook gets a spoken refusal instead of a refused connection.

SIGINT and SIGQUIT are not drained (an operator at a terminal wants out). A
second SIGTERM while draining ends the wait.
"""

from __future__ import annotations

import asyncio
import signal
import sys
from typing import TYPE_CHECKING

import structlog
from gunicorn.arbiter import Arbiter  # type: ignore[import-untyped]
from uvicorn.server import Server
from uvicorn_worker import UvicornWorker  # type: ignore[import-untyped]

from app.core.config import settings
from app.services.drain import run_drain

if TYPE_CHECKING:
    import socket
    from types import FrameType


class DrainingServer(Server):
    def __init__(self, *args: object, drain_timeout_s: float, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self._drain_timeout_s = drain_timeout_s
        self._drain_started = False
        self._drain_task: asyncio.Task[None] | None = None
        self._skip_drain = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    async def serve(self, sockets: list[socket.socket] | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        await super().serve(sockets=sockets)

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if sig != signal.SIGTERM or self._drain_timeout_s <= 0 or self._loop is None:
            super().handle_exit(sig, frame)
            return
        # A signal handler can interrupt the event loop mid-step, so it only ever
        # schedules work on the loop and never touches it directly.
        if self._drain_started:
            # Signalled again: stop waiting for calls.
            self._loop.call_soon_threadsafe(self._skip_drain.set)
            return
        self._drain_started = True
        self._loop.call_soon_threadsafe(self._start_drain, sig, frame)

    def _start_drain(self, sig: int, frame: FrameType | None) -> None:
        self._drain_task = asyncio.ensure_future(self._drain_then_exit(sig, frame))

    async def _drain_then_exit(self, sig: int, frame: FrameType | None) -> None:
        try:
            await run_drain(self._drain_timeout_s, skip=self._skip_drain)
        except Exception:
            structlog.get_logger().exception("drain_failed")
        finally:
            super().handle_exit(sig, frame)


class DrainingUvicornWorker(UvicornWorker):  # type: ignore[misc]
    async def _serve(self) -> None:
        self.config.app = self.wsgi
        server = DrainingServer(config=self.config, drain_timeout_s=settings.CALL_DRAIN_TIMEOUT_S)
        self._install_sigquit_handler()
        await server.serve(sockets=self.sockets)
        if not server.started:
            sys.exit(Arbiter.WORKER_BOOT_ERROR)
