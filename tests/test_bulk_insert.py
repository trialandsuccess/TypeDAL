"""Model.bulk_insert puts multiple rows in one INSERT when batching gives the same rows as pydal's row-by-row loop."""

import datetime as dt
import sqlite3
import decimal
import typing as t
from pathlib import Path

import pytest
from pydal import Field, SQLCustomType
from pydal.helpers.classes import ExecutionHandler, TimingHandler
from pydal.objects import Expression
from pydal.objects import Table as PydalTable

from src.typedal import TypeDAL, TypedField, TypedTable, bulk_insert
from src.typedal.bulk_insert import BATCH_SIZE, _can_batch, _needs_binding, _statements, bulk_insert_rows
from src.typedal.caching import cache_models
from src.typedal.fields import TimestampField
from src.typedal.pydal_compat import DebugHandler, SQLite

from .compat_support import adapters, compat_uri, drop_all, is_postgres, make_db, norm

__all__ = ["compat_uri"]


class BulkOwner(TypedTable):
    name: str


class BulkThing(TypedTable):
    s: str | None
    i: int | None
    f: float | None
    b: bool | None
    dec: decimal.Decimal | None
    d: dt.date | None
    tm: dt.time | None
    dtm: dt.datetime | None
    j: object | None
    ls: list[str] | None
    li: list[int] | None
    bl: bytes | None
    owner: BulkOwner | None
    upper = TypedField(str, notnull=False, compute=lambda row: (row.get("s") or "").upper())
    stamp = TypedField(str, notnull=False, default="default")


class BulkBare(TypedTable):
    s: str | None


@pytest.fixture(autouse=True)
def recording(monkeypatch: pytest.MonkeyPatch) -> None:
    """Record statements in `db.statements` using TypeDAL's own timing handler, without adding another handler."""
    original = TimingHandler.after_execute

    def after_execute(self: t.Any, command: str) -> None:
        getattr(self.adapter.db, "statements", []).append(command)
        original(self, command)

    monkeypatch.setattr(TimingHandler, "after_execute", after_execute)


@pytest.fixture
def bdb(compat_uri: str, tmp_path: Path) -> t.Iterator[t.Any]:
    db = make_db(compat_uri, tmp_path, enable_typedal_caching=True)
    try:
        db.define(BulkOwner)
        db.define(BulkThing)
        db.define(BulkBare)
        BulkOwner.insert(name="o")
        db.commit()
        db.statements = []
        yield db
    finally:
        drop_all(db)


ITEMS: list[dict[str, t.Any]] = [
    dict(
        s='it\'s "quoted" \\ back; -- not a comment',
        i=-(2**31),
        f=1.5e-300,
        b=True,
        dec=decimal.Decimal("12345678.90"),
        d=dt.date(1999, 12, 31),
        tm=dt.time(23, 59, 59),
        dtm=dt.datetime(2020, 2, 29, 12, 0, 0, 123456),
        j={"a": [1, None, "ü"], "b": {"c": True}},
        ls=["x", "y|z", ""],
        li=[1, -2, 3],
        bl=b"\x00\xff'\"",
        owner=1,
        stamp="given",
    ),
    dict(s="ü€😀", i=0, f=0.0, b=False, dec=decimal.Decimal("0"), j=[], ls=[], li=[]),
    dict(s=None, i=None, f=None, b=None, j=None, owner=None),
    dict(s=""),
]


def inserts(db: t.Any) -> list[str]:
    return [s for s in db.statements if s.startswith('INSERT INTO "bulk_thing"')]


def test_rows_match_pydals_row_by_row_insert(bdb: t.Any) -> None:
    items = ITEMS + [ITEMS[0]] * 3  # each item fills other columns; the last three share one statement
    fast = BulkThing.bulk_insert(items)
    assert len(inserts(bdb)) == len(ITEMS) + 1

    bdb.statements.clear()
    slow_ids = bdb.bulk_thing.bulk_insert(items)  # pydal's own loop
    assert len(inserts(bdb)) == len(items)

    def values(rows: t.Iterable[t.Any]) -> list[t.Any]:
        return [norm({k: v for k, v in r.as_dict().items() if k != "id"}) for r in sorted(rows, key=lambda r: r.id)]

    slow = bdb(bdb.bulk_thing.id.belongs(slow_ids)).select()
    assert values(fast) == values(slow)
    assert len(fast) == len(items)


