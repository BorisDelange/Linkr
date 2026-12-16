"""Requests that may outlive the gateway's read timeout.

A large dataset preview or import can take minutes, and the reverse proxy in
front of the API (nginx: 60 s by default) answers 504 long before — while the
work goes on, unseen. A route opts in by wrapping its work in ``respond``: when
the work finishes within ``WAIT_SECONDS`` the response is exactly what it would
have been; otherwise the route answers ``202`` with ``{"deferredTaskId": …}``, the work
keeps running, and the client polls
``GET /deferred/{id}`` until it gets the very response the route would have sent
(the frontend's ``apiRequest`` does this transparently).

A route that names an owner (a project or a workspace) and a label also gets
its long work into the ``jobs`` table once it outlives ``WAIT_SECONDS``: it shows
in the jobs panel, and cancelling it there cancels the work — the poll then reads
the cancellation (499). The 202 then points at the job's id. A heavy route also
names a lane, so its work waits for its turn behind the jobs of that lane (two
heavy DuckDB queries never run together).

State is in memory: the API runs a single worker. A restart loses an unfinished
task (its job, if any, is reconciled to an error), and the poll then reads 404.

The work must not use the request's DB session — the session closes when the
first response is sent. Check permissions before calling ``respond``.
"""

import asyncio
import contextvars
import logging
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from fastapi import HTTPException, status
from fastapi.responses import JSONResponse

from app.core import audit
from app.core.database import async_session

logger = logging.getLogger(__name__)

WAIT_SECONDS = 20.0
# A finished task nobody came back for is dropped after this long.
_KEEP_SECONDS = 600.0
# Work keeps running after its client gives up, so without a cap one user could
# pile up any number of multi-minute imports. Counts the work past WAIT_SECONDS.
MAX_RUNNING_PER_USER = 4
# Each running work holds an app-database connection and a worker thread, both
# shared by every user: one user's run a few at a time, the rest wait their turn
# holding neither. A page's burst of queries waits rather than fails; past the
# ceiling, counted from admission, a request is refused at once.
MAX_CONCURRENT_PER_USER = 6
MAX_IN_FLIGHT_PER_USER = 100


T = TypeVar("T")


# How long a stopped query is waited for, past which it is let go: by then its
# connection, stuck, has been taken out of the pool (query_cancel.STUCK_AFTER_S).
STOP_WAIT_SECONDS = 75.0


