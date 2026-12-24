"""
Async support for TypeDAL via thread offload.

All statements are pydal's unmodified sync code, run on a worker thread so the event loop
stays free. pydal keeps its connection in a thread local, so each pinned thread owns one
connection and one transaction.

Two entry points:

- flat `*_async` calls, which borrow a worker and **commit before returning**;
- `async with db.session():`, which pins one worker (and connection, and transaction) for its
  scope and commits on clean exit, or rolls back if the block raised.

Sessions live in a `ContextVar`; each binding is stamped with the task that created it, so a
task spawned inside a session doesn't silently join the parent's transaction.
"""

import asyncio
import concurrent.futures
import contextlib
import contextvars
import functools
import os
import threading
import typing as t
import warnings
from collections import deque
from types import TracebackType

import pydal
import pydal.connection
from pydal.helpers.classes import ExecutionHandler

if t.TYPE_CHECKING:  # pragma: no cover
    from .core import TypeDAL

__all__ = [
    "ACTIVE_SESSIONS",
    "AsyncSession",
    "BlockingAccessHandler",
    "BlockingDatabaseAccessWarning",
    "ConnectionWorker",
    "ConnectionWorkerPool",
    "FlatJob",
    "ReadWorker",
    "SessionBinding",
    "current_session",
    "read_workers_supported",
    "run_and_commit",
    "run_async",
    "run_read_async",
]


READ_ONLY_REFUSED = "25006"
SESSION_NOT_OPEN = "This session is not open. Use it inside its `async with` block"
SESSION_OTHER_LOOP = "This session belongs to another event loop. Open a session with db.session() in each loop"
type Waiter = "concurrent.futures.Future[ConnectionWorker] | FlatJob[t.Any]"


class ConnectionWorker:
    """
    One OS thread and, once it has run its first statement, one pydal connection.

    The connection is never closed between jobs, so the next job on this worker finds the same
    connection and transaction.
    """

    def __init__(self, db: "TypeDAL", name: str) -> None:
        """Set up the worker's single-thread executor; the connection appears on its first job."""
        self._db = db
        self.retired = False
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)

    def submit[T](self, fn: t.Callable[[], T]) -> "concurrent.futures.Future[T]":
        """
        Queue `fn` on this worker's thread without waiting for it.

        Unlike `run`, the returned future survives cancellation of the submitter (see
        `AsyncSession._abandon_worker`).
        """
        return self._executor.submit(fn)

    async def run[T](self, fn: t.Callable[[], T]) -> T:
        """Run `fn` on this worker's thread and await its result without blocking the loop."""
        return await asyncio.wrap_future(self.submit(fn))

    def shutdown(self) -> None:
        """
        Close this worker's connection on its own thread, then stop the thread.

        The close's result is collected so a failure is surfaced; the thread is stopped either way.
        """
        future = self._executor.submit(self._close_connection)
        try:
            future.result()
        finally:
            self._executor.shutdown(wait=True)

    def _close_connection(self) -> None:
        adapter = getattr(self._db, "_adapter", None)
        if adapter is None:  # pragma: no cover
            return

        # pydal recycles the connection into its own pool when that has room and closes it otherwise.
        # Don't pass `really=False`: without a pool that drops the connection unclosed.
        adapter.close(action="rollback")


class ReadWorker(ConnectionWorker):
    """Worker that runs read-only queries in autocommit mode on PostgreSQL."""

    def _close_connection(self) -> None:
        adapter = getattr(self._db, "_adapter", None)
        if adapter is None:  # pragma: no cover
            return

        connection = getattr(pydal.connection.THREAD_LOCAL, adapter._connection_uname_, None)
        if connection is None:
            return

        try:
            # Reset read-only and autocommit before PyDAL returns the connection to its pool.
            make_read_write(connection)
        except Exception:
            # Force-close the connection so the pool can't reuse it.
            adapter.close(action=_refuse_recycling)
        else:
            adapter.close(action="rollback")


def read_workers_supported(adapter: t.Any) -> bool:
    """Return True when the adapter is PostgreSQL with psycopg2."""
    return (
        getattr(adapter, "dbengine", None) == "postgres"
        and getattr(getattr(adapter, "driver", None), "__name__", "") == "psycopg2"
    )


def _refuse_recycling(_adapter: t.Any) -> None:
    raise RuntimeError("this connection must not be reused")


def make_read_only(connection: t.Any) -> None:
    """Enable autocommit and read-only mode on the psycopg2 connection."""
    if connection.status != psycopg2_extensions().STATUS_READY:
        # Commit the startup transaction so session settings stick.
        try:
            connection.commit()
        except Exception:  # pragma: no cover - aborted transaction
            connection.rollback()
    connection.set_session(readonly=True, autocommit=True)


