"""Opt-in read workers use autocommit connections for plain SELECTs only. The database enforces read-only access."""

import asyncio
import threading
import time
import typing as t
from pathlib import Path

import psycopg2
import pytest
import pytest_asyncio
from pydal import Field
from pydal.connection import ConnectionPool
from pydal.helpers.classes import ExecutionHandler

from src.typedal import TypeDAL, TypedTable, relationship
from src.typedal.asynchronous import READ_ONLY_REFUSED, make_read_only, make_read_write, run_read_async

from .compat_support import drop_all, make_db

READER = "typedal-async-read"
WORKER = "typedal-async-"


class ReadOwner(TypedTable):
    name: str
    pets = relationship(list["ReadPet"], lambda self, other: other.owner == self.id, join="left")


class ReadPet(TypedTable):
    owner: ReadOwner
    name: str


class NoisyMixin:
    def __setattr__(self, key: str, value: t.Any) -> None:
        super().__setattr__(key, value)


class ReadCustom(TypedTable, NoisyMixin):
    name: str


@pytest_asyncio.fixture
async def rdb(dal_psql_uri: str, tmp_path: Path) -> t.AsyncIterator[t.Any]:
    db = make_db(dal_psql_uri, tmp_path, async_read_workers=2, async_workers=2, enable_typedal_caching=False)
    db.define(ReadOwner)
    db.define(ReadPet)
    db.define(ReadCustom)
    for index in range(3):
        owner = ReadOwner.insert(name=f"owner {index}")
        ReadPet.insert(owner=owner, name=f"pet {index}")
    ReadCustom.insert(name="custom")
    db.commit()
    try:
        yield db
    finally:
        await db.close_async()
        drop_all(db)