def test_batches_of_batch_size_and_one_cache_probe(bdb: t.Any) -> None:
    rows = BulkThing.bulk_insert([{"s": f"r{i}", "i": i} for i in range(2 * BATCH_SIZE + 234)])

    assert len(rows) == 2 * BATCH_SIZE + 234
    assert sorted(r.i for r in rows) == list(range(2 * BATCH_SIZE + 234))
    assert len(inserts(bdb)) == 3
    assert all(" RETURNING " in s for s in inserts(bdb))
    assert len([s for s in bdb.statements if "typedal_cache_dependency" in s]) == 1


def test_a_single_row_uses_pydals_insert(bdb: t.Any) -> None:
    rows = BulkThing.bulk_insert([{"s": "only", "i": 1}])

    assert [r.s for r in rows] == ["only"]
    assert len(inserts(bdb)) == 1
    assert " RETURNING " not in inserts(bdb)[0]  # pydal's own statement
    # there is nothing to batch with one row, so no database query checks whether the table is plain
    assert not [s for s in bdb.statements if "pg_catalog" in s or "sqlite_master" in s]


def test_different_columns_and_empty_rows_split_batches(bdb: t.Any) -> None:
    items: list[dict[str, t.Any]] = [{"s": "a"}, {"s": "b"}, {"i": 1}, {}, {"s": "c"}, {"s": "d"}]
    rows = sorted(BulkThing.bulk_insert(items), key=lambda r: r.id)

    # (s), (s) | (i) | DEFAULT VALUES... except that `upper` and `stamp` always get values | (s), (s)
    assert [(r.s, r.i, r.upper, r.stamp) for r in rows] == [
        ("a", None, "A", "default"),
        ("b", None, "B", "default"),
        (None, 1, "", "default"),
        (None, None, "", "default"),
        ("c", None, "C", "default"),
        ("d", None, "D", "default"),
    ]
    assert len(inserts(bdb)) == 4


def test_rows_without_values_use_default_values(bdb: t.Any) -> None:
    rows = sorted(BulkBare.bulk_insert([{}, {"s": "a"}, {"s": "b"}, {}]), key=lambda r: r.id)

    assert [r.s for r in rows] == [None, "a", "b", None]
    statements = [s for s in bdb.statements if s.startswith('INSERT INTO "bulk_bare"')]
    assert len(statements) == 3
    assert sum("DEFAULT VALUES" in s for s in statements) == 2


def test_empty_bulk_insert(bdb: t.Any) -> None:
    assert len(BulkThing.bulk_insert([])) == 0
    assert inserts(bdb) == []


def test_a_user_after_insert_hook_runs_for_every_row_of_a_batch(bdb: t.Any) -> None:
    seen: list[t.Any] = []
    BulkThing.after_insert(lambda row, rid: seen.append((row["s"], int(rid))))
    try:
        rows = BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        bdb.bulk_thing._after_insert.pop()

    assert len(inserts(bdb)) == 1
    assert sorted(seen) == sorted((r.s, r.id) for r in rows)


def test_changes_made_by_an_after_insert_hook_are_returned(bdb: t.Any) -> None:
    BulkThing.after_insert(lambda row, rid: bdb(bdb.bulk_thing.id == rid).update(s=row["s"].upper()))
    try:
        rows = BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        bdb.bulk_thing._after_insert.pop()

    assert sorted(row.s for row in rows) == ["A", "B"]


def test_bulk_insert_needs_read_permission_to_return_rows(bdb: t.Any) -> None:
    permissions = BulkThing._permissions
    BulkThing._permissions = {"read": False}
    try:
        with pytest.raises(PermissionError, match="read"):
            BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        BulkThing._permissions = permissions
    assert BulkThing.count() == 2  # the rows are inserted before the read is refused, as without batching


