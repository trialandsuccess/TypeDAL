"""Use multi-row INSERT statements for Model.bulk_insert when they match the behaviour of pydal's row-by-row loop."""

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

# row limit per INSERT statement that keeps statements far below any driver or server limit
BATCH_SIZE = 500
# byte limit per INSERT statement when the backend doesn't report its own limit
MAX_SQL_BYTES = 1 << 20

# adapter methods used for inserts. Any instance-level override of these methods is custom.
_INSERT_PATH = ("insert", "bulk_insert", "_insert", "execute", "expand", "fetchall")


# encoders for TypeDAL's own types only inspect the value. Other encoders may do anything once per inserted row.
_PURE_TYPES = (NativeTimestampField, NativePointField, NativeUUIDField)


def _custom_type(field_type: t.Any) -> bool:
    """Check whether the column uses an application's own SQLCustomType."""
    return isinstance(field_type, SQLCustomType) and not any(field_type is own for own in _PURE_TYPES)


def _can_batch(table: Table) -> bool:
    """Check whether a multi-row INSERT gives the same result as pydal's Table.bulk_insert for this table."""
    db = table._db
    adapter = db._adapter
    cls = type(adapter)
    return (
        bool(getattr(adapter.dialect, "update_returning_supported", False))  # RETURNING (TypeDAL's update extension)
        and is_pydal_adapter(cls)
        and cls.insert is SQLAdapter.insert
        and cls.bulk_insert is SQLAdapter.bulk_insert
        and not any(name in vars(adapter) and name != "expand" for name in _INSERT_PATH)
        and type(table).bulk_insert is PydalTable.bulk_insert  # a table_class may override bulk_insert
        and type(table)._fields_and_values_for_insert is PydalTable._fields_and_values_for_insert
        and not _autocommit(adapter.connection)
        and not _custom_handlers(adapter)
        and not any(_custom_type(field.type) for field in table)
        and not hasattr(table, "_on_insert_error")
        and not hasattr(table, "_primarykey")
    )


# PostgreSQL: reject batching if the table can't be found (fail closed), has row-level security, is partitioned, has
# child tables, or runs anything on INSERT. CHECK constraints count because they may call functions.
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

# SQLite: reject batching if the table has a trigger, a conflict clause (ON CONFLICT IGNORE skips rows), a
# self-referencing foreign key, or a default on a column that any row omits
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
    """
    Check that no database action runs per row or per statement on INSERT, so one INSERT behaves like separate INSERTs.
    """
    adapter = table._db._adapter
    # columns every row sets. The database fills in the rest (a default like a timestamp may be evaluated per statement)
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
            return False  # sqlite_master stores unquoted names, and a query over SQLite's limits can't run
        adapter.execute(sql, params)
    else:  # pragma: no cover - only PostgreSQL and SQLite support RETURNING here
        return False
    return not adapter.fetchall()


# built-in execution handlers from TypeDAL and pydal (timing, debug logging, the async blocking guard)
_BUILTIN_HANDLERS = frozenset({TimingHandler, DebugHandler, BlockingAccessHandler})


def _custom_handlers(adapter: t.Any) -> bool:
    """Check for custom execution handlers. A handler that counts or inspects statements would see one per batch."""
    # pydal uses the adapter's copy of the handler list
    return any(handler not in _BUILTIN_HANDLERS for handler in adapter.execution_handlers)


def _autocommit(connection: t.Any) -> bool:
    """
    Check whether each statement commits independently.

    If it does, pydal's loop keeps the rows inserted before a failure.
    """
    if isinstance(connection, sqlite3.Connection) and connection.isolation_level is None:
        return True  # sqlite3's legacy autocommit mode
    return getattr(connection, "autocommit", False) is True


def _only_cache_hooks(table: Table) -> bool:
    """
    Check that all after-insert hooks are TypeDAL cache invalidation hooks. Other hooks receive every row and its id.
    """
    return all(type(hook) is AfterInsertCacheHook for hook in table._after_insert)


def _max_sql_bytes(connection: t.Any) -> int:
    """Return the statement size limit in bytes. Use MAX_SQL_BYTES or the backend's limit if it reports a lower one."""
    if isinstance(connection, sqlite3.Connection):
        return min(MAX_SQL_BYTES, connection.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH))
    return MAX_SQL_BYTES


def _reference(table: Table, row_id: t.Any) -> Reference:
    """The id as pydal's insert returns it."""
    ref = Reference(row_id)
    ref._table, ref._record = table, None
    return ref


def _insert_like_pydal(table: Table, data: list[t.Any], values: list[t.Any]) -> list[t.Any]:
    """
    Finish pydal's Table.bulk_insert after the before-insert hooks.

    Insert rows one at a time, then run the after-insert hooks.
    """
    result = table._db._adapter.bulk_insert(table, values)
    for hook in table._after_insert if result else ():
        for row, row_id in zip(data, result, strict=True):
            hook(row, row_id)
    return t.cast(list[t.Any], result)


