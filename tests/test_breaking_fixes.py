"""Tests for fixes that existing code can notice."""

import asyncio
import contextlib
import contextvars
import os
import sqlite3
import subprocess
import sys
import threading
import time
import typing as t
from collections.abc import Iterator
from pathlib import Path

import pytest
from edwh_migrate import Config as MigrateConfig

from src.typedal import TypeDAL, TypedTable, relationship
from src.typedal.asynchronous import current_session
from src.typedal.cli import _as_environment
from src.typedal.config import TypeDALConfig


class BreakDoc(TypedTable):
    owner: int
    status: str
    notes = relationship(list["BreakNote"], lambda doc, note: note.doc == doc.id, join="left")


class BreakNote(TypedTable):
    doc: BreakDoc
    text: str


@pytest.fixture
def docs(dal_sql: TypeDAL) -> Iterator[None]:
    dal_sql.define(BreakDoc)
    dal_sql.define(BreakNote)
    for owner, status in ((1, "draft"), (2, "public"), (2, "draft"), (1, "final")):
        BreakDoc.insert(owner=owner, status=status)
        BreakNote.insert(doc=1, text=status)
    dal_sql.commit()
    yield
    dal_sql.rollback()
    BreakNote.drop()
    BreakDoc.drop()
    dal_sql.commit()


def ids(rows: t.Any) -> list[int]:
    return sorted(row.id for row in rows)


# --- where() ---


def test_where_lambda_results(docs: None) -> None:
    everything = [1, 2, 3, 4]
    assert ids(BreakDoc.where(lambda doc: None).collect()) == everything
    assert ids(BreakDoc.where(lambda doc: True).collect()) == everything
    assert ids(BreakDoc.where(lambda doc: False).collect()) == []
    assert BreakDoc.where(owner=1).where(lambda doc: False and doc.owner == 1).count() == 0
    # the arguments of one where() are alternatives
    assert ids(BreakDoc.where(lambda doc: False, lambda doc: doc.owner == 1).collect()) == [1, 4]
    assert ids(BreakDoc.where(lambda doc: None, lambda doc: doc.owner == 1).collect()) == [1, 4]
    # also applies to a callable that takes a joined table and runs later
    joined = BreakDoc.join("notes")
    assert joined.where(lambda doc, notes: False).count() == 0
    assert ids(joined.where(lambda doc, notes: notes.text == "draft").collect()) == [1]

    # a False condition also prevents writes
    assert BreakDoc.where(lambda doc: False).delete() == BreakDoc.where(lambda doc: False).update(owner=3) == []
    assert BreakDoc.count() == 4


@pytest.mark.parametrize("value", ["", 0, [], {}, "id > 1", 1], ids=repr)
def test_where_lambda_refuses_other_results(docs: None, value: t.Any) -> None:
    with pytest.raises(ValueError, match="Return None for no condition"):
        BreakDoc.where(lambda doc: value and value)
    with pytest.raises(ValueError, match="Return None for no condition"):
        BreakDoc.join("notes").where(lambda doc, notes: value).collect()


def test_raw_conditions_are_kept_together(docs: None) -> None:
    db = BreakDoc._db
    raw = db.sql_expression("status = %s OR status = %s", "draft", "public", output_type="boolean")
    for builder in (
        BreakDoc.where(owner=1).where(raw),
        BreakDoc.where(raw).where(owner=1),
        BreakDoc.where(owner=1).where(lambda doc: raw),
        BreakDoc.where((BreakDoc.owner == 1) & raw),
        BreakDoc.where(raw & (BreakDoc.owner == 1)),
    ):
        assert ids(builder.collect()) == [1]
        assert builder.count() == 1
    assert ids(db((BreakDoc.owner == 1) & raw).select(BreakDoc.ALL)) == [1]
    assert ids(BreakDoc.where(raw).collect()) == [1, 2, 3]
    # | combines expressions with a comma for ORDER BY
    assert ids(BreakDoc.where(raw, BreakDoc.owner == 1).collect()) == [1, 2, 3, 4]
    assert ids(BreakDoc.where(lambda doc: raw, {"owner": 1}).collect()) == [1, 2, 3, 4]

    assert BreakDoc.where(owner=1).where(raw).update(status="draft") == [1]
    assert BreakDoc.where(owner=1).where(raw).delete() == [1]
    assert ids(BreakDoc.collect()) == [2, 3, 4]


