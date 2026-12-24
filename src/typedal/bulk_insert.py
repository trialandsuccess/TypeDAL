"""Batch `Model.bulk_insert` when a multi-row INSERT matches PyDAL's row-by-row behaviour."""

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
from .pydal_compat import DebugHandler, SQLAdapter, binds_values, from_pydal
from .types import Reference, Rows, Table
from .updates import parse_returned

BATCH_SIZE = 500
MAX_SQL_BYTES = 1 << 20


# TypeDAL's built-in encoders only read the value. Run other encoders row by row because they may have side effects.
_PURE_TYPES = (NativeTimestampField, NativePointField, NativeUUIDField)


def _custom_type(field_type: t.Any) -> bool:
    return isinstance(field_type, SQLCustomType) and not any(field_type is own for own in _PURE_TYPES)


def _can_batch(table: Table) -> bool:
    db = table._db
    adapter = db._adapter
    return (
        bool(getattr(adapter.dialect, "update_returning_supported", False))
        and from_pydal(type(adapter))
        and from_pydal(type(adapter.dialect))
        and type(table).bulk_insert is PydalTable.bulk_insert
        and type(table)._fields_and_values_for_insert is PydalTable._fields_and_values_for_insert
        and not _autocommit(adapter.connection)
        and not _custom_handlers(adapter)
        and not any(_custom_type(field.type) for field in table)
        and not hasattr(table, "_on_insert_error")
        and not hasattr(table, "_primarykey")
    )


# Skip batching if PostgreSQL can't resolve the table or if the table has row-level security, partitions, child tables,
# or logic that runs on INSERT. Even CHECK constraints can call functions.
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

# Skip batching for SQLite tables with triggers, conflict clauses, self-referencing foreign keys, or defaults on columns
# omitted by any row. A clause such as ON CONFLICT IGNORE can skip rows.
_SQLITE_NOT_PLAIN = """
SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ? COLLATE NOCASE
UNION ALL SELECT 1 FROM sqlite_temp_master WHERE type = 'trigger' AND tbl_name = ? COLLATE NOCASE
UNION ALL SELECT 1 FROM sqlite_master
  WHERE type = 'table' AND tbl_name = ? COLLATE NOCASE AND UPPER(sql) LIKE '%ON CONFLICT%'
UNION ALL SELECT 1 FROM sqlite_temp_master
  WHERE type = 'table' AND tbl_name = ? COLLATE NOCASE AND UPPER(sql) LIKE '%ON CONFLICT%'
UNION ALL SELECT 1 FROM pragma_foreign_key_list(?) WHERE "table" = ? COLLATE NOCASE
UNION ALL SELECT 1 FROM pragma_table_info(?) WHERE dflt_value IS NOT NULL AND name NOT IN ({given});"""


_PLAIN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _plain_table(table: Table, values: list[t.Any]) -> bool:
    adapter = table._db._adapter
    # check for defaults on any column a row omits because the database may evaluate a default once per statement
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
            # SQLite stores unquoted names in `sqlite_master`. The lookup also has to fit within SQLite's SQL length and
            # parameter limits.
            return False
        adapter.execute(sql, params)
    else:  # pragma: no cover - only PostgreSQL and SQLite support RETURNING here
        return False
    return not adapter.fetchall()


_BUILTIN_HANDLERS = frozenset({TimingHandler, DebugHandler, BlockingAccessHandler})


def _custom_handlers(adapter: t.Any) -> bool:
    """
    Check for custom execution handlers, which may count or inspect each INSERT.

    Batching gives those handlers one statement per batch.
    """
    return any(handler not in _BUILTIN_HANDLERS for handler in adapter.execution_handlers)


def _autocommit(connection: t.Any) -> bool:
    """
    Check whether each statement commits independently.

    If it does, PyDAL's row-by-row loop keeps the rows it inserted before a failure.
    """
    if isinstance(connection, sqlite3.Connection) and connection.isolation_level is None:
        return True
    return getattr(connection, "autocommit", False) is True


def _only_cache_hooks(table: Table) -> bool:
    return all(type(hook) is AfterInsertCacheHook for hook in table._after_insert)


def _max_sql_bytes(connection: t.Any) -> int:
    if isinstance(connection, sqlite3.Connection):
        return min(MAX_SQL_BYTES, connection.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH))
    return MAX_SQL_BYTES