_INT_TYPES = frozenset(("integer", "bigint", "id"))
_FLOAT_TYPES = frozenset(("double", "float"))
_STR_TYPES = frozenset(("string", "text"))


def _custom_represent(adapter: SQLAdapter) -> bool:
    """Check whether an application changed how this adapter turns values into SQL."""
    representer = adapter.representer
    return (
        type(adapter).represent is not SQLAdapter.represent
        or "represent" in vars(adapter)
        or type(representer).represent is not Representer.represent
        or not type(representer).__module__.startswith("pydal.")
        # TypeDAL's represent wrapper only handles decimals
        or vars(representer).get("represent") is not vars(representer).get("_typedal_decimal_guard")
    )


def _row_renderer(adapter: SQLAdapter) -> t.Callable[[t.Any], str]:
    """Return a function that renders a row as `(value,value,...)` and can format common scalars directly."""
    expand = adapter.expand

    def render(row_values: t.Any) -> str:
        return "(" + ",".join(expand(value, field.type) for field, value in row_values) + ")"

    if getattr(expand, "__func__", None) is not SQLAdapter._expand or _custom_represent(adapter):
        return render  # custom code sees every value

    # if the test fails, the driver uses different string escaping
    plain_strings = expand("a'b\\c", "string") == "'a''b\\c'"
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
    """Check whether this row requires bound parameters instead of SQL literals (a NUL character, NaN, inf)."""
    return "\x00" in rendered or any(isinstance(value, float) and not math.isfinite(value) for _, value in row_values)


def _statements(table: Table, values: list[t.Any], returning: list[t.Any]) -> t.Iterator[tuple[str, t.Any]]:
    """
    Yield INSERTs in row order as `(sql, None)` for a batch or `("", row)` for a row pydal must insert alone.

    Consecutive rows with the same columns share a statement. If rendering a row fails, yield the preceding rows before
    raising. pydal's row-by-row loop would already have inserted those rows.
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
                size = max_bytes + 1  # treat the row as too large so pydal inserts it alone with parameters
        except Exception:
            if batch:
                yield prefix + ",".join(batch) + suffix, None
            raise

        if row_columns != columns or len(batch) >= BATCH_SIZE or batch_bytes + size > max_bytes:
            if batch:
                yield prefix + ",".join(batch) + suffix, None
            batch, columns = [], row_columns
            # use pydal's quoted names for identifiers and the adapter's escaping for every value
            prefix = f"INSERT INTO {table._rname}({columns}) VALUES "  # noqa: S608
            batch_bytes = len((prefix + suffix).encode())

        if not row_values or batch_bytes + size > max_bytes:
            # INSERT ... DEFAULT VALUES requires its own statement. A row that's too long gets no RETURNING.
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
    Run `table.bulk_insert(items)` with one INSERT per batch.

    Return None without inserting if batching can't match its behaviour.

    Returns parsed `Rows` if the statements return every inserted row and `return_rows` allows it. Otherwise, returns
    what pydal returns. If a row fails, its whole batch fails. The error leaves the transaction to the caller.
    """
    if not _can_batch(table):
        return None

    # match pydal's order. Prepare defaults and computed fields for every row, run all before-insert hooks, insert the
    # rows, then run the after-insert hooks.
    adapter = table._db._adapter
    data = [table._fields_and_values_for_insert(item) for item in items]
    if any(hook(row) for row in data for hook in table._before_insert):
        return 0
    values = [row.op_values() for row in data]
    if (
        not _can_batch(table)  # check again because the before-insert hooks may have changed the table or handlers
        # pydal calls callables right before each insert, and SQL expressions see the rows inserted before them
        or any(callable(value) or isinstance(value, (Expression, Query)) for row in values for _, value in row)
        # with fewer than two rows there is nothing to batch, and querying the table metadata costs more than it saves
        or len(values) < 2
        or not _plain_table(table, values)
    ):
        return _insert_like_pydal(table, data, values)

    # only return ids if a common or tenant filter applies (rows from RETURNING would skip it), if there are collect
    # hooks (which expect a collect()), or if after-insert hooks may change the rows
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
    # (a hook may have been added during insertion, e.g. by an execution handler)
    if want_rows and _only_cache_hooks(table) and len(returned) == len(ids):
        if adapter.dbengine == "sqlite":
            returned.sort(key=lambda row: row[id_index])  # match the order in which SQLite selects the rows
        return parse_returned(adapter, table, returned)
    return ids


def _run_after_insert_hooks(table: Table, data: list[t.Any], ids: list[t.Any]) -> None:
    """Run each hook for every row, as pydal does once all rows are inserted."""
    refs = [_reference(table, row_id) for row_id in ids]
    for hook in table._after_insert:
        inserted = zip(data, refs, strict=True)
        if type(hook) is AfterInsertCacheHook and _dependency_probe_sql(table._db, hook.tablename) is not None:
            # the cache hook ignores the row and a second probe would find nothing left, so one is enough. The exception
            # is when the cache tables have custom hooks or filters, which may treat each invalidation differently.
            hook(*next(inserted))
            continue
        for row, ref in inserted:
            hook(row, ref)
