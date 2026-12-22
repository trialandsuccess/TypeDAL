"""Multi-row INSERT statements for Model.bulk_insert, where they do what pydal's row-by-row loop does."""

import math
import re
import sqlite3
import typing as t

from pydal import SQLCustomType
from pydal.helpers.classes import TimingHandler
from pydal.objects import Expression, Query
from pydal.objects import Table as PydalTable

from .asynchronous import BlockingAccessHandler
from .caching import AfterInsertCacheHook, _dependency_probe_sql
from .fields import NativePointField, NativeTimestampField, NativeUUIDField
from .pydal_compat import DebugHandler, Representer, SQLAdapter, binds_values, is_pydal_adapter
from .types import Reference, Rows, Table
from .updates import parse_returned

# rows per INSERT statement; keeps statements far below any driver or server limit
BATCH_SIZE = 500
# bytes per INSERT statement where the backend doesn't tell its own limit
MAX_SQL_BYTES = 1 << 20

# adapter methods an insert goes through; an instance-level override of any of them is custom
_INSERT_PATH = ("insert", "bulk_insert", "_insert", "execute", "expand", "fetchall")


# encoders of TypeDAL's own types only look at the value; another one may do anything, once per inserted row
_PURE_TYPES = (NativeTimestampField, NativePointField, NativeUUIDField)


def _custom_type(field_type: t.Any) -> bool:
    """Whether this column has an application's own SQLCustomType."""
    return isinstance(field_type, SQLCustomType) and not any(field_type is own for own in _PURE_TYPES)


def _can_batch(table: Table) -> bool:
    """Whether a multi-row INSERT gives the same result as pydal's Table.bulk_insert for this table."""
    db = table._db
    adapter = db._adapter
    cls = type(adapter)
    return (
        bool(getattr(adapter.dialect, "update_returning_supported", False))  # RETURNING (TypeDAL's update extension)
        and is_pydal_adapter(cls)
        and cls.insert is SQLAdapter.insert
        and cls.bulk_insert is SQLAdapter.bulk_insert
        and not any(name in vars(adapter) and name != "expand" for name in _INSERT_PATH)
        and type(table).bulk_insert is PydalTable.bulk_insert  # a table_class may do its own thing
        and type(table)._fields_and_values_for_insert is PydalTable._fields_and_values_for_insert
        and not _autocommit(adapter.connection)
        and not _custom_handlers(adapter)
        and not any(_custom_type(field.type) for field in table)
        and not hasattr(table, "_on_insert_error")
        and not hasattr(table, "_primarykey")
    )


# PostgreSQL: the table isn't found (fail closed), has row-level security, is partitioned or has child tables, or
# something on the table runs on INSERT; CHECK constraints count too, since they may call functions
_PG_NOT_PLAIN = """
SELECT 1 WHERE pg_catalog.to_regclass(%s) IS NULL
UNION ALL
SELECT 1 FROM pg_catalog.pg_class c WHERE c.oid = pg_catalog.to_regclass(%s) AND (
  c.relkind <> 'r'
  OR c.relrowsecurity
  OR EXISTS (SELECT 1 FROM pg_catalog.pg_inherits WHERE inhparent = c.oid)
  OR EXISTS (SELECT 1 FROM pg_catalog.pg_trigger WHERE tgrelid = c.oid AND NOT tgisinternal AND tgtype & 4 <> 0)
  OR EXISTS (SELECT 1 FROM pg_catalog.pg_rewrite WHERE ev_class = c.oid AND ev_type = '3')
  OR EXISTS (
    SELECT 1 FROM pg_catalog.pg_constraint
    WHERE conrelid = c.oid AND (contype = 'c' OR (contype = 'f' AND confrelid = c.oid))
  )
  OR EXISTS (
    SELECT 1 FROM pg_catalog.pg_attrdef d
    JOIN pg_catalog.pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
    WHERE d.adrelid = c.oid AND NOT a.attname = ANY(%s)
  )
);"""