def make_read_write(connection: t.Any) -> None:
    """Restore default read-write mode and disable autocommit on the connection."""
    if connection.autocommit or connection.readonly is not None:
        connection.autocommit = True  # the session setting can only be reset outside a transaction
        connection.readonly = None
        connection.autocommit = False


def psycopg2_extensions() -> t.Any:
    """Import and return `psycopg2.extensions` on demand."""
    from psycopg2 import extensions

    return extensions


def run_read_only[T](db: "TypeDAL", call: t.Callable[[], T]) -> T:
    """Run `call` in read-only autocommit mode, re-enabling it if PyDAL replaced the connection."""
    connection = db._adapter.connection
    try:
        if not (connection.autocommit and connection.readonly):
            make_read_only(connection)
        return call()
    except Exception as e:
        if connection.closed:
            raise _UnsettledConnectionError(e) from e
        raise


class FlatJob[T]:
    """Hold an async call and the future its caller awaits."""

    __slots__ = ("call", "future")

    def __init__(self, call: t.Callable[[], T]) -> None:
        """Pair `call` with a new future."""
        self.call = call
        self.future: concurrent.futures.Future[T] = concurrent.futures.Future()


class ConnectionWorkerPool:
    """
    A bounded set of `ConnectionWorker`s for one `TypeDAL`.

    Worker count is connection count, so the bound defaults to `max(4, pool_size)`.
    Hand-over uses a plain `concurrent.futures.Future` rather than an asyncio primitive, so one
    pool can serve several event loops (tests get a fresh loop per test).
    """

    def __init__(
        self,
        db: "TypeDAL",
        max_workers: int,
        worker_class: type[ConnectionWorker] = ConnectionWorker,
        name: str = "typedal-async",
    ) -> None:
        """Set up an empty pool that lazily creates up to `max_workers` workers."""
        self._db = db
        self._max_workers = max(1, max_workers)
        self._worker_class = worker_class
        self._name = name
        self._lock = threading.Lock()
        self._idle: list[ConnectionWorker] = []
        self._waiters: deque[Waiter] = deque()
        self._workers: set[ConnectionWorker] = set()

    @property
    def _created(self) -> int:
        return len(self._workers)

    def _add_worker(self) -> ConnectionWorker:
        """The caller must hold `self._lock`."""
        worker = self._worker_class(self._db, f"{self._name}-{len(self._workers) + 1}")
        self._workers.add(worker)
        return worker

    def _claim(self, waiter: Waiter) -> ConnectionWorker | None:
        """The caller must hold `self._lock`."""
        if self._idle:
            return self._idle.pop()
        if len(self._workers) < self._max_workers:
            return self._add_worker()

        self._waiters.append(waiter)
        return None

    def submit[T](self, call: t.Callable[[], T]) -> "concurrent.futures.Future[T]":
        """Run `call` on a worker, return its future, and release the worker when done."""
        job = FlatJob(call)
        with self._lock:
            worker = self._claim(job)
            if worker is None:
                return job.future

            job.future.set_running_or_notify_cancel()

        self._start(worker, job)
        return job.future

    def _start(self, worker: ConnectionWorker, job: "FlatJob[t.Any]") -> None:
        try:
            worker.submit(functools.partial(self._run, worker, job))
        except BaseException as e:
            self._discard_elsewhere(worker)
            job.future.set_exception(e)

    def _discard_elsewhere(self, worker: ConnectionWorker) -> None:
        def _do_discard() -> None:
            with contextlib.suppress(Exception):
                self.discard(worker)

        # a worker can't wait for its own thread to stop
        threading.Thread(target=_do_discard, name=f"{self._name}-discard", daemon=True).start()

    def _run(self, worker: ConnectionWorker, job: "FlatJob[t.Any]") -> None:
        try:
            result = job.call()
        except _UnsettledConnectionError as e:
            self._discard_elsewhere(worker)
            job.future.set_exception(e.original)
        except BaseException as e:
            # Release the worker before resolving the future so callers can reuse it.
            self.release(worker)
            job.future.set_exception(e)
        else:
            self.release(worker)
            job.future.set_result(result)

    def acquire(self) -> "concurrent.futures.Future[ConnectionWorker]":
        """Claim a worker, or queue for one if the pool is saturated."""
        future: concurrent.futures.Future[ConnectionWorker] = concurrent.futures.Future()
        with self._lock:
            worker = self._claim(future)
            if worker is None:
                return future

        future.set_result(worker)
        return future

    async def acquire_async(self) -> ConnectionWorker:
        """Await a worker, giving it back if this task is cancelled after it was handed over."""
        future = self.acquire()
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            if not future.cancel() and not future.cancelled() and not future.exception():  # pragma: no cover
                # the pool assigned the worker just before the cancellation, so give it back
                self.release(future.result())
            raise

    def _next_waiter(self) -> "Waiter | None":
        """The longest-waiting claimant that hasn't cancelled, if any. Caller holds `self._lock`."""
        while self._waiters:
            waiter = self._waiters.popleft()
            future = waiter.future if isinstance(waiter, FlatJob) else waiter
            if future.set_running_or_notify_cancel():
                return waiter

        return None

    def _hand_over(self, worker: ConnectionWorker, waiter: Waiter) -> None:
        if isinstance(waiter, FlatJob):
            self._start(worker, waiter)
        else:
            waiter.set_result(worker)

    def release(self, worker: ConnectionWorker) -> None:
        """Give a worker back, straight to the longest-waiting claimant if there is one."""
        with self._lock:
            waiter = None if worker.retired else self._next_waiter()
            if waiter is None and not worker.retired:
                self._idle.append(worker)
                return

        if waiter is None:
            self._discard_elsewhere(worker)
        else:
            self._hand_over(worker, waiter)

    def discard(self, worker: ConnectionWorker) -> None:
        """
        Drop a worker whose connection can no longer be trusted, freeing its slot in the pool.

        A replacement worker is built on the spot for the next claimant, which would otherwise
        never see the freed slot.
        """
        replacement: ConnectionWorker | None = None
        waiter: Waiter | None = None
        with self._lock:
            self._workers.discard(worker)
            if waiter := self._next_waiter():
                replacement = self._add_worker()

        if replacement is not None and waiter is not None:
            self._hand_over(replacement, waiter)

        worker.shutdown()

    def shutdown(self) -> None:
        """
        Close every idle worker's connection and stop its thread. Blocking; safe from sync code.

        Held workers are left to their owners and closed when released; queued waiters are failed.
        Later calls simply create new workers.
        All idle workers are tried even if some fail, and the failures are raised together.
        """
        with self._lock:
            workers, self._idle = self._idle, []
            self._workers.difference_update(workers)
            for held in self._workers:
                held.retired = True
            waiters, self._waiters = self._waiters, deque()

        while waiters:
            waiter = waiters.popleft()
            future = waiter.future if isinstance(waiter, FlatJob) else waiter
            if future.set_running_or_notify_cancel():  # pragma: no branch - a cancelled waiter needs nothing
                future.set_exception(RuntimeError("The async worker pool is shutting down."))

        errors: list[Exception] = []
        for worker in workers:
            try:
                worker.shutdown()
            except Exception as e:  # pragma: no cover - needs a connection that refuses to close
                errors.append(e)

        if errors:  # pragma: no cover - same
            raise ExceptionGroup("closing async worker connections failed", errors)