@pytest.mark.parametrize("method", ["left", "inner"])
def test_raw_join_conditions_are_kept_together(docs: None, method: t.Any) -> None:
    raw = BreakDoc._db.sql_expression("1 = 0 OR 1 = 1", output_type="boolean")
    builder = BreakDoc.join("notes", method=method, condition_and=lambda doc, note: raw)
    notes = {row.id: len(row.notes) for row in builder.collect()}
    assert notes == ({1: 4, 2: 0, 3: 0, 4: 0} if method == "left" else {1: 4})


# --- limited writes ---


def test_writes_respect_the_limit(docs: None) -> None:
    newest = BreakDoc.where(BreakDoc.id > 0).select(limitby=(0, 2), orderby=~BreakDoc.id)
    assert ids(newest.collect()) == [3, 4]
    assert sorted(newest.update(owner=9)) == [3, 4]
    assert ids(BreakDoc.where(owner=9).collect()) == [3, 4]
    assert "3" in newest._delete() and "3" in newest._update(owner=8)

    assert BreakDoc.where(owner=9).select(limitby=(1, 5)).delete() == [4]
    assert BreakDoc.where(owner=9).select(limitby=(5, 9)).delete() == []
    batches = []
    while deleted := BreakDoc.where(BreakDoc.id > 0).select(limitby=(0, 2)).delete():
        batches.append(sorted(deleted))
    assert batches == [[1, 2], [3]]


def test_limited_writes_follow_the_joins(docs: None) -> None:
    note = BreakDoc._db.break_note
    note.insert(doc=3, text="z")
    BreakDoc._db.commit()
    # only documents 1 and 3 have notes, and document 3 has the last note
    for builder, expected in (
        (BreakDoc.join("notes", method="inner").select(limitby=(0, 1), orderby=~BreakDoc.id), [3]),
        (BreakDoc.join("notes").select(limitby=(0, 2), orderby=~BreakDoc.id), [3, 4]),
        (BreakDoc.join("notes", method="inner").select(limitby=(0, 1), orderby=~note.text), [3]),
        (BreakDoc.select(limitby=(0, 1), join=note.on(note.doc == BreakDoc.id), orderby=~BreakDoc.id), [3]),
    ):
        assert ids(builder.collect()) == expected
        assert sorted(builder.update(owner=5)) == expected
        assert ids(BreakDoc.where(owner=5).collect()) == expected
        BreakDoc._db.rollback()


def test_writes_refuse_grouped_builders(docs: None) -> None:
    grouped = BreakDoc.select(groupby=BreakDoc.owner, having=BreakDoc.id.count() > 1)
    for write in (grouped.delete, grouped._delete, lambda: grouped.update(owner=1)):
        with pytest.raises(ValueError, match="can't be combined with groupby and having"):
            write()
    assert BreakDoc.count() == 4


# --- a column called key ---