# SQLite: a trigger on the table, a conflict clause (ON CONFLICT IGNORE skips rows), a foreign key to itself,
# or a default on a column the rows leave out
_SQLITE_NOT_PLAIN = """
SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ? COLLATE NOCASE
UNION ALL SELECT 1 FROM sqlite_temp_master WHERE type = 'trigger' AND tbl_name = ? COLLATE NOCASE
UNION ALL SELECT 1 FROM sqlite_master
  WHERE type = 'table' AND tbl_name = ? COLLATE NOCASE AND UPPER(sql) LIKE '%ON CONFLICT%'
UNION ALL SELECT 1 FROM sqlite_temp_master
  WHERE type = 'table' AND tbl_name = ? COLLATE NOCASE AND UPPER(sql) LIKE '%ON CONFLICT%'
UNION ALL SELECT 1 FROM pragma_foreign_key_list(?) WHERE "table" = ? COLLATE NOCASE
UNION ALL SELECT 1 FROM pragma_table_info(?) WHERE dflt_value IS NOT NULL AND name NOT IN ({given});"""


# a table name SQLite stores as written (a custom rname may carry its own quotes)
_PLAIN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _plain_table(table: Table, values: list[t.Any]) -> bool:
    """Whether nothing in the database runs per row or per statement on INSERT, so one statement acts as many."""
    adapter = table._db._adapter
    # columns every row sets; the database fills in the others (a default may be per statement, e.g. a timestamp)
    given = set.intersection(*({field._raw_rname for field, _ in row} for row in values))
    given.add(table._id._raw_rname)
    if adapter.dbengine == "postgres":
        adapter.execute(_PG_NOT_PLAIN, (table._rname, table._rname, sorted(given)))
    elif isinstance(adapter.connection, sqlite3.Connection):
        name = table._raw_rname
        sql = _SQLITE_NOT_PLAIN.format(given=",".join("?" * len(given)))
        params = (name,) * 7 + tuple(sorted(given))
        if (
            not _PLAIN_NAME.fullmatch(name)
            or len(sql) > _max_sql_bytes(adapter.connection)
            or len(params) > adapter.connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
        ):
            return False  # a quoted name isn't what sqlite_master stores; a query that doesn't fit can't be asked
        adapter.execute(sql, params)
    else:  # pragma: no cover - only PostgreSQL and SQLite support RETURNING here
        return False
    return not adapter.fetchall()


# execution handlers TypeDAL and pydal bring themselves (timing, debug logging, the async blocking guard)
_BUILTIN_HANDLERS = frozenset({TimingHandler, DebugHandler, BlockingAccessHandler})


def _custom_handlers(adapter: t.Any) -> bool:
    """Whether another execution handler runs: it may count or inspect statements, and would see one per batch."""
    return any(handler not in _BUILTIN_HANDLERS for handler in adapter.execution_handlers)  # pydal runs this copy


def _autocommit(connection: t.Any) -> bool:
    """Whether each statement commits on its own, so pydal's loop would keep the rows before a failing one."""
    if isinstance(connection, sqlite3.Connection) and connection.isolation_level is None:
        return True  # sqlite3's legacy autocommit mode
    return getattr(connection, "autocommit", False) is True


def _only_cache_hooks(table: Table) -> bool:
    """Whether TypeDAL's cache invalidation is the only after-insert hook (others get every row with its id)."""
    return all(type(hook) is AfterInsertCacheHook for hook in table._after_insert)


def _max_sql_bytes(connection: t.Any) -> int:
    """The longest statement to send, in bytes: the backend's own limit where it tells, else MAX_SQL_BYTES."""
    if isinstance(connection, sqlite3.Connection):
        return min(MAX_SQL_BYTES, connection.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH))
    return MAX_SQL_BYTES


def _reference(table: Table, row_id: t.Any) -> Reference:
    """The id as pydal's insert returns it."""
    ref = Reference(row_id)
    ref._table, ref._record = table, None
    return ref