def test_collect_hooks_run_for_a_batch(bdb: t.Any) -> None:
    seen: list[str] = []
    bdb._before_collect.append(lambda _: seen.append("before"))
    try:
        assert len(BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])) == 2
    finally:
        bdb._before_collect.pop()
    assert seen == ["before"]


def test_explicit_ids_come_back_in_select_order(bdb: t.Any) -> None:
    rows = BulkThing.bulk_insert([{"id": 5, "s": "a"}, {"id": 3, "s": "b"}, {"id": 4, "s": "c"}])
    selected = BulkThing.where(BulkThing.id > 0).collect()
    assert list(rows.records) == list(selected.records)
    assert rows.first().id == selected.first().id


def test_values_sql_cannot_hold_are_left_to_a_pydal_that_binds(bdb: t.Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """PyDAL 20261107.0 passes values as parameters. A parameter can hold any value the column can store."""
    monkeypatch.setattr(bulk_insert, "binds_values", lambda adapter: True)
    table = bdb.bulk_thing
    rows = [[(table.s, "a")], [(table.s, "b\0")], [(table.s, "c")]]
    monkeypatch.setattr(bulk_insert, "_row_renderer", lambda adapter: lambda row: f"('{row[0][1]}')")
    statements = list(_statements(table, rows, [table._id]))
    assert [row for _, row in statements] == [None, rows[1], None]  # keep order and isolate the row that needs binding
    assert _needs_binding([(table.f, float("inf"))], "(inf)")
    assert not _needs_binding([(table.f, 1.5)], "(1.5)")


def test_native_types_are_batched(bdb: t.Any) -> None:
    @bdb.define()
    class BulkNative(TypedTable):
        at = TimestampField()

    moments = [dt.datetime(2026, 1, 1, 12, 0, 0, 5), dt.datetime(2026, 1, 2)]
    bdb.statements.clear()
    try:
        rows = BulkNative.bulk_insert([{"at": moment} for moment in moments])
        assert [row.at for row in rows] == [row.at for row in BulkNative.where(BulkNative.id > 0).collect()]
        assert len([sql for sql in bdb.statements if sql.startswith("INSERT")]) == 1
    finally:
        bdb.bulk_native.drop()


def test_insert_error_handler_keeps_the_row_by_row_loop(bdb: t.Any) -> None:
    bdb.bulk_thing._on_insert_error = lambda table, fields, error: 0
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        del bdb.bulk_thing._on_insert_error
    assert len(inserts(bdb)) == 2


def test_autocommit_keeps_the_row_by_row_loop(bdb: t.Any) -> None:
    if not is_postgres(bdb):
        pytest.skip("psycopg2 autocommit")
    bdb.commit()
    bdb._adapter.connection.autocommit = True
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        bdb._adapter.connection.autocommit = False
    assert len(inserts(bdb)) == 2


def test_a_custom_adapter_keeps_the_row_by_row_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(adapters._registry_, "sqlite", type("CustomSQLite", (SQLite,), {}))
    db = make_db(f"sqlite://{tmp_path / 'custom.db'}", tmp_path, enable_typedal_caching=False)
    try:
        db.define(BulkOwner)
        db.define(BulkThing)
        db.statements = []
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
        assert len(inserts(db)) == 2
    finally:
        db.close()


def test_without_returning_keeps_the_row_by_row_loop(bdb: t.Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bdb._adapter.dialect, "update_returning_supported", False)
    BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    assert len(inserts(bdb)) == 2


def test_after_insert_hooks_added_by_a_before_insert_hook_get_every_row(bdb: t.Any) -> None:
    seen: list[t.Any] = []

    def register(row: t.Any) -> None:
        if not seen:
            seen.append("registered")
            BulkThing.after_insert(lambda row, rid: seen.append((row["s"], int(rid))))

    BulkThing.before_insert(register)
    try:
        rows = BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        bdb.bulk_thing._before_insert.pop()
        bdb.bulk_thing._after_insert.pop()

    assert seen[0] == "registered"
    assert sorted(seen[1:]) == sorted((r.s, r.id) for r in rows)


def test_customised_cache_tables_get_one_invalidation_per_row(bdb: t.Any) -> None:
    BulkThing.insert(s="x")
    assert [r.s for r in BulkThing.where(BulkThing.id > 0).cache().collect()] == ["x"]
    cache, _ = cache_models(bdb)
    calls: list[int] = []
    cache._table._before_delete.append(lambda s: calls.append(1) or len(calls) == 1)  # vetoes only the first delete
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        cache._table._before_delete.pop()

    assert len(calls) == 2  # one invalidation per row, so the second one clears the entry
    assert sorted(r.s for r in BulkThing.where(BulkThing.id > 0).cache().collect()) == ["a", "b", "x"]


class Registering(ExecutionHandler):
    """Registers an after-insert hook while the first multi-row INSERT runs."""

    def after_execute(self, command: str) -> None:
        db = self.adapter.db
        if command.startswith('INSERT INTO "bulk_thing"') and getattr(db, "late", None) == []:
            db.late.append("registered")
            BulkThing.after_insert(lambda row, rid: db.late.append((row["s"], type(rid).__name__, int(rid))))


class RegisteringDAL(TypeDAL):
    execution_handlers = [*TypeDAL.execution_handlers, Registering]


def test_after_insert_hooks_added_while_inserting_get_every_row(compat_uri: str, tmp_path: Path) -> None:
    db = make_db(compat_uri, tmp_path, cls=RegisteringDAL, enable_typedal_caching=True)
    try:
        db.define(BulkOwner)
        db.define(BulkThing)
        db.late = []
        rows = BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
        assert db.late[0] == "registered"
        assert sorted(db.late[1:]) == sorted((r.s, "Reference", r.id) for r in rows)
    finally:
        BulkThing._after_insert[:] = [h for h in BulkThing._after_insert if type(h).__name__ != "function"]
        drop_all(db)


def test_sqlite_legacy_autocommit_keeps_the_row_by_row_loop(tmp_path: Path) -> None:
    db = make_db(
        f"sqlite://{tmp_path / 'auto.db'}",
        tmp_path,
        enable_typedal_caching=False,
        driver_args={"isolation_level": None},
    )
    try:
        db.define(BulkOwner)
        db.define(BulkThing)
        db.statements = []
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
        assert len(inserts(db)) == 2
    finally:
        db.close()


def test_custom_field_types_keep_the_row_by_row_loop(bdb: t.Any) -> None:
    custom = SQLCustomType(type="string", native="text", encoder=lambda x: f"'{x}'", decoder=lambda x: x)
    bdb.define_table("bulk_custom", Field("c", custom))
    try:
        assert bulk_insert_rows(bdb.bulk_custom, [{"c": "a"}, {"c": "b"}]) is None
    finally:
        bdb.bulk_custom.drop()


class UpperTable(PydalTable):
    def bulk_insert(self, items: list[dict[str, t.Any]]) -> t.Any:
        return super().bulk_insert([{**item, "s": item["s"].upper()} for item in items])


class BulkCustomTable(TypedTable):
    s: str


def test_a_table_class_with_its_own_bulk_insert_is_used(bdb: t.Any) -> None:
    bdb.define(BulkCustomTable, table_class=UpperTable)
    rows = BulkCustomTable.bulk_insert([{"s": "b"}, {"s": "c"}])
    assert sorted(r.s for r in rows) == ["B", "C"]


def test_callable_values_from_a_before_insert_hook_run_per_row(bdb: t.Any) -> None:
    BulkThing.before_insert(lambda row: row.set_value("i", lambda: bdb(bdb.bulk_thing).count(), None))
    try:
        rows = BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        bdb.bulk_thing._before_insert.pop()
    assert sorted(r.i for r in rows) == [0, 1]  # each row counted the rows inserted before it


def test_autocommit_switched_on_by_a_before_insert_hook(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'late-auto.db'}", tmp_path, enable_typedal_caching=False)
    try:
        db.define(BulkOwner)
        db.define(BulkThing)
        db.define(BulkCustomTable)
        db.commit()
        connection = db._adapter.connection
        assert _can_batch(db.bulk_custom_table)  # batching is allowed until the hook enables autocommit
        BulkCustomTable.before_insert(lambda row: setattr(connection, "isolation_level", None))
        with pytest.raises(sqlite3.IntegrityError):
            BulkCustomTable.bulk_insert([{"s": "a"}, {"s": None}])
        connection.isolation_level = ""
        db.rollback()
        # the first row autocommitted, as in pydal's loop
        assert [r.s for r in db(db.bulk_custom_table).select()] == ["a"]
    finally:
        db.close()


class Committing(ExecutionHandler):
    """Commits right after every INSERT."""

    def after_execute(self, command: str) -> None:
        if command.startswith("INSERT"):
            self.adapter.connection.commit()


class CommittingDAL(TypeDAL):
    execution_handlers = [*TypeDAL.execution_handlers, Committing]


def test_sqlite_execution_handlers_keep_the_row_by_row_loop(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'handler.db'}", tmp_path, cls=CommittingDAL, enable_typedal_caching=False)
    try:
        db.define(BulkOwner)
        db.define(BulkThing)
        db.statements = []
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
        assert len(inserts(db)) == 2
    finally:
        db.close()


def test_statements_stay_below_the_sqlite_length_limit(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'limit.db'}", tmp_path, enable_typedal_caching=False)
    try:
        db.define(BulkOwner)
        db.define(BulkThing)
        db._adapter.connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 1024)
        db.statements = []
        rows = BulkThing.bulk_insert([{"s": "x" * 120} for _ in range(5)])  # ~270 bytes per row with `upper`
        assert len(rows) == 5
        assert 1 < len(inserts(db)) < 5
        assert all(len(s.encode()) <= 1024 for s in inserts(db))
    finally:
        db.close()