def test_a_column_called_key(dal_sqlite: TypeDAL) -> None:
    @dal_sqlite.define()
    class KeySetting(TypedTable):
        key: str
        value: str

    KeySetting.insert(key="2024", value="a")
    KeySetting.insert(key="theme", value="dark")
    KeySetting.insert(key="1", value="b")

    assert KeySetting(key="1").id == 3
    assert KeySetting(key="1", value="b").id == 3
    assert KeySetting(key="1", value="x") is None
    assert KeySetting(key="theme").value == "dark"
    assert KeySetting(1).key == "2024"
    KeySetting.insert(key="twice", value="x")
    KeySetting.insert(key="twice", value="y")
    assert KeySetting(key="twice", _orderby=~KeySetting.id).value == "y"
    KeySetting.where(key="twice").delete()

    # without a key column, key still refers to the id
    @dal_sqlite.define()
    class NoKey(TypedTable):
        name: str

    NoKey.insert(name="a")
    assert NoKey(key=1).name == "a"
    assert NoKey.update_or_insert({"key": 1}, name="b").id == 1

    assert KeySetting.update_or_insert({"key": "1"}, value="c").id == 3
    assert KeySetting.update_or_insert({"key": "theme"}, value="light").id == 2
    assert KeySetting.update_or_insert(key="2024", value="a").id == 1
    assert KeySetting.update_or_insert({"key": "new"}, key="new", value="n").key == "new"
    assert KeySetting.validate_and_update({"key": "1"}, value="d")[0].id == 3
    assert [(row.key, row.value) for row in KeySetting.orderby(KeySetting.id)] == [
        ("2024", "a"),
        ("theme", "light"),
        ("1", "d"),
        ("new", "n"),
    ]


# --- several databases ---


class SharedView(TypedTable):
    n: int


@pytest.fixture
def two_dbs(tmp_path: Path) -> Iterator[tuple[TypeDAL, TypeDAL]]:
    made = []
    for name in ("one", "two"):
        folder = tmp_path / name
        made.append(TypeDAL(f"sqlite://{name}.db", folder=str(folder), enable_typedal_caching=False))
    yield made[0], made[1]
    SharedView.unbind()
    for db in made:
        db.close()


class One:
    class DbItem(TypedTable):
        n: int


class Two:
    """A model with the same table name, for another database."""

    class DbItem(TypedTable):
        n: int


def add_item(db: TypeDAL, model: type[t.Any], n: int, **options: t.Any) -> None:
    db.define(model, **options)
    model.insert(n=n)
    db.commit()


def stored(db: TypeDAL) -> list[int]:
    db.rollback()  # discard uncommitted changes before reading
    return [n for (n,) in db.executesql("SELECT n FROM db_item")]


def test_defining_a_model_again_leaves_the_first_database_alone(two_dbs: tuple[TypeDAL, TypeDAL]) -> None:
    first, second = two_dbs
    item = One.DbItem
    add_item(first, item, 1, singular="Thing")
    row = item(1)
    second.define(item)
    assert item._db is second and first.db_item._db is first

    first.db_item.insert(n=2)
    row.update_record(n=3)
    first.commit()
    asyncio.run(row.update_record_async(n=4))
    assert stored(first) == [4, 2] and stored(second) == []

    # labels are still shared with the table
    item._singular = "Label"
    assert second.db_item._singular == "Label" and first.db_item._singular == "Thing"

    item.unbind()
    assert first.db_item._db is first and second.db_item._db is second


def test_a_collect_into_target_follows_its_database(two_dbs: tuple[TypeDAL, TypeDAL]) -> None:
    first, second = two_dbs
    one, two = One.DbItem, Two.DbItem
    add_item(first, one, 1)
    add_item(second, two, 2)

    from_one = one.where(id=1).collect_into(SharedView).first()
    assert SharedView._db is first
    from_two = two.where(id=1).collect_into(SharedView).first()
    assert SharedView._db is second and [row.n for row in SharedView.collect()] == [2]

    for db, row, n in ((first, from_one, 10), (second, from_two, 20)):
        assert asyncio.run(row.update_record_async(n=n)).n == n
        assert stored(db) == [n]
    assert asyncio.run(from_one.delete_record_async()) == 1
    assert stored(first) == [] and stored(second) == [20]

    # each model keeps its own table, and collect_into() rejects targets from another database
    assert one._db is first and two._db is second
    with pytest.raises(ValueError, match="of another database"):
        one.collect_into(two)


