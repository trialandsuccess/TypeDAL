import asyncio
import contextlib
import functools
import threading
import typing as t
from pathlib import Path

import pytest
import pytest_asyncio

from src.typedal import TypeDAL, TypedTable

TIMEOUT = 20


class SharedNote(TypedTable):
    text: str


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def db(request: pytest.FixtureRequest, tmp_path: Path) -> t.AsyncIterator[TypeDAL]:
    uri = "sqlite://shared.db" if request.param == "sqlite" else request.getfixturevalue("dal_psql_uri")
    db = TypeDAL(uri, folder=str(tmp_path), enable_typedal_caching=False, async_workers=1)
    db.define(SharedNote)
    db.commit()
    yield db
    await db.close_async()
    db.rollback()
    SharedNote.drop()
    db.commit()
    db.close()


@pytest.fixture
def gate() -> t.Iterator[threading.Event]:
    gate = threading.Event()
    yield gate
    gate.set()


async def saved(db: TypeDAL) -> list[str]:
    assert len(db._async_workers._idle) == db._async_workers._created
    return sorted(await SharedNote.select(SharedNote.text).column_async(SharedNote.text))


async def let_others_run() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def start[T](call: t.Coroutine[t.Any, t.Any, T]) -> asyncio.Task[T]:
    task = asyncio.create_task(call)
    await let_others_run()
    return task


async def write_and_undo(db: TypeDAL) -> None:
    async with db.session() as session:
        await session.run_sync(SharedNote.insert, text="undone")
        await session.rollback()


async def cancel_twice(task: asyncio.Task[t.Any]) -> None:
    for _ in range(2):
        task.cancel()
        await let_others_run()
    with pytest.raises(asyncio.CancelledError):
        await task


async def hold_open(session: t.Any, *texts: str) -> None:
    async with session:
        for text in texts:
            await session.run_sync(SharedNote.insert, text=text)
        await asyncio.Event().wait()


@pytest.mark.asyncio
@pytest.mark.parametrize(("settle", "kept"), [("commit", ["first", "helper"]), ("rollback", ["helper"])])
async def test_a_write_during_a_settle_starts_a_new_transaction(
    db: TypeDAL, gate: threading.Event, settle: str, kept: list[str]
) -> None:
    async with asyncio.timeout(TIMEOUT), db.session() as session:
        await session.run_sync(SharedNote.insert, text="first")
        busy = await start(session.run_sync(gate.wait))
        settling = await start(getattr(session, settle)())
        other = await start(write_and_undo(db))
        helper = await start(session.run_sync(SharedNote.insert, text="helper"))
        gate.set()
        await asyncio.gather(busy, settling, helper, other)

    assert await saved(db) == kept