def test_sql_expression_values_are_inserted_row_by_row(bdb: t.Any) -> None:
    count = lambda: Expression(bdb, "(SELECT COUNT(*) FROM bulk_thing)", type="integer")  # noqa: E731
    rows = BulkThing.bulk_insert([{"s": "a", "i": count()}, {"s": "b", "i": count()}])
    assert sorted(r.i for r in rows) == [0, 1]  # each row counted the rows inserted before it


class Counting(ExecutionHandler):
    """Runs only before statements, once per statement."""

    def before_execute(self, command: str) -> None:
        if command.startswith('INSERT INTO "bulk_thing"'):
            self.adapter.db.counted.append(command)


class CountingDAL(TypeDAL):
    execution_handlers = [*TypeDAL.execution_handlers, Counting]


def test_execution_handlers_keep_the_row_by_row_loop(compat_uri: str, tmp_path: Path) -> None:
    db = make_db(compat_uri, tmp_path, cls=CountingDAL, enable_typedal_caching=False)
    try:
        db.define(BulkOwner)
        db.define(BulkThing)
        db.counted = []
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
        assert len(db.counted) == 2  # one statement per row, as in pydal
    finally:
        drop_all(db)


def test_a_value_that_cannot_be_converted_keeps_the_rows_before_it(bdb: t.Any) -> None:
    items: list[dict[str, t.Any]] = [{"s": str(n), "i": n} for n in range(BATCH_SIZE + 2)]
    items[BATCH_SIZE + 1]["i"] = "not a number"
    with pytest.raises(ValueError):
        BulkThing.bulk_insert(items)
    # matches the number of rows pydal's loop inserted before the error
    assert bdb(bdb.bulk_thing).count() == BATCH_SIZE + 1


