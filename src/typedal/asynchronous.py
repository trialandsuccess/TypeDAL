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


class ConnectionWorker:
    """
    One OS thread and, once it has run its first statement, one pydal connection.

    The connection is never closed between jobs, so the next job on this worker finds the same
    connection and transaction.
    """

    def __init__(self, db: "TypeDAL", name: str) -> None:
        """Set up the worker's single-thread executor; the connection appears on its first job."""
        self._db = db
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
    """
    A worker whose connection only reads: autocommit, in a session the database itself keeps read-only.

    Opt-in (`async_read_workers`), PostgreSQL with psycopg2 only. A SELECT on an ordinary connection is three round
    trips (BEGIN, the statement, COMMIT); here it is one, and no transaction is left open that could block others.
    """

    def _close_connection(self) -> None:
        adapter = getattr(self._db, "_adapter", None)
        if adapter is None:  # pragma: no cover
            return

        connection = getattr(pydal.connection.THREAD_LOCAL, adapter._connection_uname_, None)
        if connection is None:
            return

        try:
            # pydal may recycle this connection into its pool, where anyone can pick it up: as it was made
            make_read_write(connection)
        except Exception:
            adapter.close(action=_refuse_recycling)  # can't be restored: closed for good, never pooled
        else:
            adapter.close(action="rollback")


def read_workers_supported(adapter: t.Any) -> bool:
    """Whether read workers can be used with this adapter: PostgreSQL through psycopg2 (other setups ignore them)."""
    return (
        getattr(adapter, "dbengine", None) == "postgres"
        and getattr(getattr(adapter, "driver", None), "__name__", "") == "psycopg2"
    )


def _refuse_recycling(_adapter: t.Any) -> None:
    """A close `action` that fails, which is how pydal is told not to put the connection in its pool."""
    raise RuntimeError("this connection must not be reused")


def make_read_only(connection: t.Any) -> None:
    """Put a psycopg2 connection in autocommit, in a session the server keeps read-only (one round trip)."""
    if connection.status != psycopg2_extensions().STATUS_READY:
        # Commit (not rollback) any initial after_connection / SET transaction so session settings
        # (CLIENT_ENCODING, standard_conforming_strings, search_path, TimeZone, ...) are preserved.
        try:
            connection.commit()
        except Exception:  # pragma: no cover - aborted transaction
            connection.rollback()
    connection.set_session(readonly=True, autocommit=True)


def make_read_write(connection: t.Any) -> None:
    """Undo `make_read_only`: transactions again, and the server's own default for read-only."""
    if connection.autocommit or connection.readonly is not None:
        connection.autocommit = True  # the session setting can only be reset outside a transaction
        connection.readonly = None
        connection.autocommit = False


def psycopg2_extensions() -> t.Any:
    """psycopg2.extensions, imported when a read worker first needs it (psycopg2 is an optional driver)."""
    from psycopg2 import extensions

    return extensions


# SQLSTATE read_only_sql_transaction: the statement would have written
READ_ONLY_REFUSED = "25006"


def run_read_only[T](db: "TypeDAL", call: t.Callable[[], T]) -> T:
    """
    Run `call` on a read worker's thread. Nothing to settle afterwards: there is no transaction.

    The mode is checked on every job, since pydal replaces a connection that dropped.
    """
    connection = db._adapter.connection
    if not (connection.autocommit and connection.readonly):
        make_read_only(connection)

    return call()


class FlatJob[T]:
    """
    One flat `*_async` call: what to run, and the future its caller awaits.

    It waits in the pool's queue like a claim for a worker, but is started by the pool itself
    (see `ConnectionWorkerPool.submit`) instead of being handed a worker to use.
    """

    __slots__ = ("call", "future")

    def __init__(self, call: t.Callable[[], T]) -> None:
        """Pair `call` with a fresh future."""
        self.call = call
        self.future: concurrent.futures.Future[T] = concurrent.futures.Future()


