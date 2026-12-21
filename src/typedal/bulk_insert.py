"""Multi-row INSERT statements for Model.bulk_insert, where they do what pydal's row-by-row loop does."""

import re
import sqlite3
import typing as t

from pydal import SQLCustomType
from pydal.adapters.base import DebugHandler, SQLAdapter
from pydal.helpers.classes import TimingHandler
from pydal.objects import Expression, Query
from pydal.objects import Table as PydalTable

from .asynchronous import BlockingAccessHandler
from .caching import AfterInsertCacheHook, _dependency_probe_sql
from .types import Reference, Table

# rows per INSERT statement; keeps statements far below any driver or server limit
BATCH_SIZE = 500
# bytes per INSERT statement where the backend doesn't tell its own limit
MAX_SQL_BYTES = 1 << 20

# adapter methods an insert goes through; an instance-level override of any of them is custom
_INSERT_PATH = ("insert", "bulk_insert", "_insert", "execute", "expand", "fetchall")


def _can_batch(table: Table) -> bool:
    """Whether a multi-row INSERT gives the same result as pydal's Table.bulk_insert for this table."""
    db = table._db
    adapter = db._adapter
    cls = type(adapter)
    return (
        bool(getattr(adapter.dialect, "update_returning_supported", False))  # RETURNING (TypeDAL's update extension)
        and cls.__module__.startswith("pydal.adapters.")
        and cls.insert is SQLAdapter.insert
        and cls.bulk_insert is SQLAdapter.bulk_insert
        and not any(name in vars(adapter) and name != "expand" for name in _INSERT_PATH)
        and type(table).bulk_insert is PydalTable.bulk_insert  # a table_class may do its own thing
        and type(table)._fields_and_values_for_insert is PydalTable._fields_and_values_for_insert
        and not _autocommit(adapter.connection)
        and not _custom_handlers(adapter)
        and not any(isinstance(field.type, SQLCustomType) for field in table)  # encoders run per row in pydal
        and not hasattr(table, "_on_insert_error")
        and not hasattr(table, "_primarykey")
        and _only_cache_hooks(table)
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


def bulk_insert_ids(table: Table, items: t.Iterable[dict[str, t.Any]]) -> list[t.Any] | int | None:
    """`table.bulk_insert(items)` with one INSERT per batch of rows; None (nothing done) when it can't do the same."""
    # pydal's order: defaults and computed fields for every row, all before-insert hooks, the inserts, the after hooks
    # a row that fails makes its whole batch fail (accepted: the error leaves the transaction to the caller)
    if not _can_batch(table):
        return None

    adapter = table._db._adapter
    data = [table._fields_and_values_for_insert(item) for item in items]
    if any(hook(row) for row in data for hook in table._before_insert):
        return 0
    values = [row.op_values() for row in data]
    if (
        not _only_cache_hooks(table)
        or _autocommit(adapter.connection)
        or _custom_handlers(adapter)
        or hasattr(table, "_on_insert_error")
        or hasattr(table, "_primarykey")
        # pydal calls callables right before each insert, and SQL expressions see the rows inserted before them
        or any(callable(value) or isinstance(value, (Expression, Query)) for row in values for _, value in row)
        # fewer than two rows: nothing to batch, and asking the database about the table costs more than it saves
        or len(values) < 2
        or not _plain_table(table, values)  # after the hooks, which may change the table or handlers
    ):
        # a before-insert hook or a value needs pydal's loop, or it is as fast: finish exactly as pydal does
        return _insert_like_pydal(table, data, values)

    prefix = f"INSERT INTO {table._rname}"
    suffix = f" RETURNING {table._id._rname};"
    max_bytes = _max_sql_bytes(adapter.connection)
    ids: list[t.Any] = []
    batch: list[str] = []
    batch_columns = ""
    batch_bytes = 0

    def flush() -> None:
        if batch:
            # identifiers are pydal's quoted names and every value went through the adapter's own escaping (expand)
            adapter.execute(f"{prefix}({batch_columns}) VALUES {','.join(batch)}{suffix}")
            ids.extend(row[0] for row in adapter.fetchall())
            batch.clear()

    for row_values in values:
        if not row_values:  # INSERT ... DEFAULT VALUES can't share a statement
            flush()
            ids.append(adapter.insert(table, row_values))
            continue
        columns = ",".join(field._rname for field, _ in row_values)
        try:
            rendered = "(" + ",".join(adapter.expand(value, field.type) for field, value in row_values) + ")"
            size = len(rendered.encode()) + 1
        except Exception:
            flush()  # pydal's loop has inserted the rows before the one that can't be converted
            raise
        if columns != batch_columns or len(batch) >= BATCH_SIZE or batch_bytes + size > max_bytes:
            flush()
            batch_columns = columns
            batch_bytes = len(f"{prefix}({columns}) VALUES {suffix}".encode())
            if batch_bytes + size > max_bytes:  # too long even on its own: pydal's own INSERT, without RETURNING
                ids.append(adapter.insert(table, row_values))
                batch_columns = ""
                continue
        batch.append(rendered)
        batch_bytes += size
    flush()

    if not _only_cache_hooks(table):
        # a hook was added while inserting (e.g. by an execution handler): every hook gets every row, as in pydal
        refs = [_reference(table, row_id) for row_id in ids]
        for hook in table._after_insert:
            for row, ref in zip(data, refs, strict=True):
                hook(row, ref)
        return ids
    for hook in table._after_insert:
        if _dependency_probe_sql(table._db, t.cast(AfterInsertCacheHook, hook).tablename) is None:
            # customised cache tables (hooks, filters) may treat each invalidation differently: one per row
            for row, row_id in zip(data, ids, strict=True):
                hook(row, row_id)
        else:
            # the cache hook ignores the row and a repeat finds nothing left: once per call, so one cache probe
            hook(data[0], ids[0])
    return ids