async def until_stopped(work: Awaitable[T], stop: Callable[[], object], give_up_after: float | None = None) -> T:
    """Await `work`; when cancelled, `stop` it and wait for it to end before the
    cancellation goes on. A query runs in a thread a cancel does not reach: left
    behind, it would go on holding its lane slot and its connection — unseen,
    its job reading as stopped.

    A second cancel (a pause, then Stop in the panel) stops it again and waits
    on: it used to let go of it there. Only past `give_up_after` seconds is a
    query that ignores its interrupt let go of, with a warning."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stop()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (STOP_WAIT_SECONDS if give_up_after is None else give_up_after)
        while not task.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning("a stopped query still runs after its interrupt; let go of it")
                break
            try:
                await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError:
                stop()
        if task.done() and not task.cancelled():
            task.exception()  # retrieved: its failure is the stop's, not news
        raise


@dataclass
class _Entry:
    user_id: str
    task: asyncio.Task
    finished_at: float | None = None


_tasks: dict[str, _Entry] = {}
_running: dict[str, int] = {}
_in_flight: dict[str, int] = {}
# Per event loop: a semaphore belongs to the loop it first waited in.
_user_slots: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Semaphore]]" = (
    weakref.WeakKeyDictionary()
)


def _user_slot(user_id: str) -> asyncio.Semaphore:
    slots = _user_slots.setdefault(asyncio.get_running_loop(), {})
    if user_id not in slots:
        slots[user_id] = asyncio.Semaphore(MAX_CONCURRENT_PER_USER)
    return slots[user_id]


def _land(user_id: str) -> None:
    left = _in_flight.get(user_id, 1) - 1
    if left > 0:
        _in_flight[user_id] = left
    else:
        _in_flight.pop(user_id, None)


def _pending_response(task_id: str) -> JSONResponse:
    # A key no route body uses, so the client cannot mistake a real 202 for it.
    return JSONResponse({"deferredTaskId": task_id}, status_code=202)


def _sweep() -> None:
    now = time.monotonic()
    for task_id, entry in list(_tasks.items()):
        if entry.task.done():
            if entry.finished_at is None:
                entry.finished_at = now
            elif now - entry.finished_at > _KEEP_SECONDS:
                _tasks.pop(task_id, None)


def _release(user_id: str) -> None:
    left = _running.get(user_id, 1) - 1
    if left > 0:
        _running[user_id] = left
    else:
        _running.pop(user_id, None)


def _on_done(task: asyncio.Task) -> None:
    # Retrieved here so a client that disconnected before the task was registered
    # (nobody will ever poll it) does not leave "exception never retrieved".
    if not task.cancelled():
        task.exception()


def _log_failure_left_behind(task: asyncio.Task) -> None:
    # The type only: a database's error text quotes row values.
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.warning("Deferred work failed with no client waiting: %s", type(exc).__name__)


def session():
    """A session of the work's own: the request's closes with the first response."""
    return async_session()


@dataclass(frozen=True)
class AsJob:
    """How long work shows in the jobs panel: its owner (exactly one of a project
    and a workspace), its label, and the lane it waits in (None: it starts at once)."""

    label: str
    project_uid: str | None = None
    workspace_id: str | None = None
    lane: str | None = None
    # What the work runs (a query's SQL), shown with the job.
    input: str | None = None
    # A job from the start, however short the work: what reads or writes a
    # database, so every query to it shows in the panel and can be stopped there.
    always: bool = False
    # The job's kind when `always` ("sql_query" for a query).
    kind: str = "task"
    # The action it is one of, folded into one row of the panel (jobs.create).
    group_key: str | None = None
    group_label: str | None = None
    # The work's result in one line, as the output of the job it became.
    outcome: Callable[[Any], str] | None = None


# The job the running work shows as, when it has one from the start: the work
# writes its outcome there (a query's row count).
current_job: contextvars.ContextVar[str | None] = contextvars.ContextVar("deferred_job", default=None)


class Stopped(HTTPException):
    """Work stopped before it answered — its job ends cancelled, not in error.
    The client tells a stop from a failure by these details (lib/api/query-stopped.ts)."""

    def __init__(self, detail: str = "query cancelled") -> None:
        super().__init__(status.HTTP_409_CONFLICT, detail)


class CancelledFromPanel(Stopped):
    """Work stopped from the jobs panel before it answered."""

    def __init__(self) -> None:
        super().__init__("cancelled from the jobs panel")


async def respond(user_id: str, work: Callable[[], Awaitable[Any]], as_job: AsJob | None = None) -> Any:
    """Run `work`; its result (or exception) if it ends within `WAIT_SECONDS`,
    else a 202 pointing at the task it keeps running as — a job of the panel when
    `as_job` says how."""
    from app.services.execution import jobs

    _sweep()
    if _running.get(user_id, 0) >= MAX_RUNNING_PER_USER or _in_flight.get(user_id, 0) >= MAX_IN_FLIGHT_PER_USER:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many long-running requests in progress; wait for one to finish.",
        )
    _in_flight[user_id] = _in_flight.get(user_id, 0) + 1
    try:
        started = _Started(as_job is None or as_job.lane is None)
        job_id: str | None = None
        if as_job is not None and as_job.always and (as_job.project_uid or as_job.workspace_id):
            async with session() as db:
                job = await jobs.create(
                    db, as_job.project_uid, int(user_id), as_job.kind, as_job.label,
                    workspace_id=as_job.workspace_id, input=as_job.input, running=started.now,
                    group_key=as_job.group_key, group_label=as_job.group_label,
                )
            job_id = job.id
    except BaseException:
        _land(user_id)
        raise
    token = current_job.set(job_id)

    async def run() -> Any:
        async with _user_slot(user_id):
            if started.now:
                return await work()
            async with jobs.lane_slot(as_job.lane):
                await started.mark()
                return await work()

    # Created with the job in its context: the work reads it there.
    task = asyncio.create_task(run())
    current_job.reset(token)
    task.add_done_callback(_on_done)
    task.add_done_callback(lambda _: _land(user_id))
    if job_id is not None:
        async with started.lock:
            started.job_id = job_id
            await jobs.adopt(job_id, task, running=started.now, written=started.now, outcome=as_job.outcome)
    try:
        return await asyncio.wait_for(asyncio.shield(task), WAIT_SECONDS)
    except asyncio.CancelledError:
        # The work was stopped from the panel, not this request: say so, as a
        # query stopped by its client is (409).
        if task.cancelled() and not asyncio.current_task().cancelling():
            raise CancelledFromPanel() from None
        task.add_done_callback(_log_failure_left_behind)
        audit.follow(task)
        raise
    except TimeoutError:
        # Only long work counts against the cap: every query goes through here,
        # and a page firing a few at once must not be refused.
        _running[user_id] = _running.get(user_id, 0) + 1
        task.add_done_callback(lambda _: _release(user_id))
        audit.follow(task)
        task_id = uuid.uuid4().hex
        # An entity outside any project and workspace (a user's own settings) has
        # no panel to show in: it stays a plain deferred request.
        if job_id is not None:
            task_id = job_id
        elif as_job is not None and (as_job.project_uid or as_job.workspace_id):
            task_id = await _as_job(user_id, task, as_job, started)
        _tasks[task_id] = _Entry(user_id=user_id, task=task)
        return _pending_response(task_id)


@dataclass
class _Started:
    """Whether the work has its lane slot yet, and the job showing it, if any:
    adopted while it waits, the job is queued, and runs once the slot is taken."""

    now: bool
    job_id: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def mark(self) -> None:
        from app.services.execution import jobs

        # Under the lock: adopt's first write and this one must not cross.
        async with self.lock:
            self.now = True
            if self.job_id is not None:
                await jobs.mark_running(self.job_id)


async def _as_job(user_id: str, task: asyncio.Task, as_job: AsJob, started: _Started) -> str:
    """Record long work as a job of the panel; its status follows the task."""
    from app.services.execution import jobs

    async with session() as db:
        job = await jobs.create(
            db, as_job.project_uid, int(user_id), "task", as_job.label, workspace_id=as_job.workspace_id,
            input=as_job.input, group_key=as_job.group_key, group_label=as_job.group_label,
        )
    async with started.lock:
        started.job_id = job.id
        await jobs.adopt(job.id, task, running=started.now, outcome=as_job.outcome)
    return job.id


def poll(user_id: str, task_id: str) -> Any:
    """The task's outcome once done — its result (None included), or its
    exception re-raised so the poll answers with the status the route would have
    used. 404 when the id is unknown or belongs to someone else."""
    entry = _tasks.get(task_id)
    if entry is None or entry.user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown or expired task")
    if not entry.task.done():
        return _pending_response(task_id)
    _tasks.pop(task_id, None)
    if entry.task.cancelled():
        # Cancelled from the jobs panel: nobody else could.
        raise HTTPException(499, "The task was cancelled")
    exc = entry.task.exception()
    if exc is not None:
        raise exc
    return entry.task.result()