def _reference(table: Table, row_id: t.Any) -> Reference:
    ref = Reference(row_id)
    ref._table, ref._record = table, None
    return ref


def _insert_like_pydal(table: Table, data: list[t.Any], values: list[t.Any]) -> list[t.Any]:
    result = table._db._adapter.bulk_insert(table, values)
    for hook in table._after_insert if result else ():
        for row, row_id in zip(data, result, strict=True):
            hook(row, row_id)
    return t.cast(list[t.Any], result)


_INT_TYPES = frozenset(("integer", "bigint", "id"))
_FLOAT_TYPES = frozenset(("double", "float"))
_STR_TYPES = frozenset(("string", "text"))


def _row_renderer(adapter: SQLAdapter) -> t.Callable[[t.Any], str]:
    expand = adapter.expand

    def render(row_values: t.Any) -> str:
        return "(" + ",".join(expand(value, field.type) for field, value in row_values) + ")"

    if not from_pydal(type(adapter.representer)):
        return render

    # use the shortcut only if the adapter escapes strings the same way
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
    """Check whether a row needs bound parameters for a NUL character, NaN, or infinity."""
    return "\x00" in rendered or any(isinstance(value, float) and not math.isfinite(value) for _, value in row_values)


def _statements(table: Table, values: list[t.Any], returning: list[t.Any]) -> t.Iterator[tuple[str, t.Any]]:
    """
    Yield inserts in row order: `(sql, None)` for a batch, or `("", row)` for a row PyDAL has to insert alone.

    If a row can't be rendered, yield the rows before it first, because PyDAL's row-by-row loop would have inserted
    them.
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
                # force a single-row insert so PyDAL can bind the row's parameters
                size = max_bytes + 1  # pragma: no cover - only on newer PyDAL
        except Exception:
            if batch:
                yield prefix + ",".join(batch) + suffix, None
            raise

        if row_columns != columns or len(batch) >= BATCH_SIZE or batch_bytes + size > max_bytes:
            if batch:
                yield prefix + ",".join(batch) + suffix, None
            batch, columns = [], row_columns
            # safe to build as a string: PyDAL quotes the names and the adapter escapes the values
            prefix = f"INSERT INTO {table._rname}({columns}) VALUES "  # noqa: S608
            batch_bytes = len((prefix + suffix).encode())

        if not row_values or batch_bytes + size > max_bytes:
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
    Run `table.bulk_insert(items)` with one INSERT per batch when possible.

    Return `None` without inserting if the table is ineligible for batching. Return parsed `Rows` when `return_rows` is
    true and the statements return every inserted row. Otherwise, return the usual PyDAL result. A failed row fails its
    whole batch and leaves the caller to handle the transaction.
    """
    if not _can_batch(table):
        return None

    # PyDAL prepares every row's defaults and computed fields before running any before-insert hooks. It inserts the
    # rows before running any after-insert hooks.
    adapter = table._db._adapter
    data = [table._fields_and_values_for_insert(item) for item in items]
    if any(hook(row) for row in data for hook in table._before_insert):
        return 0
    values = [row.op_values() for row in data]
    if (
        not _can_batch(table)  # check again because the before-insert hooks may have changed the table or handlers
        # Batching could change these values. PyDAL evaluates callables just before inserting each row, and SQL
        # expressions can see rows already inserted.
        or any(callable(value) or isinstance(value, (Expression, Query)) for row in values for _, value in row)
        or len(values) < 2
        or not _plain_table(table, values)
    ):
        return _insert_like_pydal(table, data, values)

    # Return only IDs when `collect()` still needs to apply common or tenant filters, run collect hooks, or fetch rows
    # that after-insert hooks may have changed.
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
    if want_rows and len(returned) == len(ids):
        if adapter.dbengine == "sqlite":
            returned.sort(key=lambda row: row[id_index])
        return parse_returned(adapter, table, returned)
    return ids


def _run_after_insert_hooks(table: Table, data: list[t.Any], ids: list[t.Any]) -> None:
    refs = [_reference(table, row_id) for row_id in ids]
    for hook in table._after_insert:
        inserted = zip(data, refs, strict=True)
        if type(hook) is AfterInsertCacheHook and _dependency_probe_sql(table._db, hook.tablename) is not None:
            # The cache hook ignores the row, so one call clears all matching entries. Custom hooks or filters on the
            # cache tables can change what happens on each call.
            hook(*next(inserted))
            continue
        for row, ref in inserted:
            hook(row, ref)