def test_after_insert_hooks_added_by_a_builtin_handler_get_every_row(
    bdb: t.Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    late: list[t.Any] = []
    original = TimingHandler.after_execute

    def after_execute(self: t.Any, command: str) -> None:
        original(self, command)
        if command.startswith('INSERT INTO "bulk_thing"') and not late:
            late.append("registered")
            BulkThing.after_insert(lambda row, rid: late.append((row["s"], type(rid).__name__, int(rid))))

    monkeypatch.setattr(TimingHandler, "after_execute", after_execute)
    try:
        rows = BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        bdb.bulk_thing._after_insert[:] = [h for h in bdb.bulk_thing._after_insert if type(h).__name__ != "function"]
    assert len(inserts(bdb)) == 1  # the hook was registered during the single batched INSERT
    assert sorted(late[1:]) == sorted((r.s, "Reference", r.id) for r in rows)


def test_statement_level_insert_triggers_keep_the_row_by_row_loop(bdb: t.Any) -> None:
    if not is_postgres(bdb):
        pytest.skip("SQLite only has per-row triggers")
    bdb.executesql("CREATE TABLE bulk_audit (n integer);")
    bdb.executesql(
        "CREATE FUNCTION bulk_audit_fn() RETURNS trigger AS $$ BEGIN INSERT INTO bulk_audit VALUES (1); RETURN NULL; END;"
        " $$ LANGUAGE plpgsql;"
    )
    bdb.executesql(
        "CREATE TRIGGER bulk_audit_tr AFTER INSERT ON bulk_thing FOR EACH STATEMENT EXECUTE FUNCTION bulk_audit_fn();"
    )
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
        # the trigger runs once per row's INSERT statement, as in pydal
        assert bdb.executesql("SELECT count(*) FROM bulk_audit;")[0][0] == 2
    finally:
        bdb.rollback()


SIDE_EFFECTS = {
    "row trigger": [
        "CREATE FUNCTION bulk_side_fn() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql;",
        "CREATE TRIGGER bulk_side_tr AFTER INSERT ON bulk_thing FOR EACH ROW EXECUTE FUNCTION bulk_side_fn();",
    ],
    "insert rule": [
        "CREATE TABLE bulk_side (n integer);",
        "CREATE RULE bulk_side_rule AS ON INSERT TO bulk_thing DO ALSO INSERT INTO bulk_side VALUES (1);",
    ],
    "self reference": ["ALTER TABLE bulk_thing ADD COLUMN parent integer REFERENCES bulk_thing (id);"],
}


@pytest.mark.parametrize("statements", SIDE_EFFECTS.values(), ids=SIDE_EFFECTS.keys())
def test_postgres_insert_side_effects_keep_the_row_by_row_loop(bdb: t.Any, statements: list[str]) -> None:
    if not is_postgres(bdb):
        pytest.skip("PostgreSQL catalog")

    done: list[bool] = []

    # a before-insert hook creates the side effects. TypeDAL checks for them after the hooks, matching what pydal would
    # see.
    def create(row: t.Any) -> None:
        if not done:
            done.append(True)
            for statement in statements:
                bdb.executesql(statement)

    BulkThing.before_insert(create)
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
        assert len(inserts(bdb)) == 2
    finally:
        bdb.bulk_thing._before_insert.pop()
        bdb.rollback()


def test_handlers_registered_globally_keep_the_row_by_row_loop(
    compat_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(TypeDAL, "execution_handlers", [*TypeDAL.execution_handlers, Counting])  # global registration
    db = make_db(compat_uri, tmp_path, enable_typedal_caching=False)
    try:
        db.define(BulkOwner)
        db.define(BulkThing)
        db.counted = []
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
        assert len(db.counted) == 2
    finally:
        drop_all(db)


def test_a_handler_added_to_the_adapter_keeps_the_row_by_row_loop(bdb: t.Any) -> None:
    bdb._adapter.execution_handlers.append(Counting)
    bdb.counted = []
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        bdb._adapter.execution_handlers.remove(Counting)
    assert len(bdb.counted) == 2


def test_the_debug_handler_keeps_batching(bdb: t.Any) -> None:
    bdb._adapter.execution_handlers.insert(0, DebugHandler)
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        bdb._adapter.execution_handlers.remove(DebugHandler)
    assert len(inserts(bdb)) == 1


def test_text_that_cannot_be_encoded_keeps_the_rows_before_it(bdb: t.Any) -> None:
    with pytest.raises(UnicodeEncodeError):
        BulkThing.bulk_insert([{"s": "valid"}, {"s": "lone \ud800 surrogate"}])
    # matches the rows pydal's loop inserted before the error
    assert [r.s for r in bdb(bdb.bulk_thing).select()] == ["valid"]


NOT_PLAIN = {
    "sqlite": {
        "trigger": ["CREATE TRIGGER bulk_tr AFTER INSERT ON bulk_thing BEGIN SELECT changes(); END;"],
        "self reference": ["ALTER TABLE bulk_thing ADD COLUMN parent INTEGER REFERENCES bulk_thing (id);"],
        "database default": ["ALTER TABLE bulk_thing ADD COLUMN extra TEXT DEFAULT 'x';"],
    },
    "postgres": {
        "child table": ["CREATE TABLE bulk_child () INHERITS (bulk_thing);"],
        "check constraint": ["ALTER TABLE bulk_thing ADD CONSTRAINT bulk_check CHECK (i IS NULL OR i > 0);"],
        "database default": ["ALTER TABLE bulk_thing ADD COLUMN at timestamptz DEFAULT statement_timestamp();"],
    },
}


@pytest.mark.parametrize("case", ["trigger", "self reference", "database default", "child table", "check constraint"])
def test_tables_that_are_not_plain_keep_the_row_by_row_loop(bdb: t.Any, case: str) -> None:
    statements = NOT_PLAIN["postgres" if is_postgres(bdb) else "sqlite"].get(case)
    if statements is None:
        pytest.skip("covered on the other backend")
    for statement in statements:
        bdb.executesql(statement)
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
        assert len(inserts(bdb)) == 2
    finally:
        bdb.rollback()
        if not is_postgres(bdb):  # SQLite DDL is not transactional here
            bdb.executesql("DROP TRIGGER IF EXISTS bulk_tr;")


class Quiet(ExecutionHandler):
    """Inherits all handler methods. It can still keep state, such as a count of its instances."""


def test_any_extra_handler_keeps_the_row_by_row_loop(bdb: t.Any) -> None:
    bdb._adapter.execution_handlers.append(Quiet)
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        bdb._adapter.execution_handlers.remove(Quiet)
    assert len(inserts(bdb)) == 2


def test_a_handler_added_by_a_before_insert_hook_keeps_the_row_by_row_loop(bdb: t.Any) -> None:
    handlers = bdb._adapter.execution_handlers
    BulkThing.before_insert(lambda row: Quiet not in handlers and handlers.append(Quiet))
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
    finally:
        bdb.bulk_thing._before_insert.pop()
        handlers.remove(Quiet)
    assert len(inserts(bdb)) == 2


def test_a_row_too_long_for_a_statement_with_returning_uses_pydals_insert(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'long.db'}", tmp_path, enable_typedal_caching=False)
    try:
        db.define(BulkBare)
        text = "x" * 1000  # longer than the catalog query, which must still fit
        # the limit fits pydal's statement but is too low for one with RETURNING
        limit = len(db.bulk_bare._insert(s=text).encode()) + 3
        db._adapter.connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, limit)
        rows = BulkBare.bulk_insert([{"s": text}, {"s": text}])
        assert [r.s for r in rows] == [text, text]
    finally:
        db.close()


class BulkIgnoring(TypedTable):
    s: str


def test_sqlite_conflict_clauses_keep_the_row_by_row_loop(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'ignore.db'}", tmp_path, enable_typedal_caching=True)
    try:
        db.executesql("CREATE TABLE bulk_ignoring (id INTEGER PRIMARY KEY, s TEXT UNIQUE ON CONFLICT IGNORE);")
        db.define(BulkIgnoring, migrate=False)
        BulkIgnoring.insert(s="a")
        db.statements = []
        BulkIgnoring.bulk_insert([{"s": "a"}, {"s": "a"}])  # pydal's loop returns an id for each skipped row
        assert len([s for s in db.statements if s.startswith("INSERT")]) == 2
    finally:
        db.close()


class BulkQuoted(TypedTable):
    s: str


def test_sqlite_quoted_table_names_keep_the_row_by_row_loop(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'quoted.db'}", tmp_path, enable_typedal_caching=False)
    try:
        db.define(BulkQuoted, rname='"bulk quoted"')
        db.statements = []
        BulkQuoted.bulk_insert([{"s": "a"}, {"s": "b"}])  # sqlite_master stores the name without its quotes
        assert len([s for s in db.statements if s.startswith("INSERT")]) == 2
    finally:
        db.close()


def test_a_sqlite_limit_below_the_catalog_query_keeps_the_row_by_row_loop(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'tiny.db'}", tmp_path, enable_typedal_caching=False)
    try:
        db.define(BulkBare)
        db._adapter.connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 200)
        db.statements = []
        assert len(BulkBare.bulk_insert([{"s": "a"}, {"s": "b"}])) == 2
        assert len([s for s in db.statements if s.startswith("INSERT")]) == 2
    finally:
        db.close()