type Waiter = "concurrent.futures.Future[ConnectionWorker] | FlatJob[t.Any]"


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
        self._created = 0
        self._closed = False

    def submit[T](self, call: t.Callable[[], T]) -> "concurrent.futures.Future[T]":
        """
        Run `call` on a worker and give that worker back, without the caller ever holding it.

        Borrowing a worker with `acquire`, running one job and releasing it takes two extra trips
        through the event loop per call; here the worker's own thread moves on to whoever is next
        in line. The queue and its order are the same one `acquire` uses.
        """
        job = FlatJob(call)
        with self._lock:
            if self._closed:
                job.future.set_exception(RuntimeError("The async worker pool is shutting down."))
                return job.future
            if self._idle:
                worker = self._idle.pop()
            elif self._created < self._max_workers:
                self._created += 1
                worker = self._worker_class(self._db, f"{self._name}-{self._created}")
            else:
                self._waiters.append(job)
                return job.future

            job.future.set_running_or_notify_cancel()  # a fresh future: this only marks it as started

        self._start(worker, job)
        return job.future

    def _start(self, worker: ConnectionWorker, job: "FlatJob[t.Any]") -> None:
        """Queue `job` on `worker`, whose future is already marked as running."""
        try:
            worker.submit(functools.partial(self._run, worker, job))
        except BaseException as e:
            with self._lock:
                self._created -= 1
            with contextlib.suppress(Exception):
                worker.shutdown()
            job.future.set_exception(e)

    def _discard_elsewhere(self, worker: ConnectionWorker) -> None:
        """Discard `worker` from a dedicated thread so a worker thread never shuts itself down."""

        def _do_discard() -> None:
            with contextlib.suppress(Exception):
                self.discard(worker)

        threading.Thread(target=_do_discard, name=f"{self._name}-discard", daemon=True).start()

    def _run(self, worker: ConnectionWorker, job: "FlatJob[t.Any]") -> None:
        """On the worker's thread: run the job, pass the worker on, then tell the caller."""
        try:
            result = job.call()
        except _UnsettledConnectionError as e:
            # rollback failed: this connection can't be trusted, so discard it off-thread
            self._discard_elsewhere(worker)
            job.future.set_exception(e.original)
        except BaseException as e:
            # the worker is given back before the caller hears about it, as when the caller released it itself:
            # its next call finds this worker instead of opening another connection.
            self.release(worker)
            job.future.set_exception(e)
        else:
            self.release(worker)
            job.future.set_result(result)

    def acquire(self) -> "concurrent.futures.Future[ConnectionWorker]":
        """Claim a worker, or queue for one if the pool is saturated."""
        future: concurrent.futures.Future[ConnectionWorker] = concurrent.futures.Future()
        with self._lock:
            if self._closed:
                future.set_exception(RuntimeError("The async worker pool is shutting down."))
                return future
            if self._idle:
                worker = self._idle.pop()
            elif self._created < self._max_workers:
                self._created += 1
                worker = self._worker_class(self._db, f"{self._name}-{self._created}")
            else:
                self._waiters.append(future)
                return future

        future.set_result(worker)
        return future

    async def acquire_async(self) -> ConnectionWorker:
        """Await a worker, giving it back if this task is cancelled after it was handed over."""
        future = self.acquire()
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            if not future.cancel() and not future.cancelled():  # pragma: no cover - timing race
                # lost the race: the worker was handed over anyway, so hand it back.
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
        """Give `worker` to a claimant, or start a flat job on it."""
        if isinstance(waiter, FlatJob):
            self._start(worker, waiter)
        else:
            waiter.set_result(worker)

    def release(self, worker: ConnectionWorker) -> None:
        """Give a worker back, straight to the longest-waiting claimant if there is one."""
        close_now = False
        with self._lock:
            if self._closed:
                self._created -= 1
                close_now = True
            else:
                waiter = self._next_waiter()
                if waiter is None:
                    self._idle.append(worker)
                    return

        if close_now:
            # release() may be called from the worker's own thread (in _run), so shut down off-thread
            def _close_later() -> None:
                with contextlib.suppress(Exception):
                    worker.shutdown()

            threading.Thread(target=_close_later, name=f"{self._name}-close", daemon=True).start()
            return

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
            self._created -= 1
            if not self._closed and (waiter := self._next_waiter()):
                self._created += 1
                replacement = self._worker_class(self._db, f"{self._name}-{self._created}")

        if replacement is not None and waiter is not None:
            self._hand_over(replacement, waiter)

        worker.shutdown()

    def shutdown(self) -> None:
        """
        Close every idle worker's connection and stop its thread. Blocking; safe from sync code.

        Held workers are left to their owners (and closed when released); queued waiters are failed.
        All idle workers are tried even if some fail, and the failures are raised together.
        """
        with self._lock:
            self._closed = True
            workers, self._idle = self._idle, []
            self._created -= len(workers)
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
    if binding is None or binding.task is not asyncio.current_task():
        return None

    return binding.session


