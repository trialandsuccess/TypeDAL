"""Instance-local PyDAL adapter and dialect extensions for affected-ID updates (see set_types.UpdateSet)."""

from __future__ import annotations

import types
import typing as t

from pydal.helpers._internals import Dispatcher
from pydal.objects import Expression

from .helpers import first_column, plain_rows
from .pydal_compat import BaseAdapter, PostgresDialect, SQLAdapter, SQLDialect, SQLiteDialect, bound_parameters
from .set_types import UpdateResult, UpdateSet, ids_query, key_fields, key_value
from .types import Field, PrimaryKey, Query, Row, Rows, Table

update_dialects = Dispatcher("update returning dialect")


class UpdateDialect(t.Protocol):
    """Typed interface for the dialect's instance-local UPDATE ... RETURNING extension."""

    update_returning_supported: bool

    def update_returning(self, sql: str, field: str) -> str:
        """Append a RETURNING clause for `field` to an UPDATE statement."""
        ...


class SQLUpdateDialect:
    """Dialect without UPDATE ... RETURNING; IDs are selected before updating."""

    supported = False

    def __init__(self, dialect: SQLDialect):
        """Keep the adapter of the dialect this extension is installed on."""
        self.adapter = dialect.adapter

    def update_returning(self, sql: str, field: str) -> str:
        """Not available on this dialect."""
        raise NotImplementedError("This dialect does not support UPDATE RETURNING")


class PostgreUpdateDialect(SQLUpdateDialect):
    """PostgreSQL returns the updated rows' keys in the UPDATE itself."""

    supported = True

    def update_returning(self, sql: str, field: str) -> str:
        """Append `RETURNING field` to the UPDATE statement."""
        return sql.rstrip().removesuffix(";") + f" RETURNING {field};"


class SQLiteUpdateDialect(PostgreUpdateDialect):
    """SQLite has the same RETURNING syntax, from version 3.35 on."""

    def __init__(self, dialect: SQLDialect):
        """Enable RETURNING only when the linked SQLite library supports it."""
        super().__init__(dialect)
        self.supported = getattr(self.adapter.driver, "sqlite_version_info", (0,)) >= (3, 35, 0)


# Plain calls rather than decorators: newer PyDAL annotates `register_for` as returning `type`.
update_dialects.register_for(SQLDialect)(SQLUpdateDialect)
update_dialects.register_for(PostgresDialect)(PostgreUpdateDialect)
update_dialects.register_for(SQLiteDialect)(SQLiteUpdateDialect)


def _returning_update(
    adapter: SQLAdapter, table: Table, query: Query | None, fields: list[tuple[Field, t.Any]], returning: list[Field]
) -> list[t.Any]:
    """Run `UPDATE ... RETURNING` and return the raw rows, for dialects with `update_returning_supported`."""
    dialect = t.cast(UpdateDialect, adapter.dialect)
    update = adapter._update(table, query, fields)
    sql = dialect.update_returning(update, ", ".join(field._rname for field in returning))
    # appending RETURNING turns PyDAL's parameterized SQL into a plain str, so pass its parameters on explicitly:
    adapter.execute(sql, *bound_parameters(update))
    return t.cast(list[t.Any], adapter.fetchall())


def parse_returned(adapter: SQLAdapter, table: Table, returned: list[t.Any]) -> Rows:
    """Parse raw rows holding every column of `table` (from a RETURNING clause) into PyDAL Rows."""
    columns = list(table)
    colnames = [f"{table._tablename}.{field.name}" for field in columns]
    return t.cast(Rows, adapter.parse(returned, columns, colnames))


def update_returning_row(
    adapter: SQLAdapter, table: Table, query: Query | None, fields: list[tuple[Field, t.Any]]
) -> Row | None:
    """Update and read the row back in one statement; only for dialects with UPDATE ... RETURNING."""
    returned = _returning_update(adapter, table, query, fields, list(table))
    return parse_returned(adapter, table, returned).first() if returned else None


def _restrict_to_ids(table: Table, query: Query | None, ids: list[t.Any]) -> Query:
    """Narrow `query` to exactly the rows in `ids`, keeping whether it bypasses common filters."""
    if query is None:
        return ids_query(table, ids)
    restricted = query & ids_query(table, ids)
    restricted.ignore_common_filters = query.ignore_common_filters
    return restricted