def test_sqlite_variable_limit_keeps_the_row_by_row_loop(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'vars.db'}", tmp_path, enable_typedal_caching=False)
    try:
        db.define(BulkBare)
        db._adapter.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 5)
        db.statements = []
        assert len(BulkBare.bulk_insert([{"s": "a"}, {"s": "b"}])) == 2
        assert len([s for s in db.statements if s.startswith("INSERT")]) == 2
    finally:
        db.close()


@pytest.mark.parametrize("temp", [False, True])
def test_sqlite_lowercase_on_conflict_with_case_sensitive_like_keeps_row_by_row_loop(
    tmp_path: Path, temp: bool
) -> None:
    db = make_db(f"sqlite://{tmp_path / f'ci_{temp}.db'}", tmp_path, enable_typedal_caching=False)
    try:
        db.executesql("PRAGMA case_sensitive_like = ON;")
        prefix = "CREATE TEMP TABLE" if temp else "CREATE TABLE"
        db.executesql(f"{prefix} bulk_ignoring (id INTEGER PRIMARY KEY, s TEXT UNIQUE on conflict ignore);")
        db.define(BulkIgnoring, migrate=False)
        db.statements = []
        BulkIgnoring.bulk_insert([{"s": "a"}, {"s": "a"}])
        assert len([s for s in db.statements if s.startswith("INSERT")]) == 2
    finally:
        db.close()