class AsyncSession:
    """
    A transaction with a worker thread pinned to it. Entered with `async with db.session():`.

    The worker (and connection) is taken on the first statement and given back on
    commit/rollback. Exiting commits, or rolls back if the block raised.
    """

    def __init__(self, db: "TypeDAL") -> None:
        """Create an unentered session for `db`; no worker is claimed yet."""
        self._db = db
        self._worker: ConnectionWorker | None = None
        self._token: contextvars.Token[dict[int, SessionBinding]] | None = None
        self._joined = False

    async def __aenter__(self) -> "AsyncSession":
        """Bind this session to the current task, or join an outer one for the same database."""
        if outer := current_session(self._db):
            # nested `async with db.session()` in one task: one transaction, not two.
            self._joined = True
            return outer

        sessions = dict(ACTIVE_SESSIONS.get({}))
        sessions[id(self._db)] = SessionBinding(self, asyncio.current_task())
        self._token = ACTIVE_SESSIONS.set(sessions)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Settle the transaction (commit, or rollback when the block raised) and unbind."""
        if self._joined:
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

            if self._token is not None:  # pragma: no branch - defensive, exit always follows enter
                ACTIVE_SESSIONS.reset(self._token)
                self._token = None

    async def run_sync[**P, T](self, fn: t.Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """
        Run ordinary *sync* TypeDAL code on this session's worker.

        It shares the session's connection and transaction.
        """
        if (worker := self._worker) is None:
            worker = await self._acquire()
        call = functools.partial(fn, *args, **kwargs) if (args or kwargs) else t.cast(t.Callable[[], T], fn)
        return await worker.run(call)

    async def commit(self) -> None:
        """Commit this transaction and release the worker. A no-op if nothing ran yet."""
        await self._settle(self._db.commit)

    async def rollback(self) -> None:
        """Roll back this transaction and release the worker. A no-op if nothing ran yet."""
        await self._settle(self._db.rollback)

    async def _acquire(self) -> ConnectionWorker:
        if self._worker is None:
            self._worker = await self._db._async_workers.acquire_async()

        return self._worker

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
        worker = self._worker
        if worker is None:
            return

        # the worker is released only once the transaction is actually settled: giving it back
        # while the transaction is still open would hand it to the next borrower mid-write, and
        # clearing `self._worker` first would leave this session unable to try again.
        await worker.run(action)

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
                self._discard_elsewhere(worker)
            else:
                pool.release(worker)

        with contextlib.suppress(RuntimeError):  # the worker may already have been shut down
            worker.submit(rollback_and_release)

    def _discard_worker(self) -> None:
        worker, self._worker = self._worker, None
        if worker is None:  # pragma: no cover - only reached from a failed settle, which held one
            return

        self._discard_elsewhere(worker)

    def _discard_elsewhere(self, worker: ConnectionWorker) -> None:
        """
        Discard `worker` from a dedicated thread, since `discard` blocks on the worker's own thread.

        Runs without waiting; failures are swallowed, as callers are already carrying an error.
        """
        threading.Thread(
            target=self._discard_quietly,
            args=(worker,),
            name="typedal-async-discard",
            daemon=True,
        ).start()

    def _discard_quietly(self, worker: ConnectionWorker) -> None:
        with contextlib.suppress(Exception):
            self._db._async_workers.discard(worker)


async def run_async[**P, T](db: "TypeDAL", fn: t.Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """
    Run a sync callable on a worker thread: the primitive every `*_async` method is built on.

    Inside a session it joins that session's worker and transaction. Outside one it borrows a
    worker and commits before returning, so the write isn't silently lost to the next borrower.
    """
    call = functools.partial(fn, *args, **kwargs) if (args or kwargs) else t.cast(t.Callable[[], T], fn)

    if session := current_session(db):
        return await session.run_sync(call)

    return await asyncio.wrap_future(db._async_workers.submit(functools.partial(run_and_commit, db, call)))


async def run_read_async[**P, T](db: "TypeDAL", fn: t.Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """
    `run_async` for a call that only sends SELECTs and runs no application code besides building its query.

    With read workers configured (and outside a session) it runs on one of those. Should the database refuse a
    statement there because it would write after all (a function with side effects, `FOR UPDATE`), nothing has
    happened yet and the call is made again the ordinary way. Callers decide what qualifies: see
    `QueryBuilder._only_reads`.
    """
    readers = db._async_readers
    if readers is None or current_session(db):
        return await run_async(db, fn, *args, **kwargs)

    call = functools.partial(fn, *args, **kwargs) if (args or kwargs) else t.cast(t.Callable[[], T], fn)
    try:
        return await asyncio.wrap_future(readers.submit(functools.partial(run_read_only, db, call)))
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
    """Internal marker telling `ConnectionWorkerPool._run` that rollback failed and the worker must be discarded."""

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