@pytest.fixture
def threads(rdb: t.Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record the thread name and SQL for every statement sent from this point on."""
    seen: list[tuple[str, str]] = []
    execute = type(rdb._adapter).execute

    def spy(self: t.Any, *a: t.Any, **k: t.Any) -> t.Any:
        seen.append((threading.current_thread().name, a[0]))
        return execute(self, *a, **k)

    monkeypatch.setattr(type(rdb._adapter), "execute", spy)
    return seen


def on_readers(threads: list[tuple[str, str]]) -> bool:
    return bool(threads) and all(name.startswith(READER) for name, _ in threads)


def on_workers(threads: list[tuple[str, str]]) -> bool:
    return bool(threads) and all(name.startswith(WORKER) and not name.startswith(READER) for name, _ in threads)


# --- off unless asked for, and only where it can work ----------------------------------------------------------------


def test_read_workers_are_off_by_default(dal_psql_uri: str, tmp_path: Path) -> None:
    db = make_db(dal_psql_uri, tmp_path, enable_typedal_caching=False)
    try:
        assert db._config.async_read_workers == 0
        assert db._async_readers is None
    finally:
        db.close()


def test_read_workers_are_ignored_on_sqlite(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'readers.db'}", tmp_path, async_read_workers=3)
    try:
        assert db._config.async_read_workers == 3
        assert db._async_readers is None
    finally:
        db.close()


# --- what runs where ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plain_reads_run_on_read_workers(rdb: t.Any, threads: list[tuple[str, str]]) -> None:
    builder = ReadOwner.where(ReadOwner.id > 0).orderby(ReadOwner.id)

    rows = await builder.collect_async()
    assert [row.name for row in rows] == ["owner 0", "owner 1", "owner 2"]
    assert (await builder.first_async()).name == "owner 0"  # type: ignore[union-attr]
    assert await builder.count_async() == 3
    assert await builder.exists_async() is True
    assert len(await builder.execute_async()) == 3
    assert [len(chunk) async for chunk in builder.chunk_async(2)] == [2, 1]
    joined = await ReadOwner.join("pets").orderby(ReadOwner.id).collect_async()
    assert [pet.name for pet in joined.first().pets] == ["pet 0"]  # type: ignore[union-attr]

    assert on_readers(threads)
    assert not any(sql.upper().startswith(("BEGIN", "COMMIT")) for _, sql in threads)


@pytest.mark.asyncio
async def test_writes_and_everything_else_run_on_ordinary_workers(rdb: t.Any, threads: list[tuple[str, str]]) -> None:
    created = await ReadOwner.insert_async(name="new")
    await ReadOwner.where(id=created.id).update_async(name="renamed")
    page = await ReadOwner.where(ReadOwner.id > 0).paginate_async(limit=2)
    assert page.pagination["total_items"] == 4
    await ReadOwner.where(id=created.id).delete_async()
    assert on_workers(threads)

    threads.clear()
    # the delete commits before the read worker checks for the row
    assert await ReadOwner.where(id=created.id).count_async() == 0
    assert on_readers(threads)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["init", "after_collect", "before_collect", "execute hooks", "model", "handler", "session", "for_update"]
)
async def test_anything_that_may_run_application_code_goes_the_ordinary_way(
    rdb: t.Any, threads: list[tuple[str, str]], case: str
) -> None:
    builder = ReadOwner.where(ReadOwner.id > 0)
    seen: list[t.Any] = []

    if case == "init":
        await builder.collect_async(_init=lambda instance, row: seen.append(instance))
    elif case == "after_collect":
        rdb._after_collect.append(lambda *a: seen.append(a))
        await builder.collect_async()
    elif case == "before_collect":
        rdb._before_collect.append(lambda *a: seen.append(a))
        await builder.first_async()
    elif case == "execute hooks":
        rdb._after_execute.append(lambda *a: seen.append(a))
        await builder.execute_async()
    elif case == "model":
        await ReadCustom.where(ReadCustom.id > 0).collect_async()
    elif case == "handler":

        class Counting(ExecutionHandler):
            def before_execute(self, command: str) -> None:
                seen.append(command)

        rdb._adapter.execution_handlers.append(Counting)
        try:
            await builder.collect_async()
        finally:
            rdb._adapter.execution_handlers.remove(Counting)
    elif case == "session":
        async with rdb.session():
            await builder.collect_async()
    else:
        await builder.select(for_update=True).collect_async()

    assert on_workers(threads)


@pytest.mark.asyncio
async def test_a_cached_collect_goes_the_ordinary_way(dal_psql_uri: str, tmp_path: Path) -> None:
    db = make_db(dal_psql_uri, tmp_path, async_read_workers=1, enable_typedal_caching=True)
    db.define(ReadOwner)
    ReadOwner.insert(name="cached")
    db.commit()
    try:
        assert ReadOwner.where(ReadOwner.id > 0)._only_reads()
        assert not ReadOwner.where(ReadOwner.id > 0).cache()._only_reads()
        rows = await ReadOwner.where(ReadOwner.id > 0).cache().collect_async()
        assert [row.name for row in rows] == ["cached"]
    finally:
        await db.close_async()
        drop_all(db)


# --- integrity --------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_read_worker_leaves_no_transaction_open(rdb: t.Any, dal_psql_uri: str) -> None:
    await ReadOwner.where(ReadOwner.id > 0).collect_async()

    def state() -> tuple[bool, t.Any, int]:
        connection = rdb._adapter.connection
        return connection.autocommit, connection.readonly, connection.get_backend_pid()

    autocommit, readonly, pid = await asyncio.wrap_future(rdb._async_readers.submit(state))
    assert (autocommit, readonly) == (True, True)

    other = psycopg2.connect(dal_psql_uri.replace("postgres://", "postgresql://"))
    try:
        other.autocommit = True
        cursor = other.cursor()
        cursor.execute("select state from pg_stat_activity where pid = %s", (pid,))
        assert cursor.fetchone() == ("idle",)
        cursor.execute("set lock_timeout = '2s'")
        cursor.execute("alter table read_owner add column extra integer")  # would wait on an open transaction
        cursor.execute("alter table read_owner drop column extra")
    finally:
        other.close()


@pytest.mark.asyncio
async def test_the_database_refuses_writes_on_a_read_worker(rdb: t.Any) -> None:
    def write() -> None:
        rdb.executesql("insert into read_owner(name) values ('sneaky')")

    with pytest.raises(psycopg2.Error) as refused:
        await asyncio.wrap_future(rdb._async_readers.submit(lambda: _as_reader(rdb, write)))
    assert refused.value.pgcode == READ_ONLY_REFUSED
    assert await ReadOwner.where(name="sneaky").count_async() == 0


def _as_reader(db: t.Any, call: t.Callable[[], t.Any]) -> t.Any:
    from src.typedal.asynchronous import run_read_only

    return run_read_only(db, call)


@pytest.mark.asyncio
async def test_a_refused_statement_is_run_again_the_ordinary_way(rdb: t.Any, threads: list[tuple[str, str]]) -> None:
    rdb.executesql("create sequence read_counter")
    rdb.commit()
    threads.clear()
    try:
        # this SELECT writes via nextval, which a read-only session rejects
        builder = ReadOwner.where(rdb.sql_expression("nextval('read_counter') > 0", output_type="boolean"))
        rows = await builder.collect_async()
        assert len(rows) == 3

        selects = [(name, sql) for name, sql in threads if "nextval" in sql]
        # the read worker rejects the statement, then a regular worker runs it
        assert [name.startswith(READER) for name, _ in selects] == [True, False]
        assert selects[0][1] == selects[1][1]
        # the rejected statement changed nothing. The successful statement advanced the sequence once per row.
        assert await rdb.executesql_async("select last_value from read_counter") == [(3,)]
    finally:
        rdb.executesql("drop sequence read_counter")
        rdb.commit()


@pytest.mark.asyncio
async def test_other_errors_are_raised_without_a_second_attempt(rdb: t.Any, threads: list[tuple[str, str]]) -> None:
    builder = ReadOwner.where(rdb.sql_expression("1 / (read_owner.id - read_owner.id) > 0", output_type="boolean"))
    with pytest.raises(psycopg2.Error) as failed:
        await builder.collect_async()
    assert failed.value.pgcode == "22012"  # division_by_zero
    # besides statements that set up a new connection
    assert len([sql for _, sql in threads if "read_owner" in sql]) == 1
    assert on_readers(threads)

    threads.clear()
    # the read worker still handles queries after the error
    assert await ReadOwner.where(ReadOwner.id > 0).count_async() == 3
    assert on_readers(threads)


@pytest.mark.asyncio
async def test_run_read_async_without_readers_is_run_async(dal_psql_uri: str, tmp_path: Path) -> None:
    db = make_db(dal_psql_uri, tmp_path, enable_typedal_caching=False)
    try:
        name = await run_read_async(db, lambda: threading.current_thread().name)
        assert name.startswith(WORKER) and not name.startswith(READER)
    finally:
        await db.close_async()
        db.close()


@pytest.mark.asyncio
async def test_closing_gives_pydal_back_an_ordinary_connection(dal_psql_uri: str, tmp_path: Path) -> None:
    db = make_db(dal_psql_uri, tmp_path, async_read_workers=1, pool_size=5, enable_typedal_caching=False)
    db.define(ReadOwner)
    db.commit()
    try:
        await ReadOwner.where(ReadOwner.id > 0).collect_async()
        pid = await asyncio.wrap_future(db._async_readers.submit(lambda: db._adapter.connection.get_backend_pid()))
        await db.close_async()

        recycled = [c for c in ConnectionPool.POOLS.get(db._adapter.uri, []) if c.get_backend_pid() == pid]
        assert len(recycled) == 1  # pydal pooled the connection as it does for other workers
        connection = recycled[0]
        assert connection.autocommit is False and connection.readonly is None
        cursor = connection.cursor()
        cursor.execute("show default_transaction_read_only")
        assert cursor.fetchone() == ("off",)
        cursor.execute("insert into read_owner(name) values ('rolled back')")
        connection.rollback()
        cursor.execute("select count(*) from read_owner where name = 'rolled back'")
        assert cursor.fetchone() == (0,)
        connection.rollback()
    finally:
        drop_all(db)


def test_make_read_only_and_back(dal_psql_uri: str) -> None:
    connection = psycopg2.connect(dal_psql_uri.replace("postgres://", "postgresql://"))
    try:
        make_read_write(connection)  # nothing to undo on a fresh connection
        assert connection.autocommit is False and connection.readonly is None

        make_read_only(connection)
        assert connection.autocommit is True and connection.readonly is True
        cursor = connection.cursor()
        with pytest.raises(psycopg2.Error) as refused:
            cursor.execute("create temp table nope(i integer)")
        assert refused.value.pgcode == READ_ONLY_REFUSED

        make_read_write(connection)
        assert connection.autocommit is False and connection.readonly is None
        cursor.execute("create temp table fine(i integer)")
        connection.rollback()
    finally:
        connection.close()


def test_make_read_only_preserves_initial_session_settings(dal_psql_uri: str) -> None:
    connection = psycopg2.connect(dal_psql_uri.replace("postgres://", "postgresql://"))
    try:
        cursor = connection.cursor()
        cursor.execute("SET TimeZone TO 'UTC'")
        cursor.execute("SET application_name TO 'typedal_reader_test'")
        # Simulates pydal's after_connection_hook leaving an implicit transaction open
        make_read_only(connection)
        cursor.execute("SHOW application_name")
        assert cursor.fetchone() == ("typedal_reader_test",)
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_only_reads_skips_custom_to_processor_and_filter_out(dal_psql_uri: str, tmp_path: Path) -> None:
    db = make_db(dal_psql_uri, tmp_path, async_read_workers=1, enable_typedal_caching=False)
    db.define(ReadOwner)
    db.commit()
    try:
        from typedal.rows import TypedRows

        class CustomRows(TypedRows[ReadOwner]):
            pass

        builder = ReadOwner.where(ReadOwner.id > 0)
        assert builder._only_reads() is True
        assert builder._only_reads(to=CustomRows) is False
        assert builder.select(processor=lambda rows, *_: rows)._only_reads() is False

        ReadOwner._table.name.filter_out = lambda v: v
        try:
            assert builder._only_reads() is False
        finally:
            ReadOwner._table.name.filter_out = None
    finally:
        await db.close_async()
        drop_all(db)


def test_pool_shutdown_closes_in_flight_workers_on_release(dal_psql_uri: str, tmp_path: Path) -> None:
    db = make_db(dal_psql_uri, tmp_path, async_read_workers=1, enable_typedal_caching=False)
    pool = db._async_workers
    started = threading.Event()
    proceed = threading.Event()
    try:
        def slow_job() -> str:
            started.set()
            proceed.wait(timeout=5)
            return "ok"

        fut = pool.submit(slow_job)
        assert started.wait(timeout=5)
        pool.shutdown()
        assert pool._created == 1  # shutdown lets the running job finish

        proceed.set()
        assert fut.result(timeout=5) == "ok"
        deadline = time.monotonic() + 5
        while pool._created and time.monotonic() < deadline:
            time.sleep(0.01)
        assert pool._idle == []
        assert pool._created == 0

        # the pool still accepts jobs and creates a new worker for this one
        assert pool.submit(lambda: "again").result(timeout=5) == "again"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_read_workers_recover_from_a_dropped_connection(rdb: t.Any) -> None:
    async def reader_pid() -> int:
        return (await run_read_async(rdb, rdb.executesql, "SELECT pg_backend_pid()"))[0][0]

    pid = await reader_pid()
    rdb.executesql(f"SELECT pg_terminate_backend({pid})")
    rdb.commit()

    with pytest.raises(psycopg2.Error):
        await ReadOwner.count_async()
    # the pool discards the disconnected worker, so later reads succeed
    assert [await ReadOwner.count_async() for _ in range(4)] == [3] * 4
    assert await reader_pid() != pid


def test_only_reads_skips_a_joined_pydal_table_with_filter_out(dal_psql_uri: str, tmp_path: Path) -> None:
    db = make_db(dal_psql_uri, tmp_path, async_read_workers=1, enable_typedal_caching=False)
    try:
        db.define(ReadOwner)
        plain = db.define_table("read_plain", Field("owner", "integer"))
        ReadOwner._relationships["plain"] = relationship("read_plain", lambda a, b: b.owner == a.id, join="left")
        assert ReadOwner.join("plain")._only_reads() is True
        plain.owner.filter_out = lambda value: value
        assert ReadOwner.join("plain")._only_reads() is False
    finally:
        ReadOwner._relationships.pop("plain", None)
        drop_all(db)


def test_a_read_worker_that_never_connected_shuts_down(dal_psql_uri: str, tmp_path: Path) -> None:
    db = make_db(dal_psql_uri, tmp_path, async_read_workers=1, enable_typedal_caching=False)
    try:
        assert db._async_readers.submit(lambda: "no database needed").result(timeout=5) == "no database needed"
    finally:
        db.close()
    assert db._async_readers._created == 0


@pytest.mark.parametrize("kind", ["virtual", "method", "old style"])
def test_only_reads_skips_tables_with_virtual_fields(dal_psql_uri: str, tmp_path: Path, kind: str) -> None:
    """Virtual fields run application code during a select. Retrying a rejected statement would run that code twice."""
    db = make_db(dal_psql_uri, tmp_path, async_read_workers=1, enable_typedal_caching=False)
    try:
        db.define(ReadOwner)
        table = db.read_owner
        assert ReadOwner.where(ReadOwner.id > 0)._only_reads() is True
        if kind == "virtual":
            table.shout = Field.Virtual("shout", lambda row: row.read_owner.name.upper())
        elif kind == "method":
            table.shout = Field.Method("shout", lambda row: row.read_owner.name.upper())
        else:
            table.virtualfields.append(object())
        assert ReadOwner.where(ReadOwner.id > 0)._only_reads() is False
    finally:
        drop_all(db)