def can_lock_rows(adapter: BaseAdapter) -> bool:
    """
    Return True when `SELECT ... FOR UPDATE` works on this database.

    PyDAL's SQLite `for_update` opens a new transaction and emits invalid FOR UPDATE syntax, so not there.
    """
    return bool(adapter.can_select_for_update) and adapter.dbengine not in {"sqlite", "spatialite"}


def _new_keys(keys: list[Field], rows: Rows, changes: dict[str, t.Any], ids: list[PrimaryKey]) -> list[PrimaryKey]:
    """The primary keys after the update, for rows selected with every expression that `changes` a key."""
    if not any(key.name in changes for key in keys):
        return ids

    def value(row: Row, key: Field) -> t.Any:
        new = changes.get(key.name, key)
        # the driver returns keys as ints, whatever type the caller passed
        return row[new] if isinstance(new, Expression) else int(new) if key.type in ("id", "integer") else new

    return [key_value(keys, [value(row, key) for key in keys]) for row in rows]


def _update_with_ids(
    adapter: SQLAdapter, table: Table, query: Query | None, fields: list[tuple[Field, t.Any]]
) -> UpdateResult:
    keys = key_fields(table)
    if t.cast(UpdateDialect, adapter.dialect).update_returning_supported:
        try:
            returned = _returning_update(adapter, table, query, fields, keys)
        except Exception as error:
            # like PyDAL's own adapter.update: a table can handle a failing UPDATE itself
            if not hasattr(table, "_on_update_error"):
                raise
            return UpdateResult(t.cast(t.Callable[..., int], table._on_update_error)(table, query, fields, error), [])
        ids: list[PrimaryKey] = [row[0] for row in returned] if len(keys) == 1 else [tuple(row) for row in returned]
        return UpdateResult(len(ids), ids)

    # Without RETURNING: lock the matching rows where the backend can (MySQL), then restrict the
    # UPDATE to exactly those keys, so rows changed in between are neither updated nor reported.
    changes = {field.name: value for field, value in fields}
    computed = [changes[key.name] for key in keys if isinstance(changes.get(key.name), Expression)]
    rows = adapter.db(query).select(*keys, *computed, for_update=can_lock_rows(adapter))
    ids = [key_value(keys, [row[field] for field in keys]) for row in rows]
    if not ids:
        return UpdateResult(0, [])
    count = adapter.update(table, _restrict_to_ids(table, query, ids), fields)
    # MySQL's rowcount leaves out rows that already had the new values, but they did match.
    # With an error handler, 0 can also mean that the update failed.
    if not count and hasattr(table, "_on_update_error"):
        return UpdateResult(count, [])
    return UpdateResult(count, _new_keys(keys, rows, changes, ids))


def _delete_with_ids(adapter: SQLAdapter, rows: UpdateSet, table: Table) -> list[PrimaryKey]:
    keys = key_fields(table)
    query = t.cast(Query, rows.query)
    if adapter.dbengine == "postgres" and type(adapter).delete is SQLAdapter.delete:
        delete = adapter._delete(table, query)
        sql = t.cast(UpdateDialect, adapter.dialect).update_returning(delete, ", ".join(key._rname for key in keys))
        adapter.execute(sql, *bound_parameters(delete))
        return [key_value(keys, row) for row in adapter.fetchall()]

    # Same as for updates: lock the rows, then delete exactly those.
    lock = can_lock_rows(adapter)
    if len(keys) == 1 and plain_rows(rows):
        ids = t.cast(list[PrimaryKey], rows.select(*keys, processor=first_column, for_update=lock))
    else:
        ids = [key_value(keys, [row[key] for key in keys]) for row in rows.select(*keys, for_update=lock)]
    if lock and not ids:
        return []
    # without locks (SQLite), PyDAL's own delete also has to cascade, so leave the query as it is
    return ids if adapter.delete(table, _restrict_to_ids(table, query, ids) if lock else query) else []


def install_update(adapter: BaseAdapter) -> None:
    """Extend this adapter and its dialect with `update_with_ids`, without touching PyDAL's global registrations."""
    if not isinstance(adapter.dialect, SQLDialect):
        return
    extension = update_dialects.get_for(adapter.dialect)
    setattr(adapter.dialect, "update_returning_supported", extension.supported)
    setattr(adapter.dialect, "update_returning", types.MethodType(type(extension).update_returning, adapter.dialect))
    setattr(adapter, "update_with_ids", types.MethodType(_update_with_ids, adapter))
    setattr(adapter, "delete_with_ids", types.MethodType(_delete_with_ids, adapter))