def _insert_like_pydal(table: Table, data: list[t.Any], values: list[t.Any]) -> list[t.Any]:
    """The rest of pydal's Table.bulk_insert after its before-insert hooks: insert row by row, then the after hooks."""
    result = table._db._adapter.bulk_insert(table, values)
    for hook in table._after_insert if result else ():
        for row, row_id in zip(data, result, strict=True):
            hook(row, row_id)
    return t.cast(list[t.Any], result)


_INT_TYPES = frozenset(("integer", "bigint", "id"))
_FLOAT_TYPES = frozenset(("double", "float"))
_STR_TYPES = frozenset(("string", "text"))


def _custom_represent(adapter: SQLAdapter) -> bool:
    """Whether an application changed how this adapter turns values into SQL."""
    representer = adapter.representer
    return (
        type(adapter).represent is not SQLAdapter.represent
        or "represent" in vars(adapter)
        or type(representer).represent is not Representer.represent
        or not type(representer).__module__.startswith("pydal.")
        # TypeDAL wraps it as well, which only concerns decimals
        or vars(representer).get("represent") is not vars(representer).get("_typedal_decimal_guard")
    )


def _row_renderer(adapter: SQLAdapter) -> t.Callable[[t.Any], str]:
    """A function that renders a row as `(value,value,...)`, formatting common scalars itself."""
    expand = adapter.expand

    def render(row_values: t.Any) -> str:
        return "(" + ",".join(expand(value, field.type) for field, value in row_values) + ")"

    if getattr(expand, "__func__", None) is not SQLAdapter._expand or _custom_represent(adapter):
        return render  # custom code sees every value

    plain_strings = expand("a'b\\c", "string") == "'a''b\\c'"  # else the driver escapes in its own way
    true, false = expand(True, "boolean"), expand(False, "boolean")
    isfinite = math.isfinite

    def render_scalars(row_values: t.Any) -> str:
        parts: list[str] = []
        for field, value in row_values:
            value_type, field_type = type(value), field.type
            if value is None:
                sql = "NULL"
            elif value_type is int and (
                field_type in _INT_TYPES or (type(field_type) is str and field_type.startswith("reference "))
            ):
                sql = str(value)
            elif value_type is str and plain_strings and field_type in _STR_TYPES and "\x00" not in value:
                sql = "'" + value.replace("'", "''") + "'"
            elif value_type is float and field_type in _FLOAT_TYPES and isfinite(value):
                sql = str(value)
            elif value_type is bool and field_type == "boolean":
                sql = true if value else false
            else:
                sql = expand(value, field_type)
            parts.append(sql)
        return "(" + ",".join(parts) + ")"

    return render_scalars


def _needs_binding(row_values: t.Any, rendered: str) -> bool:
    """Whether the database accepts this row as parameters, but not written out as SQL (a NUL character, NaN, inf)."""
    return "\x00" in rendered or any(isinstance(value, float) and not math.isfinite(value) for _, value in row_values)


def _statements(table: Table, values: list[t.Any], returning: list[t.Any]) -> t.Iterator[tuple[str, t.Any]]:
    """
    The INSERTs for these rows, in order: `(sql, None)` for a batch, `("", row)` for a row pydal has to insert alone.

    Consecutive rows with the same columns share a statement. A row that can't be rendered raises after the rows
    before it have been handed out, as pydal's loop has inserted those by then.
    """
    adapter = table._db._adapter
    render = _row_renderer(adapter)
    max_bytes = _max_sql_bytes(adapter.connection)
    pydal_binds = binds_values(adapter)
    suffix = f" RETURNING {','.join(field._rname for field in returning)};"
    prefix = columns = ""
    batch: list[str] = []
    batch_bytes = 0

    for row_values in values:
        try:
            row_columns = ",".join(field._rname for field, _ in row_values)
            rendered = render(row_values)
            size = (len(rendered) if rendered.isascii() else len(rendered.encode())) + 1
            if pydal_binds and _needs_binding(row_values, rendered):
                size = max_bytes + 1  # as if it doesn't fit: pydal inserts it alone, with parameters
        except Exception:
            if batch:
                yield prefix + ",".join(batch) + suffix, None
            raise

        if row_columns != columns or len(batch) >= BATCH_SIZE or batch_bytes + size > max_bytes:
            if batch:
                yield prefix + ",".join(batch) + suffix, None
            batch, columns = [], row_columns
            # identifiers are pydal's quoted names and every value went through the adapter's own escaping
            prefix = f"INSERT INTO {table._rname}({columns}) VALUES "  # noqa: S608
            batch_bytes = len((prefix + suffix).encode())

        if not row_values or batch_bytes + size > max_bytes:
            # INSERT ... DEFAULT VALUES can't share a statement; a row that is too long gets no RETURNING
            yield "", row_values
            continue
        batch.append(rendered)
        batch_bytes += size

    if batch:
        yield prefix + ",".join(batch) + suffix, None


