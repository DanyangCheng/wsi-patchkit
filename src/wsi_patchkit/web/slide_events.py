"""Filesystem discovery and bounded SSE notifications for the slide list."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from starlette.types import ASGIApp, Receive, Scope, Send

if TYPE_CHECKING:
    from .__main__ import SlideDirectoryScanner

_LOGGER = logging.getLogger(__name__)


class SlideEvents:
    """Coalesce changes for each connected browser without retaining history."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[None]] = set()

    def notify(self) -> None:
        for queue in self._subscribers:
            if queue.empty():
                queue.put_nowait(None)

    async def stream(self) -> AsyncIterator[str]:
        queue: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        self._subscribers.add(queue)
        try:
            # Every connection reconciles its snapshot, including reconnects.
            yield "event: slides-changed\ndata: {}\n\n"
            while True:
                try:
                    await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                else:
                    yield "event: slides-changed\ndata: {}\n\n"
        finally:
            self._subscribers.discard(queue)


class SlideMutationNotifications:
    """Notify browsers after successful slide and access-management writes."""

    def __init__(self, app: ASGIApp, events: SlideEvents) -> None:
        self.app = app
        self.events = events

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        relevant = (
            scope["type"] == "http"
            and scope["method"] in {"POST", "PUT", "PATCH", "DELETE"}
            and (
                path == "/api/slides/upload"
                or path.startswith(("/api/users", "/api/groups"))
                or (
                    path.startswith("/api/personal/slides/")
                    and path.endswith(("/trash", "/restore"))
                )
                or (
                    path.startswith("/api/personal/uploads/")
                    and path.endswith("/complete")
                )
            )
        )

        async def send_response(message):
            if message["type"] == "http.response.start" and message["status"] < 400:
                self.events.notify()
            await send(message)

        await self.app(scope, receive, send_response if relevant else send)


async def watch_slide_directories(
    scanner: SlideDirectoryScanner,
    refresh: Callable[[], Awaitable[bool]],
) -> None:
    """Scan on filesystem events, then recheck pending files after stability."""
    from watchfiles import Change, awatch

    from .__main__ import SLIDE_EXTENSIONS

    def relevant_change(change: Change, value: str) -> bool:
        path = Path(value)
        return not path.name.startswith(".upload-") and (
            change == Change.deleted
            or path.suffix.lower() in SLIDE_EXTENSIONS
            or path.is_dir()
        )

    while True:
        try:
            pending = True
            next_check = 0.0
            async for changes in awatch(
                *scanner.directories,
                watch_filter=relevant_change,
                debounce=300,
                step=100,
                rust_timeout=1000,
                yield_on_timeout=True,
            ):
                # The first timeout reconciles changes during watcher startup.
                # Idle timeouts never cause directory scans.
                if changes or (pending and time.monotonic() >= next_check):
                    try:
                        pending = await refresh()
                    except (OSError, ValueError):
                        _LOGGER.exception("Unable to refresh slide directories")
                        pending = True
                    next_check = time.monotonic() + max(scanner.interval, 0.1)
        except OSError:
            _LOGGER.exception("Unable to watch slide directories; retrying")
            await asyncio.sleep(1)
