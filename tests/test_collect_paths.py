"""Tests that first() and chunk() skip the count, and that collect() pauses garbage collection."""

import asyncio
import gc
import threading
import sqlite3
import typing as t
from pathlib import Path

import pytest
from pydal.helpers.classes import ExecutionHandler
from pydal.objects import Rows

from src.typedal import TypeDAL, TypedTable, _gc, relationship
from src.typedal._gc import GC_PAUSE_MIN_ROWS, paused_gc
from src.typedal.helpers import prepare_select
from src.typedal.pydal_compat import SQLite
from src.typedal.set_types import UpdateSet

from .compat_support import adapters, compat_uri, drop_all, is_postgres, make_db, norm  # noqa: F401 - fixture


class PathOwner(TypedTable):
    name: str
    pets = relationship(list["PathPet"], lambda self, other: other.owner == self.id, join="left")


class PathPet(TypedTable):
    owner: PathOwner
    name: str


@pytest.fixture
def pdb(compat_uri: str, tmp_path: Path, statements: list[str]) -> t.Iterator[t.Any]:  # noqa: F811
    db = make_db(compat_uri, tmp_path)
    db.define(PathOwner)
    db.define(PathPet)
    for index in range(5):
        owner = PathOwner.insert(name=f"owner {index}")
        PathPet.insert(owner=owner, name=f"pet {index}a")
        PathPet.insert(owner=owner, name=f"pet {index}b")
    db.commit()
    statements.clear()
    yield db
    drop_all(db)


def counts(statements: list[str]) -> list[str]:
    return [sql for sql in statements if "COUNT(" in sql.upper()]


# --- first() and chunk() ---------------------------------------------------------------------------------------------


def test_first_sends_one_statement_and_no_count(pdb: t.Any, statements: list[str]) -> None:
    found = PathOwner.where(PathOwner.name != "owner 0").orderby(PathOwner.id).first()
    assert found is not None and found.name == "owner 1"
    assert len(statements) == 1 and not counts(statements)

    statements.clear()
    assert PathOwner.where(name="nobody").first() is None
    assert len(statements) == 1 and not counts(statements)


def test_first_returns_what_the_first_page_holds(pdb: t.Any) -> None:
    for builder in (
        PathOwner.where(PathOwner.id > 2),
        PathOwner.where(PathOwner.id > 0).orderby(~PathOwner.id),
        PathOwner.join("pets").orderby(~PathOwner.id),
        PathOwner.where(PathOwner.id > 100),
    ):
        expected = builder.paginate(limit=1, page=1).first()
        found = builder.first()
        if expected is None:
            assert found is None
            continue
        assert found is not None
        assert found.as_dict() == expected.as_dict()
        assert builder._first() == builder._paginate(limit=1, page=1)


def test_first_with_a_joined_relationship_does_not_count(pdb: t.Any, statements: list[str]) -> None:
    owner = PathOwner.join("pets").orderby(PathOwner.id).first()
    assert owner is not None
    assert [pet.name for pet in owner.pets] == ["pet 0a", "pet 0b"]
    assert not counts(statements)


def test_chunk_pages_without_counting(pdb: t.Any, statements: list[str]) -> None:
    chunks = list(PathOwner.where(PathOwner.id > 0).orderby(PathOwner.id).chunk(2))
    assert [[owner.name for owner in chunk] for chunk in chunks] == [
        ["owner 0", "owner 1"],
        ["owner 2", "owner 3"],
        ["owner 4"],
    ]
    assert not counts(statements)
    assert len(statements) == 4  # three pages with rows and the empty one that ends the loop


def test_chunk_async_pages_without_counting(pdb: t.Any, statements: list[str]) -> None:
    if not is_postgres(pdb):
        pytest.skip("the async twins of a file-based SQLite database run on other connections")
    builder = PathOwner.where(PathOwner.id > 0).orderby(PathOwner.id)

    async def collect_chunks() -> list[list[str]]:
        return [[owner.name for owner in chunk] async for chunk in builder.chunk_async(2)]

    assert asyncio.run(collect_chunks()) == [["owner 0", "owner 1"], ["owner 2", "owner 3"], ["owner 4"]]
    assert not counts(statements)


def test_paginate_still_counts(pdb: t.Any, statements: list[str]) -> None:
    page = PathOwner.where(PathOwner.id > 0).paginate(limit=2, page=1)
    assert page.pagination["total_items"] == 5 and page.pagination["total_pages"] == 3
    assert len(counts(statements)) == 1


# --- collect() builds its SQL once -----------------------------------------------------------------------------------