def test_a_collect_into_target_does_not_share_permissions(two_dbs: tuple[TypeDAL, TypeDAL]) -> None:
    first, second = two_dbs
    one, two = One.DbItem, Two.DbItem
    add_item(first, one, 1)
    add_item(second, two, 2, permissions={"update": False})

    row = one.where(id=1).collect_into(SharedView).first()
    two.where(id=1).collect_into(SharedView)
    assert row.update_record(n=3).n == 3
    # each model's table has that model's permissions
    assert one._table._permissions["update"] and not two._table._permissions["update"]


def test_a_collect_into_target_can_be_a_model_of_the_same_table(two_dbs: tuple[TypeDAL, TypeDAL]) -> None:
    db = two_dbs[0]
    old, new = One.DbItem, Two.DbItem
    add_item(db, old, 1)
    db.define(new, redefine=True, migrate=False)

    assert isinstance(old.where(id=1).collect_into(new).first(), new)
    assert new._table is db.db_item  # the target model keeps its original table binding


class ItemParent(TypedTable):
    n: int
    children = relationship(list["ItemChild"], lambda parent, child: child.parent == parent.id, join="left")


class ItemChild(TypedTable):
    parent: ItemParent


class SmallItem(ItemParent):
    pass


class Elsewhere:
    class ItemParent(TypedTable):
        n: int


def test_a_collect_into_target_keeps_its_relationships(two_dbs: tuple[TypeDAL, TypeDAL]) -> None:
    first, second = two_dbs
    first.define(ItemParent)
    first.define(ItemChild)
    ItemChild.insert(parent=ItemParent.insert(n=1))

    ItemParent.collect_into(SmallItem)
    other = Elsewhere.ItemParent
    second.define(other)
    other.insert(n=2)
    assert other.collect_into(SmallItem).first().n == 2
    assert SmallItem._db is second
    assert ItemParent.collect_into(SmallItem).first().n == 1
    assert [child.id for child in SmallItem.join("children").first().children] == [1]


def test_a_collect_into_target_in_several_threads(two_dbs: tuple[TypeDAL, TypeDAL]) -> None:
    models = (One.DbItem, Two.DbItem)
    for db, model in zip(two_dbs, models):
        add_item(db, model, 1)
    builders = [model.where(id=1) for model in models]
    errors: list[Exception] = []

    def bind(builder: t.Any) -> None:
        for _ in range(3000):
            try:
                builder._validate_collect_into_model(SharedView)
            except Exception as e:
                errors.append(e)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=bind, args=(builder,)) for builder in builders * 2]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(interval)
    assert errors == []
    assert SharedView._table is SharedView._db.db_item


def test_a_collect_into_target_can_outlive_its_database(tmp_path: Path) -> None:
    for name in ("one", "two"):
        db = TypeDAL("sqlite:memory", folder=str(tmp_path / name), enable_typedal_caching=False)
        add_item(db, One.DbItem, 5)
        assert One.DbItem.collect_into(SharedView).first().n == 5
        assert SharedView._db is db
        db.close()
    SharedView.unbind()


# --- async ---

current_user: contextvars.ContextVar[str] = contextvars.ContextVar("current_user", default="nobody")


class CtxEvent(TypedTable):
    tag: str
    who: str | None


@pytest.fixture
def events(tmp_path: Path) -> Iterator[type[CtxEvent]]:
    db = TypeDAL("sqlite://events.db", folder=str(tmp_path), enable_typedal_caching=False, async_workers=1)
    db.define(CtxEvent)
    db.commit()
    yield CtxEvent
    db.close()