@pytest.mark.asyncio
async def test_a_write_while_the_session_ends_is_refused(db: TypeDAL, gate: threading.Event) -> None:
    session = db.session()

    async def write_late() -> None:
        await let_others_run()
        other = await start(write_and_undo(db))
        helper = await start(session.run_sync(SharedNote.insert, text="helper"))
        gate.set()
        with pytest.raises(RuntimeError, match="not open"):
            await helper
        await other

    async with asyncio.timeout(TIMEOUT):
        async with session:
            await session.run_sync(SharedNote.insert, text="mine")
            busy = await start(session.run_sync(gate.wait))
            late = asyncio.create_task(write_late())
        await asyncio.gather(busy, late)

    assert await saved(db) == ["mine"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_tasks_can_share_one_transaction(db: TypeDAL, gate: threading.Event, fails: bool) -> None:
    db._async_workers._max_workers = 2
    texts = ["a", "b", "c", "d"]

    async with asyncio.timeout(TIMEOUT):
        busy = [await start(db.run_sync(gate.wait)) for _ in range(2)]
        asyncio.get_running_loop().call_later(0.05, gate.set)
        with pytest.raises(ZeroDivisionError) if fails else contextlib.nullcontext():
            async with db.session() as session:
                await asyncio.gather(*(session.run_sync(SharedNote.insert, text=text) for text in texts))
                assert await session.run_sync(SharedNote.count) == len(texts)
                if fails:
                    raise ZeroDivisionError
        await asyncio.gather(*busy)

    assert await saved(db) == ([] if fails else texts)


@pytest.mark.asyncio
async def test_a_session_works_only_while_it_is_open(db: TypeDAL) -> None:
    session = db.session()
    write = functools.partial(session.run_sync, SharedNote.insert, text="never")

    with pytest.raises(RuntimeError, match="not open"):
        await write()
    async with session:
        await session.run_sync(SharedNote.insert, text="mine")
    with pytest.raises(RuntimeError, match="not open"):
        await write()
    await session.commit()
    await session.rollback()

    assert await saved(db) == ["mine"]


@pytest.mark.asyncio
async def test_a_waiting_write_does_not_reach_a_later_use_of_the_session(db: TypeDAL, gate: threading.Event) -> None:
    session = db.session()

    async with asyncio.timeout(TIMEOUT):
        owner = await start(hold_open(session))
        busy = await start(session.run_sync(gate.wait))
        waiting = await start(session.run_sync(SharedNote.insert, text="late"))
        await cancel_twice(owner)

        async with session:
            later = await start(session.run_sync(SharedNote.insert, text="later"))
            gate.set()
            await busy
            with pytest.raises(RuntimeError, match="not open"):
                await waiting
            await later

    assert await saved(db) == ["later"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["commit", "rollback"])
async def test_a_waiting_settle_does_not_reach_a_later_use_of_the_session(
    db: TypeDAL, gate: threading.Event, action: str
) -> None:
    db._async_workers._max_workers = 2
    session = db.session()

    async with asyncio.timeout(TIMEOUT):
        owner = await start(hold_open(session))
        busy = await start(session.run_sync(gate.wait))
        waiting = await start(getattr(session, action)())
        await cancel_twice(owner)

        async with session:
            await session.run_sync(SharedNote.insert, text="later")
            gate.set()
            await asyncio.gather(busy, waiting)
            assert await session.run_sync(SharedNote.count) == 1
            await session.rollback()

        while len(db._async_workers._idle) != db._async_workers._created:
            await asyncio.sleep(0.01)

    assert await saved(db) == []


@pytest.mark.asyncio
async def test_a_cancelled_session_does_not_wait_for_a_free_worker(db: TypeDAL) -> None:
    session = db.session()

    async with asyncio.timeout(TIMEOUT):
        async with db.session() as other:
            await other.run_sync(SharedNote.insert, text="other")
            owner = await start(hold_open(session))
            helper = await start(session.run_sync(SharedNote.insert, text="helper"))
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
        with pytest.raises(RuntimeError, match="not open"):
            await helper

    assert await saved(db) == ["other"]


@pytest.mark.asyncio
async def test_a_session_is_refused_on_another_event_loop(db: TypeDAL) -> None:
    async with asyncio.timeout(TIMEOUT), db.session() as session:
        await session.run_sync(SharedNote.insert, text="mine")
        for call in (functools.partial(session.run_sync, SharedNote.count), session.commit, session.rollback):
            with pytest.raises(RuntimeError, match="another event loop"):
                await asyncio.to_thread(lambda call=call: asyncio.run(call()))

    assert await saved(db) == ["mine"]


@pytest.mark.asyncio
async def test_a_commit_that_outlives_the_session_releases_the_worker_once(db: TypeDAL, gate: threading.Event) -> None:
    session = db.session()

    async with asyncio.timeout(TIMEOUT):
        owner = await start(hold_open(session, "kept"))
        while session._worker is None or session._turn.locked():
            await asyncio.sleep(0.01)
        committing = await start(session._settle(lambda: (gate.wait(), db.commit())))
        await cancel_twice(owner)
        gate.set()
        await committing
        await write_and_undo(db)

    assert await saved(db) == ["kept"]