def test_prepare_select_gives_pydals_sql_and_rows(pdb: t.Any) -> None:
    table = pdb.path_pet
    cases: list[tuple[t.Any, list[t.Any], dict[str, t.Any]]] = [
        (table.id > 0, [], {}),
        (table.id > 2, [table.name, table.owner], {"orderby": ~table.id, "limitby": (1, 4)}),
        (pdb.path_owner.id > 0, [pdb.path_owner.ALL, table.ALL], {"left": table.on(table.owner == pdb.path_owner.id)}),
        (table.id > 0, [table.owner, table.id.count()], {"groupby": table.owner, "orderby": table.owner}),
        (table.id > 0, ["path_pet.name"], {"distinct": True, "orderby": table.name}),
    ]
    for query, fields, attributes in cases:
        selection = pdb(query)
        sql, run = prepare_select(selection, fields, attributes)
        assert sql == selection._select(*fields, **attributes)
        assert norm(run()) == norm(selection.select(*fields, **attributes))
        assert metadata_sql(pdb, query, fields, attributes) == sql


def metadata_sql(db: t.Any, query: t.Any, fields: list[t.Any], attributes: dict[str, t.Any]) -> str:
    """Return the SQL pydal reports running for this select."""
    db(query).select(*fields, **attributes)
    return t.cast(str, db._lastsql[0])


def test_metadata_sql_is_the_statement_that_ran(pdb: t.Any, statements: list[str]) -> None:
    rows = PathOwner.where(PathOwner.id > 1).orderby(PathOwner.name).collect()
    assert rows.metadata["sql"] == statements[-1]
    assert rows.metadata["sql"] == PathOwner.where(PathOwner.id > 1).orderby(PathOwner.name).to_sql(add_id=True)


class OwnSelectSet(UpdateSet):
    """Gives other rows."""

    def select(self, *a: t.Any, **k: t.Any) -> t.Any:
        rows = super().select(*a, **k)
        rows.records.reverse()
        return rows


class OwnSqlSet(UpdateSet):
    """Gives other SQL."""

    def _select(self, *a: t.Any, **k: t.Any) -> str:
        return "/* own */ " + super()._select(*a, **k)


class OwnSelect(SQLite):
    calls: t.ClassVar[list[str]] = []

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        super().__init__(*args, **kwargs)
        self.select = self.counted_select

    def counted_select(self, query: t.Any, fields: t.Any, attributes: t.Any) -> t.Any:
        self.calls.append("select")
        return super().select(query, fields, attributes)


def test_a_set_with_its_own_select_is_used(pdb: t.Any) -> None:
    query = pdb.path_owner.id > 0
    _, run = prepare_select(OwnSelectSet(pdb, query), [pdb.path_owner.ALL], {"orderby": pdb.path_owner.id})
    assert [row.id for row in run()] == [5, 4, 3, 2, 1]
    sql, _ = prepare_select(OwnSqlSet(pdb, query), [pdb.path_owner.ALL], {})
    assert sql.startswith("/* own */ SELECT")


def test_an_adapter_with_its_own_select_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(adapters._registry_, "sqlite", OwnSelect)
    db = make_db(f"sqlite://{tmp_path / 'select.db'}", tmp_path, enable_typedal_caching=False)
    db.define(PathOwner)
    PathOwner.insert(name="x")
    OwnSelect.calls.clear()
    assert len(PathOwner.collect()) == 1 and OwnSelect.calls == ["select"]
    db.close()


def test_pydals_cache_option_is_used(pdb: t.Any) -> None:
    cached: dict[str, t.Any] = {}

    def cache_model(key: str, fn: t.Callable[[], t.Any], time_expire: int) -> t.Any:
        return cached.setdefault(key, fn())

    attributes = {"cache": (cache_model, 60), "cacheable": True}
    sql, run = prepare_select(pdb(pdb.path_owner.id > 0), [pdb.path_owner.ALL], attributes)
    assert not cached
    assert len(run()) == 5
    assert [type(value) for value in cached.values()] == [Rows]  # parsed, because of `cacheable`


def test_sqlite_for_update_is_left_to_pydal(pdb: t.Any, statements: list[str]) -> None:
    if is_postgres(pdb):
        pytest.skip("SQLite only")
    pdb.commit()
    table = pdb.path_owner
    sql, run = prepare_select(pdb(table.id > 0), [table.ALL], {"for_update": True})
    assert not statements
    # pydal opens the SQLite transaction as part of the select, then issues the SQL that SQLite rejects here
    with pytest.raises(sqlite3.OperationalError):
        run()
    assert statements == ["BEGIN IMMEDIATE TRANSACTION;", sql]
    pdb.rollback()


# --- the garbage collector pause -------------------------------------------------------------------------------------