def test_worker_threads_see_context_variables(events: t.Any) -> None:
    db = events._db
    events.before_insert(lambda row: row.__setitem__("who", current_user.get()))

    async def main() -> None:
        current_user.set("alice")
        assert (await events.insert_async(tag="flat")).who == "alice"
        async with db.session():
            assert (await events.insert_async(tag="session")).who == "alice"
            assert await db.run_sync(current_user.get) == "alice"
        assert await db.run_sync(current_user.get) == "alice"

        async def other() -> None:
            current_user.set("bob")
            await events.insert_async(tag="task")

        await asyncio.create_task(other())
        events._common_filter = lambda _: events.who == current_user.get()
        assert [row.tag for row in await events.orderby(events.id).collect_async()] == ["flat", "session"]

        # context variable changes on the worker neither reach the caller nor persist between calls
        await db.run_sync(lambda: current_user.set("worker"))
        assert current_user.get() == await db.run_sync(current_user.get) == "alice"

    asyncio.run(main())
    assert current_user.get() == "nobody"


def test_entering_a_session_again_joins_it(events: t.Any) -> None:
    db = events._db

    async def save(session: t.Any, tag: str) -> None:
        async with session:
            await events.insert_async(tag=tag)

    async def main() -> None:
        session = db.session()
        async with session:
            await events.insert_async(tag="outer")
            await save(session, "inner")
            await save(session, "again")
        assert len(db._async_workers._idle) == 1
        # use the session inside another session first, then on its own
        async with db.session():
            await save(session, "nested")
        await save(session, "alone")
        with pytest.raises(RuntimeError):
            async with session:
                await save(session, "rolled back")
                raise RuntimeError
        assert len(db._async_workers._idle) == 1

    asyncio.run(asyncio.wait_for(main(), 20))
    db.rollback()
    assert [row.tag for row in events.orderby(events.id)] == ["outer", "inner", "again", "nested", "alone"]


def test_a_joined_session_uses_the_outer_one(events: t.Any) -> None:
    db = events._db

    async def main() -> None:
        async with db.session() as outer:
            inner = db.session()
            async with inner:
                await inner.run_sync(events.insert, tag="kept")
                await inner.commit()
                await inner.run_sync(events.insert, tag="undone")
                await inner.rollback()
            assert outer._worker is None and inner._worker is None
            await inner_and_outer(inner)
        assert len(db._async_workers._idle) == 1

    async def inner_and_outer(session: t.Any) -> None:
        async with session as joined:
            assert joined is not session
            # on a worker thread there is no session to join
            assert await db.run_sync(lambda: current_session(db)) is None

    asyncio.run(asyncio.wait_for(main(), 20))
    db.rollback()
    assert [row.tag for row in events.collect()] == ["kept"]


def test_a_session_is_for_one_database(two_dbs: tuple[TypeDAL, TypeDAL]) -> None:
    first, second = two_dbs

    async def main() -> None:
        async with first.session() as session:
            assert current_session(first) is session
            assert current_session(second) is None

    asyncio.run(main())


def test_a_session_belongs_to_one_task(events: t.Any, monkeypatch: pytest.MonkeyPatch) -> None:
    db = events._db

    async def enter(session: t.Any) -> None:
        async with session:
            await events.insert_async(tag="never")

    async def main() -> None:
        session = db.session()
        async with session:
            await events.insert_async(tag="mine")
            with pytest.raises(RuntimeError, match="in use by another task"):
                await asyncio.create_task(enter(session))

            commit = db.commit
            started = asyncio.Event()
            loop = asyncio.get_running_loop()

            def slow_commit() -> None:
                loop.call_soon_threadsafe(started.set)
                time.sleep(0.1)
                commit()

            async def enter_while_committing() -> None:
                await started.wait()
                await enter(session)

            monkeypatch.setattr(db, "commit", slow_commit)
            late = asyncio.create_task(enter_while_committing())
        monkeypatch.undo()
        with pytest.raises(RuntimeError, match="in use by another task"):
            await late
        assert len(db._async_workers._idle) == 1

    asyncio.run(asyncio.wait_for(main(), 20))
    db.rollback()
    assert [row.tag for row in events.collect()] == ["mine"]