def bulk_insert_rows(
    table: Table, items: t.Iterable[dict[str, t.Any]], return_rows: bool = True
) -> Rows | list[t.Any] | int | None:
    """
    `table.bulk_insert(items)` with one INSERT per batch of rows; None (nothing done) when it can't do the same.

    Returns the inserted rows as parsed `Rows` when the statements returned them all (and `return_rows` allows it),
    otherwise what pydal returns.
    A row that fails makes its whole batch fail (accepted: the error leaves the transaction to the caller).
    """
    if not _can_batch(table):
        return None

    # pydal's order: defaults and computed fields for every row, all before-insert hooks, the inserts, the after hooks
    adapter = table._db._adapter
    data = [table._fields_and_values_for_insert(item) for item in items]
    if any(hook(row) for row in data for hook in table._before_insert):
        return 0
    values = [row.op_values() for row in data]
    if (
        not _can_batch(table)  # again: the before-insert hooks may have changed the table or handlers
        # pydal calls callables right before each insert, and SQL expressions see the rows inserted before them
        or any(callable(value) or isinstance(value, (Expression, Query)) for row in values for _, value in row)
        # fewer than two rows: nothing to batch, and asking the database about the table costs more than it saves
        or len(values) < 2
        or not _plain_table(table, values)
    ):
        return _insert_like_pydal(table, data, values)

    # rows from RETURNING would skip a common or tenant filter, collect hooks expect a collect(), and after-insert
    # hooks may change the rows: only ids then
    db = table._db
    want_rows = (
        return_rows
        and not table._common_filter
        and db._request_tenant not in table.fields
        and not db._before_collect
        and not db._after_collect
        and _only_cache_hooks(table)
    )
    returning = list(table) if want_rows else [table._id]
    id_index = next(idx for idx, field in enumerate(returning) if field.name == table._id.name)
    returned: list[tuple[t.Any, ...]] = []
    ids: list[t.Any] = []
    for sql, single_row in _statements(table, values, returning):
        if sql:
            adapter.execute(sql)
            rows = adapter.fetchall()
            returned.extend(rows)
            ids.extend(row[id_index] for row in rows)
        else:
            ids.append(adapter.insert(table, single_row))

    _run_after_insert_hooks(table, data, ids)
    # (a hook can have been added while inserting, e.g. by an execution handler)
    if want_rows and _only_cache_hooks(table) and len(returned) == len(ids):
        if adapter.dbengine == "sqlite":
            returned.sort(key=lambda row: row[id_index])  # the order SQLite selects them in
        return parse_returned(adapter, table, returned)
    return ids


def _run_after_insert_hooks(table: Table, data: list[t.Any], ids: list[t.Any]) -> None:
    """Run each hook for every row, as pydal does once all rows are inserted."""
    refs = [_reference(table, row_id) for row_id in ids]
    for hook in table._after_insert:
        inserted = zip(data, refs, strict=True)
        if type(hook) is AfterInsertCacheHook and _dependency_probe_sql(table._db, hook.tablename) is not None:
            # the cache hook ignores the row and a repeat finds nothing left, so one cache probe is enough (unless the
            # cache tables are customised with hooks or filters, which may treat each invalidation differently)
            hook(*next(inserted))
            continue
        for row, ref in inserted:
            hook(row, ref)