class SessionBinding(t.NamedTuple):
    """A session paired with the task that bound it."""

    session: "AsyncSession"
    task: "asyncio.Task[t.Any] | None"


ACTIVE_SESSIONS: contextvars.ContextVar[dict[int, SessionBinding]] = contextvars.ContextVar("typedal_async_sessions")


def current_session(db: "TypeDAL") -> "AsyncSession | None":
    """
    The session `db` is currently in, for *this* task only.

    Bindings inherited from a parent task are ignored, so sibling tasks can't interleave
    statements on one connection.
    """
    sessions = ACTIVE_SESSIONS.get(None)
    if sessions is None:
        return None
    binding = sessions.get(id(db))
    if binding is None:
        return None
    try:
        task = asyncio.current_task()
    except RuntimeError:  # Worker threads inherit the context but have no event loop.
        return None

    return binding.session if binding.task is task else None


class AsyncSession:
    """
    A transaction with a worker thread pinned to it. Entered with `async with db.session():`.

    The worker (and connection) is taken on the first statement and given back on
    commit/rollback. Exiting commits, or rolls back if the block raised.

    Tasks that share a session take turns, so each call finishes before the next one starts.
    """

    def __init__(self, db: "TypeDAL") -> None:
        """Create an unentered session for `db`; no worker is claimed yet."""
        self._db = db
        self._worker: ConnectionWorker | None = None
        self._token: contextvars.Token[dict[int, SessionBinding]] | None = None
        # Stack of outer sessions joined by nested `async with` blocks.
        self._joined: list[AsyncSession | None] = []
        # Fresh lock per block so queued calls can't spill into a later one.
        self._turn: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> "AsyncSession":
        """Bind this session to the current task, or join an outer one for the same database."""
        outer = current_session(self._db)
        if self._joined and outer is not (self._outer or self):
            # Reject another task before joining `outer` to keep transactions separate.
            raise RuntimeError("This session is in use by another task. Open a session with db.session() in each task")

        if outer:
            # nested `async with db.session()` in one task: one transaction, not two.
            self._joined.append(outer)
            return outer

        sessions = dict(ACTIVE_SESSIONS.get({}))
        sessions[id(self._db)] = SessionBinding(self, asyncio.current_task())
        self._token = ACTIVE_SESSIONS.set(sessions)
        self._joined.append(None)
        self._turn = asyncio.Lock()
        self._loop = asyncio.get_running_loop()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Settle the transaction (commit, or rollback when the block raised) and unbind."""
        if self._joined[-1] is not None:
            self._joined.pop()
            return

        try:
            if exc_type is None:
                await self._commit_or_rollback()
            else:
                await self.rollback()
        finally:
            # the settle above is made of ordinary awaits, and a cancellation delivered into one of
            # them unwinds this scope with the worker still held and the transaction still open.
            # a no-op when the settle got through - by then there is no worker left to hold.
            self._abandon_worker()
            self._turn = None

            if self._token is not None:  # pragma: no branch - defensive, exit always follows enter
                ACTIVE_SESSIONS.reset(self._token)
                self._token = None
            # Keep marked in use until settled so another task can't enter.
            self._joined.pop()

    async def run_sync[**P, T](self, fn: t.Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """
        Run ordinary *sync* TypeDAL code on this session's worker.

        The function uses the session's connection and transaction. Raises `RuntimeError` if the session is not open.
        """
        if (outer := self._outer) is not None:
            return await outer.run_sync(fn, *args, **kwargs)
        if (turn := self._current_turn()) is None:
            raise RuntimeError(SESSION_NOT_OPEN)

        call = functools.partial(fn, *args, **kwargs) if (args or kwargs) else t.cast(t.Callable[[], T], fn)
        async with turn:
            worker = await self._acquire(turn)
            return await worker.run(_in_context(call))

    @property
    def _outer(self) -> "AsyncSession | None":
        outer = self._joined[-1] if self._joined else None
        return None if outer is self else outer

    async def commit(self) -> None:
        """Commit this transaction and release the worker. Does nothing if there is no open transaction."""
        if (outer := self._outer) is not None:
            return await outer.commit()
        await self._settle(self._db.commit)

    async def rollback(self) -> None:
        """Roll back this transaction and release the worker. Does nothing if there is no open transaction."""
        if (outer := self._outer) is not None:
            return await outer.rollback()
        if self._worker is None:
            # Don't wait for a pending call that may need rollback to return first.
            return
        await self._settle(self._db.rollback)

    def _current_turn(self) -> asyncio.Lock | None:
        if self._turn is not None and self._loop is not asyncio.get_running_loop():
            raise RuntimeError(SESSION_OTHER_LOOP)
        return self._turn

    async def _acquire(self, turn: asyncio.Lock) -> ConnectionWorker:
        if self._turn is turn:
            worker = self._worker or await self._db._async_workers.acquire_async()
            if self._turn is turn:
                self._worker = worker
                return worker

            self._db._async_workers.release(worker)

        raise RuntimeError(SESSION_NOT_OPEN)

    async def _commit_or_rollback(self) -> None:
        """Commit, falling back to a rollback so the scope never ends with the transaction open."""
        try:
            await self.commit()
        except BaseException:
            try:
                await self.rollback()
            except Exception:
                # neither commit nor rollback got through: this connection is not fit to be reused.
                self._discard_worker()
            raise

    async def _settle(self, action: t.Callable[[], None]) -> None:
        if (turn := self._current_turn()) is None:
            return

        async with turn:
            worker = self._worker
            if worker is None or self._turn is not turn:
                return

            # the worker is released only once the transaction is actually settled: giving it back
            # while the transaction is still open would hand it to the next borrower mid-write, and
            # clearing `self._worker` first would leave this session unable to try again.
            await worker.run(action)

            # If the session already closed, `_abandon_worker` releases the worker.
            if self._turn is turn:
                self._worker = None
                self._db._async_workers.release(worker)

    def _abandon_worker(self) -> None:
        """
        Give back a worker whose settle never finished, without awaiting anything.

        Last resort when cancellation unwinds `__aexit__` mid-settle: the rollback is *submitted*
        to the worker, which returns itself to the pool from its own thread once that is through.
        """
        worker, self._worker = self._worker, None
        if worker is None:
            return

        pool = self._db._async_workers

        def rollback_and_release() -> None:
            try:
                self._db.rollback()
            except Exception:
                # a connection that will not roll back is not fit for the next borrower either.
                pool._discard_elsewhere(worker)
            else:
                pool.release(worker)

        with contextlib.suppress(RuntimeError):  # the worker may already have been shut down
            worker.submit(rollback_and_release)

    def _discard_worker(self) -> None:
        worker, self._worker = self._worker, None
        if worker is None:  # pragma: no cover - only reached from a failed settle, which held one
            return

        self._db._async_workers._discard_elsewhere(worker)


def _in_context[T](call: t.Callable[[], T]) -> t.Callable[[], T]:
    return functools.partial(contextvars.copy_context().run, call)


async def run_async[**P, T](db: "TypeDAL", fn: t.Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """
    Run a sync callable on a worker thread: the primitive every `*_async` method is built on.

    Inside a session it joins that session's worker and transaction. Outside one it borrows a
    worker and commits before returning, so the write isn't silently lost to the next borrower.
    """
    call = functools.partial(fn, *args, **kwargs) if (args or kwargs) else t.cast(t.Callable[[], T], fn)

    if session := current_session(db):
        return await session.run_sync(call)

    return await asyncio.wrap_future(db._async_workers.submit(functools.partial(run_and_commit, db, _in_context(call))))


async def run_read_async[**P, T](db: "TypeDAL", fn: t.Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run a read-only call on a read worker, falling back to `run_async` if the database rejects a write."""
    readers = db._async_readers
    if readers is None or current_session(db):
        return await run_async(db, fn, *args, **kwargs)

    call = functools.partial(fn, *args, **kwargs) if (args or kwargs) else t.cast(t.Callable[[], T], fn)
    try:
        return await asyncio.wrap_future(readers.submit(functools.partial(run_read_only, db, _in_context(call))))
    except Exception as e:
        if getattr(e, "pgcode", None) != READ_ONLY_REFUSED:
            raise

    return await run_async(db, fn, *args, **kwargs)