@pytest.mark.parametrize("joined", [False, True])
def test_a_session_in_use_cannot_join_another_tasks_session(events: t.Any, joined: bool) -> None:
    db = events._db

    async def enter(session: t.Any) -> None:
        async with db.session() as own:
            with pytest.raises(RuntimeError, match="in use by another task"):
                async with session:
                    pass  # pragma: no cover
            await events.insert_async(tag="undone")
            await own.rollback()

    async def main() -> None:
        shared = db.session()
        async with db.session() if joined else contextlib.nullcontext(), shared:
            await asyncio.create_task(enter(shared))
            await shared.run_sync(events.insert, tag="kept")
            async with shared:  # its own task can still enter it again
                await shared.run_sync(events.insert, tag="nested")
            await shared.commit()
        assert len(db._async_workers._idle) == db._async_workers._created

    asyncio.run(asyncio.wait_for(main(), 20))
    db.rollback()
    assert [row.tag for row in events.orderby(events.id)] == ["kept", "nested"]


# --- migrations ---

MIGRATION = """
from edwh_migrate import migration

@migration
def break_20260101_001(db):
    db.executesql("CREATE TABLE thing(id INT PRIMARY KEY)")
    return True
"""

PYPROJECT = """[tool.typedal]
database = "sqlite://app.db"
dialect = "sqlite"
flag_location = "flags"
migrate_table = "app_table"
output = "migrations.py"
"""


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["migrations.run"], "app.db"),
        (["migrations.run", "--db-uri", "sqlite://flag.db"], "flag.db"),
        (["migrations.fake", "--all"], "app.db"),
    ],
    ids=["run", "flag", "fake"],
)
@pytest.mark.parametrize("variable", ["DB_URI", "MIGRATE_URI"])
def test_migrations_use_the_config(tmp_path: Path, variable: str, args: list[str], expected: str) -> None:
    (tmp_path / "databases").mkdir()
    (tmp_path / "migrations.py").write_text(MIGRATION)
    (tmp_path / "pyproject.toml").write_text(PYPROJECT)
    env = {
        name: value
        for name, value in os.environ.items()
        if name.lower().removeprefix("typedal_") not in TypeDALConfig.__annotations__
    }
    env |= {variable: "sqlite://environment.db", "PYTHONPATH": str(Path(__file__).parent.parent)}

    # run the command in a separate process because edwh-migrate keeps its config and migrations
    command = [sys.executable, "-c", "from src.typedal.cli import app; app()", *args]
    result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, check=False)

    found = {path.name for path in tmp_path.glob("databases/*.db")}
    assert found == {expected}, result.stdout + result.stderr
    with sqlite3.connect(tmp_path / "databases" / expected) as connection:
        tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables - {"sqlite_sequence"} == {"app_table"} | ({"thing"} if args[0] == "migrations.run" else set())


def test_the_environment_matches_the_migrate_config(monkeypatch: pytest.MonkeyPatch) -> None:
    MigrateConfig.clear()
    config = MigrateConfig.load({"migrate_uri": "sqlite://app.db", "create_flag_location": False, "redis_host": None})
    monkeypatch.setenv("db_uri", "sqlite://environment.db")
    monkeypatch.setenv("CREATE_FLAG_LOCATION", "1")
    monkeypatch.setenv("REDIS_HOST", "redis")  # typedal has no value for REDIS_HOST
    monkeypatch.setenv("MIGRATION_ORDERING_MODE", "intertwined")  # typedal has no setting for MIGRATION_ORDERING_MODE

    with _as_environment(config):
        assert os.environ["DB_URI"] == os.environ["MIGRATE_URI"] == "sqlite://app.db"
        assert "db_uri" not in os.environ and os.environ["REDIS_HOST"] == "redis"
        assert os.environ["MIGRATION_ORDERING_MODE"] == "intertwined"
        config.update_from_env()
    assert config.migrate_uri == "sqlite://app.db" and config.create_flag_location is False
    assert os.environ["db_uri"] == "sqlite://environment.db" and "DB_URI" not in os.environ
    MigrateConfig.clear()