def test_postgres_rls_and_missing_regclass_keep_the_row_by_row_loop(bdb: t.Any) -> None:
    if not is_postgres(bdb):
        pytest.skip("PostgreSQL catalog")

    from src.typedal.bulk_insert import _plain_table

    bdb.executesql("ALTER TABLE bulk_thing ENABLE ROW LEVEL SECURITY;")
    try:
        BulkThing.bulk_insert([{"s": "a"}, {"s": "b"}])
        assert len(inserts(bdb)) == 2
    finally:
        bdb.rollback()

    original_rname = bdb.bulk_thing._rname
    bdb.bulk_thing._rname = '"no_such_table_for_regclass"'
    try:
        assert not _plain_table(bdb.bulk_thing, [[(bdb.bulk_thing.s, "a")]])
    finally:
        bdb.bulk_thing._rname = original_rname


@pytest.mark.parametrize("attr", ["_on_insert_error", "_primarykey"])
def test_table_attrs_added_by_before_insert_hook_keep_the_row_by_row_loop(bdb: t.Any, attr: str) -> None:
    def add_attr(_row: t.Any) -> None:
        if not hasattr(bdb.bulk_thing, attr):
            value: t.Any = (lambda *_: 0) if attr == "_on_insert_error" else ("id",)
            setattr(bdb.bulk_thing, attr, value)

    BulkThing.before_insert(add_attr)
    try:
        bulk_insert_rows(bdb.bulk_thing, [{"s": "a"}, {"s": "b"}])
    finally:
        bdb.bulk_thing._before_insert.pop()
        if hasattr(bdb.bulk_thing, attr):
            delattr(bdb.bulk_thing, attr)
    assert len(inserts(bdb)) == 2