class BlockingDatabaseAccessWarning(RuntimeWarning):
    """
    A database statement ran on a thread with a running event loop, blocking it.

    Severity is yours to pick, with the `warnings` machinery you already have:
    `warnings.filterwarnings("error", category=BlockingDatabaseAccessWarning)` for CI,
    `"ignore"` to opt out, `warnings.catch_warnings()` for a local escape hatch.
    """


# attribute the warning to the caller instead of to this module: it names the offending line, and
# it puts the per-callsite dedup registry in the user's module rather than in this one.
_SKIP_FRAMES = (os.path.dirname(__file__), os.path.dirname(pydal.__file__))


class BlockingAccessHandler(ExecutionHandler):
    """
    Warn whenever a statement executes on a thread that is running an event loop.

    pydal runs every statement through its execution handlers, so this one place catches the
    forgotten `*_async` call, lazy relationships and bare pydal `Reference` lookups alike.
    Detection needs no flag or contextvar: worker threads, `run_in_executor` and plain sync code
    have no running loop, so `get_running_loop()` fails there and the handler stays silent.

    Installed by `TypeDAL.execution_handlers`; drop it from that list to disable the guard.
    """

    def before_execute(self, command: str) -> None:
        """Complain if this thread should have offloaded the statement instead of running it."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop on this thread: sync code, worker thread or executor. nothing to block.

        warnings.warn(
            "Database statement executed on a thread with a running event loop, which blocks it. "
            "Use the `*_async` twin, `await db.run_sync(...)`, or join the relationship to avoid "
            f"the extra query. command: {command}",
            category=BlockingDatabaseAccessWarning,
            skip_file_prefixes=_SKIP_FRAMES,
            stacklevel=2,
        )


class _UnsettledConnectionError(Exception):
    def __init__(self, original: BaseException) -> None:
        self.original = original


def run_and_commit[T](db: "TypeDAL", call: t.Callable[[], T]) -> T:
    """
    Run `call` on the worker's thread and settle its transaction: commit, or rollback on error.

    The commit is guarded too: a failed commit leaving the transaction open would poison the
    next borrower of this worker.
    """
    try:
        result = call()
    except BaseException as exc:
        try:
            db.rollback()
        except Exception as rollback_err:
            raise _UnsettledConnectionError(rollback_err) from exc
        raise

    try:
        db.commit()
    except BaseException as exc:
        try:
            db.rollback()
        except Exception as rollback_err:
            raise _UnsettledConnectionError(rollback_err) from exc
        raise

    return result
