import asyncio
from typing import Awaitable, Callable, Literal

from loguru import logger

DeployRun = Callable[[], Awaitable[None]]


class DeployQueue:
    """Runs deploys one at a time, in order of arrival, inside this process.

    The worker is a separate asyncio task, not a Starlette background task, so a
    run does not depend on the request that triggered it, and shutdown reaches
    `stop()` without waiting for the whole queue.
    """

    def __init__(self, pause_seconds: float = 7) -> None:
        # Ctrl-C also kills the commands of the running deploy. The pause gives
        # `stop()` time to empty the queue before the next deploy would start, so
        # it must be longer than `--timeout-graceful-shutdown` in run.sh.
        self._pause_seconds = pause_seconds
        self._waiting: dict[str, tuple[str, DeployRun]] = {}
        self._worker: asyncio.Task[None] | None = None
        self._pausing = False

    def add(
        self, route: str, name: str, run: DeployRun
    ) -> Literal["started", "queued"]:
        # `add` and the step from "waiting" to "running" in `_work` contain no
        # await, so a trigger can not slip between them and get lost.
        if self._worker is None or self._worker.done():
            self._waiting[route] = (name, run)
            self._worker = asyncio.create_task(self._work())
            return "started"

        if route in self._waiting:
            logger.info("Webhook joins the run that is already waiting: {}", name)
        # A key that is already there keeps its place in the dict, so the newest
        # trigger replaces the waiting one without losing its turn.
        self._waiting[route] = (name, run)
        return "queued"

    async def stop(self) -> None:
        """Drop the waiting runs, then let the running one finish."""
        self._drop_waiting()
        if self._worker is not None:
            if self._pausing:
                self._worker.cancel()
            await asyncio.wait([self._worker])

    async def _work(self) -> None:
        try:
            while self._waiting:
                route = next(iter(self._waiting))
                name, run = self._waiting.pop(route)
                try:
                    await run()
                except (Exception, asyncio.CancelledError) as exc:
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():
                        raise
                    logger.exception("Webhook run crashed: name={} error={}", name, exc)
                if self._waiting:
                    self._pausing = True
                    await asyncio.sleep(self._pause_seconds)
                    self._pausing = False
        finally:
            # Not empty only if the worker itself is ended, for example by a
            # second Ctrl-C, when uvicorn skips the shutdown that calls `stop()`.
            self._drop_waiting()

    def _drop_waiting(self) -> None:
        if self._waiting:
            logger.warning(
                "Shutdown: waiting webhooks are lost, trigger them again: {}",
                ", ".join(name for name, _ in self._waiting.values()),
            )
            self._waiting.clear()