@pytest.fixture
def gc_state() -> t.Iterator[None]:
    was_enabled = gc.isenabled()
    yield
    gc.enable() if was_enabled else gc.disable()


def test_rows_are_built_with_the_collector_paused(pdb: t.Any, gc_state: None, monkeypatch: pytest.MonkeyPatch) -> None:
    gc.enable()
    monkeypatch.setattr(_gc, "GC_PAUSE_MIN_ROWS", 5)
    during: list[bool] = []
    pdb.path_owner.name.filter_out = lambda value: during.append(gc.isenabled()) or value  # called for every parsed row
    for builder in (PathOwner.where(PathOwner.id > 0), PathOwner.join("pets")):
        assert len(builder.collect()) == 5
    assert during and not any(during)
    assert gc.isenabled()


def test_init_callbacks_run_with_the_collector_on(pdb: t.Any, gc_state: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Application code can take any amount of time to run."""
    gc.enable()
    monkeypatch.setattr(_gc, "GC_PAUSE_MIN_ROWS", 1)
    during: list[bool] = []
    for builder in (PathOwner.where(PathOwner.id > 0), PathOwner.join("pets")):
        assert len(builder.collect(_init=lambda instance, row: during.append(gc.isenabled()))) == 5
    assert during == [True] * 10


class CollectorHandler(ExecutionHandler):
    during: t.ClassVar[list[bool]] = []

    def before_execute(self, command: str) -> None:
        self.during.append(gc.isenabled())


class CollectorDAL(TypeDAL):
    execution_handlers = [*TypeDAL.execution_handlers, CollectorHandler]


def test_the_collector_runs_while_waiting_for_the_database(
    tmp_path: Path, gc_state: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    gc.enable()
    monkeypatch.setattr(_gc, "GC_PAUSE_MIN_ROWS", 1)
    db = make_db(f"sqlite://{tmp_path / 'gc.db'}", tmp_path, cls=CollectorDAL, enable_typedal_caching=False)
    db.define(PathOwner)
    PathOwner.insert(name="x")
    CollectorHandler.during.clear()
    PathOwner.where(PathOwner.id > 0).collect()
    assert CollectorHandler.during == [True]
    db.close()


def test_a_collector_that_was_off_stays_off(pdb: t.Any, gc_state: None) -> None:
    gc.disable()
    assert len(PathOwner.where(PathOwner.id > 0).collect()) == 5
    assert not gc.isenabled()
    with paused_gc(GC_PAUSE_MIN_ROWS):
        assert not gc.isenabled()
    assert not gc.isenabled()


def test_the_collector_is_back_on_after_an_error(pdb: t.Any, gc_state: None) -> None:
    gc.enable()

    def fail(instance: t.Any, row: t.Any) -> None:
        raise RuntimeError("init failed")

    with pytest.raises(RuntimeError, match="init failed"):
        PathOwner.where(PathOwner.id > 0).collect(_init=fail)
    assert gc.isenabled()

    with pytest.raises(Exception):  # noqa: B017 - whatever the driver raises for a missing table
        pdb.executesql("DROP TABLE path_pet")
        PathPet.where(PathPet.id > 0).collect()
    assert gc.isenabled()
    pdb.rollback()


def test_nested_pauses_resume_once(gc_state: None) -> None:
    gc.enable()
    with paused_gc(GC_PAUSE_MIN_ROWS):
        with paused_gc(GC_PAUSE_MIN_ROWS):
            assert not gc.isenabled()
        assert not gc.isenabled()  # the inner block starts and ends with garbage collection disabled
    assert gc.isenabled()


def test_few_rows_do_not_pause_the_collector(gc_state: None) -> None:
    gc.enable()
    with paused_gc(GC_PAUSE_MIN_ROWS - 1):
        assert gc.isenabled()


def test_a_pause_is_not_extended_by_other_threads(gc_state: None) -> None:
    """
    Under constant load, there is always another thread building rows.

    The collector still needs to run between threads' pauses.
    """
    gc.enable()
    first_entered, second_entered, first_exited = threading.Event(), threading.Event(), threading.Event()
    seen_by_second: list[bool] = []

    def first() -> None:
        with paused_gc(GC_PAUSE_MIN_ROWS):
            first_entered.set()
            second_entered.wait(timeout=5)
        first_exited.set()

    def second() -> None:
        first_entered.wait(timeout=5)
        with paused_gc(GC_PAUSE_MIN_ROWS):
            seen_by_second.append(gc.isenabled())
            second_entered.set()
            first_exited.wait(timeout=5)
            seen_by_second.append(gc.isenabled())

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert seen_by_second == [False, True]
