"""
Contains base functionality related to Tables.
"""

from __future__ import annotations

import copy
import csv
import datetime as dt
import decimal
import enum
import functools
import json
import types
import typing as t
import uuid
import weakref

import pydal
from pydal._globals import DEFAULT
from pydal.helpers.classes import SQLALL, RecordDeleter, RecordUpdater, SQLCallableList
from pydal.objects import LazySet

from .asynchronous import run_async
from .constants import JOIN_OPTIONS
from .core import TypeDAL
from .helpers import all_dict, classproperty, filter_out, throw, to_snake
from .pydal_compat import inline_sql
from .serializers import as_json
from .set_types import match_fields
from .types import (
    AffectedSet,
    AnyCallable,
    AnyDict,
    Condition,
    Expression,
    Field,
    OnQuery,
    OpRow,
    OrderBy,
    Permissions,
    Query,
    QueryLike,
    Reference,
    Row,
    SelectKwargs,
    Set,
    T_MetaInstance,
    T_Query,
    Table,
    UpsertHookPolicy,
    UpsertKey,
    merge_permissions,
    permission_allowed,
    require_permission,
)
from .upsert import HookRegistration, check_before_hooks, execute_upsert, register_before_hook, validate_upsert

if t.TYPE_CHECKING:
    from .relationships import Relationship
    from .rows import PaginatedRows, TypedRows


def reorder_fields(
    table: Table,
    fields: t.Iterable[str | TypedField[t.Any] | Field],
    keep_others: bool = True,
) -> None:
    """
    Reorder fields of a pydal table.

    Args:
        table: The pydal table object (e.g., db.mytable).
        fields: List of field names (str) or Field objects in desired order.
        keep_others (bool):
            - True (default): keep other fields at the end, in their original order.
            - False: remove other fields (only keep what's specified).
    """
    # Normalize input to field names
    desired = [f.name if isinstance(f, (TypedField, Field)) else str(f) for f in fields]

    new_order = [f for f in desired if f in table._fields]

    if keep_others:
        # Start with desired fields, then append the rest
        new_order.extend(f for f in table._fields if f not in desired)

    table._fields = t.cast(SQLCallableList, new_order)


def attach_joined(record: _TypedTable | Row, name: str, value: t.Any) -> None:
    """
    Set the initial value of a joined relationship.

    If the relationship shares a reference column's name, keep the stored id or ids in the row so `update_record()`
    writes those ids.
    """
    row = record.__dict__.get("_row") if isinstance(record, _TypedTable) else None
    if row is None or name not in row.__dict__:
        record[name] = value
        return

    stored = row.__dict__[name]
    record[name] = value
    row.__dict__[name] = stored
    record.__dict__.setdefault("_joined", {})[name] = [] if isinstance(value, list) else None


def append_joined(record: _TypedTable | Row, name: str, value: t.Any) -> None:
    """Append a record to a joined relationship's list after `attach_joined`."""
    record[name].append(value)
    joined = record.__dict__.get("_joined")
    if joined and joined.get(name) is not None:
        joined[name].append(int(value))


def _store_changed_lists(record: _TypedTable, row: Row, joined: dict[str, list[int] | None]) -> None:
    """
    Update the row's ids to reflect in-place changes to a joined list (`post.tags.append(tag)`).

    Preserve ids the join left out of the list.
    """
    for name, before in joined.items():
        records, stored = record.__dict__.get(name), row.__dict__[name]
        if before is None or records is stored or not isinstance(records, list):
            # skip single records and replaced lists because assignment already updated the row
            continue

        ids = [int(related) for related in records]
        if ids == before:
            continue

        left_out = {int(idx) for idx in stored or ()}.difference(before)
        if left_out:
            kept = [int(idx) for idx in stored if int(idx) in left_out or int(idx) in ids]
            row.__dict__[name] = kept + [idx for idx in ids if idx not in kept]
        else:
            row.__dict__[name] = ids
        joined[name] = ids


def alias_table(table: Table, alias: str) -> Table:
    """
    Return `table.with_alias(alias)` with the current common filter and tenant from `table`.

    PyDAL caches each alias until the next commit or rollback and reuses it when the name is used again. Joined
    relationships reuse aliases automatically, so a cached alias would still filter by its original tenant.
    """
    aliased = table.with_alias(alias)
    if aliased is table or aliased is vars(table._db).get(alias):
        # PyDAL returns the table itself when a table already has the requested alias name
        return aliased

    if getattr(aliased, "_typedal_source", table) is not table:
        # the table was redefined after this alias was created
        delattr(table._db._aliased_tables, alias)
        aliased = table.with_alias(alias)
    setattr(aliased, "_typedal_source", table)

    tenant = table._db._request_tenant
    if tenant in table.fields:
        aliased[tenant].default = table[tenant].default

    if common_filter := table._common_filter:
        # rewrite the filter to reference the alias in place of the source table
        names = {table._tablename: aliased}
        aliased._common_filter = lambda query: _rewrite_tables(common_filter(query), names)
    else:
        aliased._common_filter = None

    return aliased


def lookup_row(table: Table, values: AnyDict) -> Row | None:
    """Return the first row matching these values. `table(**values)` would interpret a column named `key` as the id."""
    if "key" not in values or "key" not in table.fields:
        return table(**values)
    options = {name: value for name, value in values.items() if name in ("_orderby", "_for_update")}
    fields = ((getattr(table, name), value) for name, value in values.items() if name not in options)
    return table(match_fields(fields), **options)


# store database bindings on the model independently of its current or former pydal table
_MODEL_BINDINGS = frozenset(("_db", "_table", "_relationships", "_upsert_hook_registrations"))


class TableMeta(type):
    """
    This metaclass contains functionality on table classes, that doesn't exist on its instances.

    Example:
        class MyTable(TypedTable):
            some_field: TypedField[int]

    MyTable.update_or_insert(...) # should work

    MyTable.some_field # -> Field, can be used to query etc.

    row = MyTable.first() # returns instance of MyTable

    # row.update_or_insert(...) # shouldn't work!

    row.some_field # -> int, with actual data

    """

    id: "TypedField[int]"  # class access; instance access is declared on _TypedTable

    # set up by db.define:
    # _db: TypeDAL | None = None
    # _table: Table | None = None
    _db: TypeDAL | None = None
    _table: Table | None = None
    _relationships: dict[str, Relationship[t.Any]] | None = None
    _permissions: Permissions | None = None
    _upsert_hook_registrations: list[HookRegistration]
    _singular: str
    _plural: str

    #########################
    # TypeDAL custom logic: #
    #########################

    def __set_internals__(
        self,
        db: pydal.DAL,
        table: Table,
        relationships: dict[str, Relationship[t.Any]],
        permissions: Permissions | None = None,
    ) -> None:
        """
        Store the related database and pydal table for later usage.
        """
        self._db = db
        self._table = table
        self._relationships = relationships
        self._permissions = merge_permissions(permissions)
        self._upsert_hook_registrations = []

    def _borrow(self, db: TypeDAL, table: Table, permissions: Permissions | None) -> None:
        """
        Bind a collect_into target to another model's table, or move the target to the same table in another database.

        Set attributes directly because __setattr__ would copy the target's permissions to that table.
        """
        type.__setattr__(self, "_relationships", self._relationships or {})
        type.__setattr__(self, "_permissions", merge_permissions(permissions))
        type.__setattr__(self, "_upsert_hook_registrations", [])
        type.__setattr__(self, "_db", db)
        type.__setattr__(self, "_table", table)

    def unbind(self) -> None:
        """Remove the database bindings created by `db.define`."""
        for value in self.__dict__.values():
            if isinstance(value, TypedField):
                value.unbind()

        self._db = None
        self._table = None
        self._relationships = None
        self._permissions = None

    def __getattribute__(self, col: str) -> t.Any:
        """
        Resolve bound table fields before metaclass convenience methods.

        Annotation-only fields are not stored in the model class dictionary, so
        normal class lookup would otherwise return a same-named method defined
        on this metaclass. For example, a model may have a 'window' column
        while this metaclass also provides 'window()'. The column takes
        precedence on the model class; use 'QueryBuilder(Model).window()' to
        call the query helper in that case.
        """
        if col and col[0] != "_":
            table = type.__getattribute__(self, "_table")
            if table is not None and col in table._fields:
                return table[col]

        return type.__getattribute__(self, col)

    def __getattr__(self, col: str) -> t.Any:
        """
        Magic method used by TypedTableMeta to get a database field with dot notation on a class.

        Example:
            SomeTypedTable.col -> db.table.col (via TypedTableMeta.__getattr__)

        A name that the table doesn't have either raises an AttributeError, like on any other class.
        """
        missing = object()
        if self._table and (found := getattr(self._table, col, missing)) is not missing:
            return found

        raise AttributeError(f"{self.__name__!r} has no field or attribute {col!r}", name=col, obj=self)

    def __setattr__(self, name: str, value: t.Any) -> None:
        """Keep PyDAL's table label metadata in sync with its model class."""
        if name.startswith("_") and name not in _MODEL_BINDINGS and self._table is not None:
            # include base table for internal stuff such as _singular/_plural:
            setattr(self._table, name, value)

        super().__setattr__(name, value)

    def _ensure_table_defined(self) -> Table:
        if not self._table:
            raise EnvironmentError("@define or db.define is not called on this class yet!")
        return self._table

    def _ensure_db(self) -> TypeDAL:
        if not self._db:
            raise EnvironmentError("@define or db.define is not called on this class yet!")
        return self._db

    def __iter__(self) -> t.Generator[Field, None, None]:
        """
        Loop through the columns of this model.
        """
        table = self._ensure_table_defined()
        yield from iter(table)

    def __getitem__(self, item: str) -> Field:
        """
        Allow dict notation to get a column of this table (-> Field instance).
        """
        table = self._ensure_table_defined()
        if str(item).isdigit() or isinstance(item, dict):
            # PyDAL looks up a row for these keys
            require_permission(self._permissions, "read")
        return table[item]

    def __str__(self) -> str:
        """
        Normally, just returns the underlying table name, but with a fallback if the model is unbound.
        """
        if self._table:
            return str(self._table)
        else:
            return f"<unbound table {self.__name__}>"

    def from_row(self: t.Type[T_MetaInstance], row: Row) -> T_MetaInstance:
        """
        Create a model instance from a pydal row.
        """
        return self(row)

    def _find(self: t.Type[T_MetaInstance], row_or_id: t.Any) -> T_MetaInstance | None:
        """
        Load an instance without requiring the read permission, for methods that return the row they write.
        """
        if row_or_id is None or isinstance(row_or_id, (Row, TypedTable)):
            return self(row_or_id)
        row = self._ensure_table_defined()(row_or_id)
        return self(row) if row else None

    def all(self: t.Type[T_MetaInstance]) -> "TypedRows[T_MetaInstance]":
        """
        Return all rows for this model.
        """
        return self.collect()

    def get_relationships(self) -> dict[str, Relationship[t.Any]]:
        """
        Return the registered relationships of the current model.
        """
        return self._relationships or {}

    ##########################
    # TypeDAL Modified Logic #
    ##########################

    def insert(self: t.Type[T_MetaInstance], **fields: t.Any) -> T_MetaInstance:
        """
        This is only called when db.define is not used as a decorator.

        cls.__table functions as 'self'

        Args:
            **fields: t.Anything you want to insert in the database

        Returns: the ID of the new row.

        """
        table = self._ensure_table_defined()
        require_permission(self._permissions, "insert")

        result = table.insert(**fields)
        # it already is an int but mypy doesn't understand that
        return t.cast(T_MetaInstance, self._find(result))

    def _insert(self, **fields: t.Any) -> str:
        table = self._ensure_table_defined()

        with inline_sql(table._db._adapter):
            return str(table._insert(**fields))

    def bulk_insert(self: t.Type[T_MetaInstance], items: list[AnyDict]) -> "TypedRows[T_MetaInstance]":
        """
        Insert multiple rows, returns a TypedRows set of new instances.
        """
        from .bulk_insert import bulk_insert_rows
        from .rows import TypedRows
        from .types import Rows

        table = self._ensure_table_defined()
        require_permission(self._permissions, "insert")
        # rows returned by the insert match collect() only if reads are allowed and collect() has no hooks
        can_read = permission_allowed(self._permissions, "read")
        result = bulk_insert_rows(table, items, return_rows=can_read)
        if isinstance(result, Rows):
            return TypedRows.from_rows(result, self)
        if result is None:
            result = table.bulk_insert(items)
        # select the rows again to include values set by database defaults or triggers
        return self.where(lambda row: row.id.belongs(result)).collect()

    def update_or_insert(
        self: t.Type[T_MetaInstance],
        query: T_Query | AnyDict | t.Callable[[], None] = DEFAULT,
        **values: t.Any,
    ) -> T_MetaInstance:
        """
        Update a row if query matches, else insert a new one.

        Returns the created or updated instance.
        """
        table = self._ensure_table_defined()

        if query is DEFAULT:
            record = lookup_row(table, values)
        elif isinstance(query, dict):
            record = lookup_row(table, query)
        else:
            record = table(query)

        if not record:
            return self.insert(**values)

        require_permission(self._permissions, "update")
        record.update_record(**values)
        return self(record)

    def upsert(
        self: t.Type[T_MetaInstance],
        key: UpsertKey,
        /,
        **values: t.Any,
    ) -> T_MetaInstance:
        """
        Insert or update by a database unique key and return the resulting instance.

        Before-hooks never run; after-hooks run only for the branch performed.
        Unmarked before-hooks warn, 'error' policies block, and 'ignore' is silent.
        Updates write only explicit values, without omitted Field(update=...) or
        compute fields. Inserts apply defaults and computations. A key-only call
        returns an existing row without hooks or inserts a new row.

        PostgreSQL uses atomic ON CONFLICT and requires a matching unique index.
        SQLite, MySQL, and common-filter tables select then write without atomicity;
        their keys must match at most one visible row. Another unique-column
        conflict raises the normal database integrity error on every backend.
        """
        table = self._ensure_table_defined()
        check_before_hooks(table._before_insert, table._before_update, self._upsert_hook_registrations, self.__name__)
        return self._upsert(key, **values)

    def _upsert(self: t.Type[T_MetaInstance], key: UpsertKey, /, **values: t.Any) -> T_MetaInstance:
        """Validate and execute after the caller has checked its hook policies."""
        table = self._ensure_table_defined()
        require_permission(self._permissions, "insert")
        require_permission(self._permissions, "update")
        key = validate_upsert(table, key, values, self.__name__)
        result = execute_upsert(table, key, values)
        if result.outcome == "unchanged":
            # nothing was written, so this only read an existing row
            require_permission(self._permissions, "read")
        return self(result.row)

    def validate_and_insert(
        self: t.Type[T_MetaInstance],
        **fields: t.Any,
    ) -> tuple[t.Optional[T_MetaInstance], t.Optional[dict[str, str]]]:
        """
        Validate input data and then insert a row.

        Returns a tuple of (the created instance, a dict of errors).
        """
        table = self._ensure_table_defined()
        require_permission(self._permissions, "insert")
        result = table.validate_and_insert(**fields)
        if row_id := result.get("id"):
            return self._find(row_id), None
        else:
            return None, result.get("errors")

    def validate_and_update(
        self: t.Type[T_MetaInstance],
        query: Query,
        **fields: t.Any,
    ) -> tuple[t.Optional[T_MetaInstance], t.Optional[dict[str, str]]]:
        """
        Validate input data and then update max 1 row.

        Returns a tuple of (the updated instance, a dict of errors).
        """
        table = self._ensure_table_defined()
        require_permission(self._permissions, "update")
        if isinstance(query, dict) and "key" in query and "key" in table.fields:
            # as in lookup_row
            query = match_fields((getattr(table, name), value) for name, value in query.items())

        result = table.validate_and_update(query, **fields)

        if errors := result.get("errors"):
            return None, errors
        elif row_id := result.get("id"):
            return self._find(row_id), None
        else:  # pragma: no cover
            # update on query without result (shouldnt happen)
            return None, None

    def validate_and_update_or_insert(
        self: t.Type[T_MetaInstance],
        query: Query,
        **fields: t.Any,
    ) -> tuple[t.Optional[T_MetaInstance], t.Optional[dict[str, str]]]:
        """
        Validate input data and then update_and_insert (on max 1 row).

        Returns a tuple of (the updated/created instance, a dict of errors).
        """
        table = self._ensure_table_defined()
        record = table(query)

        if record:
            require_permission(self._permissions, "update")
            result = table.validate_and_update(query, **fields)
        else:
            require_permission(self._permissions, "insert")
            result = table.validate_and_insert(**fields)

        if errors := result.get("errors"):
            return None, errors
        elif row_id := result.get("id"):
            return self._find(row_id), None
        else:  # pragma: no cover
            # update on query without result (shouldnt happen)
            return None, None

    def select(self: t.Type[T_MetaInstance], *a: t.Any, **kw: t.Any) -> "QueryBuilder[T_MetaInstance]":
        """
        See QueryBuilder.select!
        """
        return QueryBuilder(self).select(*a, **kw)

    @t.overload
    def column[T: t.Any, T_MetaInstance: _TypedTable](
        self: t.Type[T_MetaInstance],
        field: TypedField[T],
        **options: t.Unpack[SelectKwargs],
    ) -> list[T]:
        """
        Get all values in a typed field.
        """

    @t.overload
    def column[T: t.Any, T_MetaInstance: _TypedTable](
        self: t.Type[T_MetaInstance],
        field: T,
        **options: t.Unpack[SelectKwargs],
    ) -> list[T]:
        """
        Get all values in an untyped field.
        """

    def column[T: t.Any, T_MetaInstance: _TypedTable](
        self: t.Type[T_MetaInstance],
        field: T | TypedField[T],
        **options: t.Unpack[SelectKwargs],
    ) -> list[T]:
        """
        Get all values in a specific column.

        Shortcut for `.select(field).execute().column(field)`.
        """
        return QueryBuilder(self).select(field, **options).execute().column(field)

    def paginate(self: t.Type[T_MetaInstance], limit: int, page: int = 1) -> "PaginatedRows[T_MetaInstance]":
        """
        See QueryBuilder.paginate!
        """
        return QueryBuilder(self).paginate(limit=limit, page=page)

    def chunk(self: t.Type[T_MetaInstance], chunk_size: int) -> t.Generator["TypedRows[T_MetaInstance]", t.Any, None]:
        """
        See QueryBuilder.chunk!
        """
        return QueryBuilder(self).chunk(chunk_size)

    def where(self: t.Type[T_MetaInstance], *a: t.Any, **kw: t.Any) -> "QueryBuilder[T_MetaInstance]":
        """
        See QueryBuilder.where!
        """
        return QueryBuilder(self).where(*a, **kw)

    def orderby(self: t.Type[T_MetaInstance], *fields: OrderBy) -> "QueryBuilder[T_MetaInstance]":
        """
        See QueryBuilder.orderby!
        """
        return QueryBuilder(self).orderby(*fields)

    def groupby(self: t.Type[T_MetaInstance], *fields: t.Any) -> "QueryBuilder[T_MetaInstance]":
        """
        See QueryBuilder.groupby!
        """
        return QueryBuilder(self).groupby(*fields)

    def having(self: t.Type[T_MetaInstance], condition: t.Any) -> "QueryBuilder[T_MetaInstance]":
        """
        See QueryBuilder.having!
        """
        return QueryBuilder(self).having(condition)

    def cache(self: t.Type[T_MetaInstance], *deps: t.Any, **kwargs: t.Any) -> "QueryBuilder[T_MetaInstance]":
        """
        See QueryBuilder.cache!
        """
        return QueryBuilder(self).cache(*deps, **kwargs)

    def permissions(
        self: t.Type[T_MetaInstance], **permissions: t.Unpack[Permissions]
    ) -> "QueryBuilder[T_MetaInstance]":
        """
        See QueryBuilder.permissions!
        """
        return QueryBuilder(self).permissions(**permissions)

    def count(self: t.Type[T_MetaInstance]) -> int:
        """
        See QueryBuilder.count!
        """
        return QueryBuilder(self).count()

    def exists(self: t.Type[T_MetaInstance]) -> bool:
        """
        See QueryBuilder.exists!
        """
        return QueryBuilder(self).exists()

    def first(self: t.Type[T_MetaInstance]) -> T_MetaInstance | None:
        """
        See QueryBuilder.first!
        """
        return QueryBuilder(self).first()

    def first_or_fail(self: t.Type[T_MetaInstance]) -> T_MetaInstance:
        """
        See QueryBuilder.first_or_fail!
        """
        return QueryBuilder(self).first_or_fail()

    def join(
        self: t.Type[T_MetaInstance],
        *fields: str | t.Type[TypedTable] | Relationship[t.Any],
        method: JOIN_OPTIONS = None,
        on: OnQuery | list[Expression] | Expression = None,
        condition: Condition = None,
        condition_and: Condition = None,
    ) -> "QueryBuilder[T_MetaInstance]":
        """
        See QueryBuilder.join!
        """
        return QueryBuilder(self).join(*fields, on=on, condition=condition, method=method, condition_and=condition_and)

    def cross_join(self: t.Type[T_MetaInstance], table: t.Type[TypedTable]) -> "QueryBuilder[T_MetaInstance]":
        """See QueryBuilder.cross_join!"""
        return QueryBuilder(self).cross_join(table)

    def window(self: t.Type[T_MetaInstance], window_size: int) -> "QueryBuilder[T_MetaInstance]":
        """
        See QueryBuilder.window!
        """
        return QueryBuilder(self).window(window_size)

    def collect(self: t.Type[T_MetaInstance], verbose: bool = False) -> "TypedRows[T_MetaInstance]":
        """
        See QueryBuilder.collect!
        """
        return QueryBuilder(self).collect(verbose=verbose)

    def collect_into[T_Into: _TypedTable](
        self: t.Type[_TypedTable],
        into: t.Type[T_Into],
        verbose: bool = False,
        init: t.Callable[[T_Into, Row], None] | None = None,
    ) -> "TypedRows[T_Into]":
        """
        See QueryBuilder.collect_into!
        """
        return QueryBuilder(self).collect_into(into=into, verbose=verbose, init=init)

    ###############
    # async twins #
    ###############
    # See `typedal.asynchronous`: the sync method itself runs on a worker thread. Outside an
    # `async with db.session()` block each call commits on its own; inside one they share the
    # session's connection and transaction.

    async def all_async(self: t.Type[T_MetaInstance]) -> "TypedRows[T_MetaInstance]":
        """
        Async twin of `all()`.
        """
        return await QueryBuilder(self).collect_async()

    async def insert_async(self: t.Type[T_MetaInstance], **fields: t.Any) -> T_MetaInstance:
        """
        Async twin of `insert()`.
        """
        return await run_async(self._ensure_db(), self.insert, **fields)  # ty: ignore[invalid-explicit-return]

    async def bulk_insert_async(self: t.Type[T_MetaInstance], items: list[AnyDict]) -> "TypedRows[T_MetaInstance]":
        """
        Async twin of `bulk_insert()`.
        """
        return await run_async(self._ensure_db(), self.bulk_insert, items)

    async def update_or_insert_async(
        self: t.Type[T_MetaInstance],
        query: T_Query | AnyDict | t.Callable[[], None] = DEFAULT,
        **values: t.Any,
    ) -> T_MetaInstance:
        """
        Async twin of `update_or_insert()`.
        """
        return await run_async(  # ty: ignore[invalid-explicit-return]
            self._ensure_db(),
            self.update_or_insert,
            query,
            **values,
        )

    async def upsert_async(
        self: t.Type[T_MetaInstance],
        key: UpsertKey,
        /,
        **values: t.Any,
    ) -> T_MetaInstance:
        """Async twin of upsert(), including its before-hook policies and after-hook contract."""
        table = self._ensure_table_defined()
        check_before_hooks(table._before_insert, table._before_update, self._upsert_hook_registrations, self.__name__)
        return await run_async(self._ensure_db(), self._upsert, key, **values)  # ty: ignore[invalid-explicit-return]

    async def validate_and_insert_async(
        self: t.Type[T_MetaInstance],
        **fields: t.Any,
    ) -> tuple[t.Optional[T_MetaInstance], t.Optional[dict[str, str]]]:
        """
        Async twin of `validate_and_insert()`.
        """
        return await run_async(self._ensure_db(), self.validate_and_insert, **fields)  # ty: ignore[invalid-explicit-return]

    async def validate_and_update_async(
        self: t.Type[T_MetaInstance],
        query: Query,
        **fields: t.Any,
    ) -> tuple[t.Optional[T_MetaInstance], t.Optional[dict[str, str]]]:
        """
        Async twin of `validate_and_update()`.
        """
        return await run_async(  # ty: ignore[invalid-explicit-return]
            self._ensure_db(),
            self.validate_and_update,
            query,
            **fields,
        )

    async def validate_and_update_or_insert_async(
        self: t.Type[T_MetaInstance],
        query: Query,
        **fields: t.Any,
    ) -> tuple[t.Optional[T_MetaInstance], t.Optional[dict[str, str]]]:
        """
        Async twin of `validate_and_update_or_insert()`.
        """
        return await run_async(  # ty: ignore[invalid-explicit-return]
            self._ensure_db(),
            self.validate_and_update_or_insert,
            query,
            **fields,
        )

    @t.overload
    async def column_async[T: t.Any, T_MetaInstance: _TypedTable](
        self: t.Type[T_MetaInstance],
        field: TypedField[T],
        **options: t.Unpack[SelectKwargs],
    ) -> list[T]:
        """
        Get all values in a typed field asynchronously.
        """

    @t.overload
    async def column_async[T: t.Any, T_MetaInstance: _TypedTable](
        self: t.Type[T_MetaInstance],
        field: T,
        **options: t.Unpack[SelectKwargs],
    ) -> list[T]:
        """
        Get all values in an untyped field asynchronously.
        """

    async def column_async[T: t.Any, T_MetaInstance: _TypedTable](
        self: t.Type[T_MetaInstance],
        field: T | TypedField[T],
        **options: t.Unpack[SelectKwargs],
    ) -> list[T]:
        """
        Async twin of `column()`.
        """
        return await QueryBuilder(self).select(field, **options).column_async(field)

    async def paginate_async(
        self: t.Type[T_MetaInstance],
        limit: int,
        page: int = 1,
    ) -> "PaginatedRows[T_MetaInstance]":
        """
        Async twin of `paginate()`.
        """
        return await QueryBuilder(self).paginate_async(limit=limit, page=page)

    def chunk_async(
        self: t.Type[T_MetaInstance],
        chunk_size: int,
    ) -> t.AsyncGenerator["TypedRows[T_MetaInstance]", None]:
        """
        Async twin of `chunk()`.
        """
        return QueryBuilder(self).chunk_async(chunk_size)

    async def count_async(self: t.Type[T_MetaInstance]) -> int:
        """
        Async twin of `count()`.
        """
        return await QueryBuilder(self).count_async()

    async def exists_async(self: t.Type[T_MetaInstance]) -> bool:
        """
        Async twin of `exists()`.
        """
        return await QueryBuilder(self).exists_async()

    async def first_async(self: t.Type[T_MetaInstance]) -> T_MetaInstance | None:
        """
        Async twin of `first()`.
        """
        return await QueryBuilder(self).first_async()

    async def first_or_fail_async(self: t.Type[T_MetaInstance]) -> T_MetaInstance:
        """
        Async twin of `first_or_fail()`.
        """
        return await QueryBuilder(self).first_or_fail_async()

    async def collect_async(self: t.Type[T_MetaInstance], verbose: bool = False) -> "TypedRows[T_MetaInstance]":
        """
        Async twin of `collect()`.
        """
        return await QueryBuilder(self).collect_async(verbose=verbose)

    async def collect_into_async[T_Into: _TypedTable](
        self: t.Type[_TypedTable],
        into: t.Type[T_Into],
        verbose: bool = False,
        init: t.Callable[[T_Into, Row], None] | None = None,
    ) -> "TypedRows[T_Into]":
        """
        Async twin of `collect_into()`.
        """
        return await QueryBuilder(self).collect_into_async(into=into, verbose=verbose, init=init)

    @property
    def ALL(cls) -> SQLALL:
        """
        Select all fields for this table.
        """
        table = cls._ensure_table_defined()

        return table.ALL

    ##########################
    # TypeDAL Shadowed Logic #
    ##########################
    fields: list[str]

    # other table methods:

    def truncate(self, mode: str = "") -> None:
        """
        Remove all data and reset index.
        """
        table = self._ensure_table_defined()
        require_permission(self._permissions, "delete")
        table.truncate(mode)

    def drop(self, mode: str = "") -> None:
        """
        Remove the underlying table.
        """
        table = self._ensure_table_defined()
        table.drop(mode)

    def create_index(self, name: str, *fields: str | Field, **kwargs: t.Any) -> bool:
        """
        Add an index on some columns of this table.
        """
        table = self._ensure_table_defined()
        result = table.create_index(name, *fields, **kwargs)
        return t.cast(bool, result)

    def drop_index(self, name: str, if_exists: bool = False) -> bool:
        """
        Remove an index from this table.
        """
        table = self._ensure_table_defined()
        result = table.drop_index(name, if_exists)
        return t.cast(bool, result)

    def import_from_csv_file(
        self,
        csvfile: t.TextIO,
        id_map: dict[str, str] | None = None,
        null: t.Any = "<NULL>",
        unique: str = "uuid",
        id_offset: dict[str, int] | None = None,  # id_offset used only when id_map is None
        transform: t.Callable[[dict[t.Any, t.Any]], dict[t.Any, t.Any]] | None = None,
        validate: bool = False,
        encoding: str = "utf-8",
        delimiter: str = ",",
        quotechar: str = '"',
        quoting: int = csv.QUOTE_MINIMAL,
        restore: bool = False,
        **kwargs: t.Any,
    ) -> None:
        """
        Load a csv file into the database.
        """
        table = self._ensure_table_defined()
        require_permission(self._permissions, "insert")
        if unique in table.fields and not permission_allowed(self._permissions, "update"):
            transform = self._refuse_csv_updates(table, unique, transform)
        if restore:
            # existing rows are truncated first
            require_permission(self._permissions, "delete")

        table.import_from_csv_file(
            csvfile,
            id_map=id_map,
            null=null,
            unique=unique,
            id_offset=id_offset,
            transform=transform,
            validate=validate,
            encoding=encoding,
            delimiter=delimiter,
            quotechar=quotechar,
            quoting=quoting,
            restore=restore,
            **kwargs,
        )

    def _refuse_csv_updates(
        self, table: Table, unique: str, transform: t.Callable[[AnyDict], AnyDict] | None
    ) -> t.Callable[[AnyDict], AnyDict]:
        """
        Extend a CSV `transform` to reject lines with an existing `unique` value that PyDAL would use to update a row.
        """

        def checked(line: AnyDict) -> AnyDict:
            if unique in line and table._db(table[unique] == line[unique]).count():
                require_permission(self._permissions, "update")
            return transform(line) if transform else line

        return checked

    def on(self, query: QueryLike) -> Expression:
        """
        Shadow Table.on.

        Used for joins.

        See Also:
            http://web2py.com/books/default/chapter/29/06/the-database-abstraction-layer?search=export_to_csv_file#One-to-mt.Any-relation
        """
        table = self._ensure_table_defined()
        return table.on(query)

    def with_alias(self: t.Type[T_MetaInstance], alias: str) -> t.Type[T_MetaInstance]:
        """
        Shadow Table.with_alias.

        Useful for joins when joining the same table multiple times.

        See Also:
            http://web2py.com/books/default/chapter/29/06/the-database-abstraction-layer#One-to-mt.Any-relation
        """
        table = self._ensure_table_defined()
        return t.cast(t.Type[T_MetaInstance], alias_table(table, alias))

    def unique_alias(self: t.Type[T_MetaInstance]) -> t.Type[T_MetaInstance]:
        """
        Generates a unique alias for this table.

        Useful for joins when joining the same table multiple times
            and you don't want to keep track of aliases yourself.
        """
        key = f"{self.__name__.lower()}_{hash(uuid.uuid4())}"
        return self.with_alias(key)

    # hooks:
    def _hook_once[**P, R, T_MetaInstance: _TypedTable](
        cls: t.Type[T_MetaInstance],
        event: str,
        fn: t.Callable[P, R],
        register: t.Callable[[t.Callable[P, R | None]], None] | None = None,
    ) -> t.Type[T_MetaInstance]:
        """Add a one-time hook to the table's list for `event` (e.g. `_after_insert`)."""
        pending = [fn]

        @functools.wraps(fn)
        def wraps(*a: P.args, **kw: P.kwargs) -> R | None:
            try:
                once = pending.pop()
            except IndexError:  # a bulk insert or another thread is still iterating over the old hook list
                return None
            # replace the list because removing this hook in place would make active iterators skip the next hook
            table = cls._ensure_table_defined()
            setattr(table, event, [hook for hook in getattr(table, event) if hook is not wraps])
            return once(*a, **kw)

        (register or getattr(cls, event).append)(wraps)
        return cls

    def _register_before(
        cls, branch: t.Literal["insert", "update"], fn: AnyCallable, upsert: UpsertHookPolicy | None
    ) -> None:
        """Add a before-hook to PyDAL's list for `branch` and record its upsert policy."""
        hooks = cls._before_insert if branch == "insert" else cls._before_update
        register_before_hook(hooks, cls._upsert_hook_registrations, branch, fn, upsert)

    def before_insert(
        cls: t.Type[T_MetaInstance],
        fn: t.Callable[[T_MetaInstance], t.Optional[bool]] | t.Callable[[OpRow], t.Optional[bool]],
        upsert: UpsertHookPolicy | None = None,
    ) -> t.Type[T_MetaInstance]:
        """
        Add a before insert hook; upsert='error' blocks upsert, 'ignore' skips silently.
        """
        cls._register_before("insert", fn, upsert)
        return cls

    def before_insert_once(
        cls: t.Type[T_MetaInstance],
        fn: t.Callable[[T_MetaInstance], t.Optional[bool]] | t.Callable[[OpRow], t.Optional[bool]],
        upsert: UpsertHookPolicy | None = None,
    ) -> t.Type[T_MetaInstance]:
        """
        Add a before insert hook that only fires once and then removes itself (see before_insert for `upsert`).
        """
        register = functools.partial(cls._register_before, "insert", upsert=upsert)
        return cls._hook_once("_before_insert", fn, register)  # type: ignore

    def after_insert(
        cls: t.Type[T_MetaInstance],
        fn: (
            t.Callable[[T_MetaInstance, Reference], t.Optional[bool]] | t.Callable[[OpRow, Reference], t.Optional[bool]]
        ),
    ) -> t.Type[T_MetaInstance]:
        """
        Add an after insert hook.
        """
        if fn not in cls._after_insert:
            cls._after_insert.append(fn)
        return cls

    def after_insert_once(
        cls: t.Type[T_MetaInstance],
        fn: (
            t.Callable[[T_MetaInstance, Reference], t.Optional[bool]] | t.Callable[[OpRow, Reference], t.Optional[bool]]
        ),
    ) -> t.Type[T_MetaInstance]:
        """
        Add an after insert hook that only fires once and then removes itself.
        """
        return cls._hook_once("_after_insert", fn)  # type: ignore

    def before_update(
        cls: t.Type[T_MetaInstance],
        fn: t.Callable[[Set, T_MetaInstance], t.Optional[bool]] | t.Callable[[Set, OpRow], t.Optional[bool]],
        upsert: UpsertHookPolicy | None = None,
    ) -> t.Type[T_MetaInstance]:
        """
        Add a before update hook; upsert='error' blocks upsert, 'ignore' skips silently.
        """
        cls._register_before("update", fn, upsert)
        return cls

    def before_update_once(
        cls,
        fn: t.Callable[[Set, T_MetaInstance], t.Optional[bool]] | t.Callable[[Set, OpRow], t.Optional[bool]],
        upsert: UpsertHookPolicy | None = None,
    ) -> t.Type[T_MetaInstance]:
        """
        Add a before update hook that only fires once and then removes itself (see before_update for `upsert`).
        """
        register = functools.partial(cls._register_before, "update", upsert=upsert)
        return cls._hook_once("_before_update", fn, register)  # type: ignore

    def after_update(
        cls: t.Type[T_MetaInstance],
        fn: t.Callable[[AffectedSet, T_MetaInstance], t.Optional[bool]]
        | t.Callable[[AffectedSet, OpRow], t.Optional[bool]],
    ) -> t.Type[T_MetaInstance]:
        """
        Add an after update hook receiving an AffectedSet with its known affected_ids.
        """
        if fn not in cls._after_update:
            cls._after_update.append(fn)
        return cls

    def after_update_once(
        cls: t.Type[T_MetaInstance],
        fn: t.Callable[[AffectedSet, T_MetaInstance], t.Optional[bool]]
        | t.Callable[[AffectedSet, OpRow], t.Optional[bool]],
    ) -> t.Type[T_MetaInstance]:
        """
        Add an after update hook that only fires once and then removes itself.
        """
        return cls._hook_once("_after_update", fn)  # type: ignore

    def before_delete(cls: t.Type[T_MetaInstance], fn: t.Callable[[Set], t.Optional[bool]]) -> t.Type[T_MetaInstance]:
        """
        Add a before delete hook.
        """
        if fn not in cls._before_delete:
            cls._before_delete.append(fn)
        return cls

    def before_delete_once(
        cls: t.Type[T_MetaInstance],
        fn: t.Callable[[Set], t.Optional[bool]],
    ) -> t.Type[T_MetaInstance]:
        """
        Add a before delete hook that only fires once and then removes itself.
        """
        return cls._hook_once("_before_delete", fn)

    def after_delete(cls: t.Type[T_MetaInstance], fn: t.Callable[[Set], t.Optional[bool]]) -> t.Type[T_MetaInstance]:
        """
        Add an after delete hook.
        """
        if fn not in cls._after_delete:
            cls._after_delete.append(fn)
        return cls

    def after_delete_once(
        cls: t.Type[T_MetaInstance],
        fn: t.Callable[[Set], t.Optional[bool]],
    ) -> t.Type[T_MetaInstance]:
        """
        Add an after delete hook that only fires once and then removes itself.
        """
        return cls._hook_once("_after_delete", fn)

    def reorder_fields(cls, *fields: str | Field | TypedField[t.Any], keep_others: bool = True) -> None:
        """
        Reorder fields of a typedal table.

        Args:
            fields: List of field names (str) or Field objects in desired order.
            keep_others (bool):
                - True (default): keep other fields at the end, in their original order.
                - False: remove other fields (only keep what's specified).
        """
        assert cls._table is not None, "TypedTable.reorder_fields() requires a bound table"
        return reorder_fields(cls._table, fields, keep_others=keep_others)


class _TypedTable(metaclass=TableMeta):
    """
    This class is a final shared parent between TypedTable and Mixins.

    This needs to exist because otherwise the __on_define__ of Mixins are not executed.
    Notably, this class exists at a level ABOVE the `metaclass=TableMeta`,
        because otherwise typing gets confused when Mixins are used and multiple types could satisfy
            generic 'T subclass of TypedTable'
        -> Setting 'TypedTable' as the parent for Mixin does not work at runtime (and works semi at type check time)
    """

    # This class contains weird typing glue to dodge MRO headaches without losing editor/mypy table methods
    # you can safely ignore it when changing runtime behavior; touch it only for typing/mypy issues

    id: int  # instance access; class access comes from TableMeta

    _before_insert: list[t.Callable[[t.Self], t.Optional[bool]] | t.Callable[[OpRow], t.Optional[bool]]]
    _after_insert: list[
        t.Callable[[t.Self, Reference], t.Optional[bool]] | t.Callable[[OpRow, Reference], t.Optional[bool]]
    ]
    _before_update: list[t.Callable[[Set, t.Self], t.Optional[bool]] | t.Callable[[Set, OpRow], t.Optional[bool]]]
    _after_update: list[
        t.Callable[[AffectedSet, t.Self], t.Optional[bool]] | t.Callable[[AffectedSet, OpRow], t.Optional[bool]]
    ]
    _before_delete: list[t.Callable[[Set], t.Optional[bool]]]
    _after_delete: list[t.Callable[[Set], t.Optional[bool]]]
    _rows: tuple[Row, ...]
    _with: list[str]
    _singular: t.ClassVar[str]
    _plural: t.ClassVar[str]

    @classmethod
    def __on_define__(cls, db: TypeDAL) -> None:
        """
        Method that can be implemented by tables to do an action after db.define is completed.

        This can be useful if you need to add something like requires=IS_NOT_IN_DB(db, "table.field"),
        where you need a reference to the current database, which may not exist yet when defining the model.
        """

    def __new__(cls, *_args: t.Any, **_kwargs: t.Any) -> t.Self:
        """
        Shared constructor signature for typing.

        TypedTable provides the concrete behavior; this base only keeps static typing happy
        for generic classmethod flows that instantiate `self(...)`.
        """
        return super().__new__(cls)

    # Add an abstract placeholder here only when generic code is typed against
    # `T_MetaInstance` (bound to `_TypedTable`) and directly calls/accesses that member.
    # If a member is only used on concrete `TypedTable` paths, it should stay on `TypedTable`.
    def _ensure_matching_row(self) -> Row:
        # Typed on the shared base so generic instance helpers can call into row access safely.
        raise NotImplementedError  # pragma: no cover

    def _update(self: t.Self, **fields: t.Any) -> t.Self:
        # Declared here for generic update flows; real behavior is implemented in TypedTable.
        raise NotImplementedError  # pragma: no cover

    def _update_record(self: t.Self, **fields: t.Any) -> t.Self:
        # Declared here for generic update flows; real behavior is implemented in TypedTable.
        raise NotImplementedError  # pragma: no cover

    def _own_db(self) -> TypeDAL:
        # Declared here for generic update flows; real behavior is implemented in TypedTable.
        raise NotImplementedError  # pragma: no cover

    def update_record(self: t.Self, **fields: t.Any) -> t.Self:
        # Declared here for generic update flows; real behavior is implemented in TypedTable.
        raise NotImplementedError  # pragma: no cover

    def as_dict(self, *args: t.Any, **kwargs: t.Any) -> AnyDict:
        # Broad signature keeps class/instance serialization overrides LSP-compatible.
        raise NotImplementedError  # pragma: no cover

    def render(self: t.Self, *fields: t.Any, **kwargs: t.Any) -> t.Self:
        # Rows/QueryBuilder treat render as model-preserving, so this returns Self for typing.
        raise NotImplementedError  # pragma: no cover

    def __getitem__(self, key: str) -> t.Any:
        # Relationship collection writes into model instances via dict-style access.
        raise NotImplementedError  # pragma: no cover

    def __setitem__(self, key: str, value: t.Any) -> None:
        # Relationship collection writes into model instances via dict-style access.
        raise NotImplementedError  # pragma: no cover

    @classmethod
    def _unwrap_model_field_type(cls, field_type: t.Any) -> t.Any:
        if t.get_origin(field_type) is TypedField:
            return t.get_args(field_type)[0]
        return field_type

    @classmethod
    def _collect_model_fields(
        cls,
        *,
        include_relationships: bool = False,
        include_properties: bool = False,
        relationship_fields: dict[str, t.Any] | None = None,
        include_unreadable: bool = False,
    ) -> dict[str, t.Any]:
        annotations: dict[str, t.Any] = {
            field_name: field_type
            for field_name, field_type in t.get_type_hints(cls, include_extras=True).items()
            if not field_name.startswith("_")
        }

        full_dict = all_dict(cls)
        if include_relationships and relationship_fields is None:
            relationship_fields = cls._typedal_collect_relationship_fields()

        relationship_names = set((relationship_fields or {}).keys())

        if not include_relationships:
            for field_name in relationship_names:
                annotations.pop(field_name, None)

        property_names = {
            field_name
            for field_name, field_value in full_dict.items()
            if not field_name.startswith("_") and isinstance(field_value, property)
        }

        if not include_properties:
            for field_name in property_names:
                annotations.pop(field_name, None)

        for field_name, field_value in full_dict.items():
            if field_name.startswith("_"):
                continue
            if is_typed_field(field_value):
                annotations.setdefault(field_name, field_value._type)

        if include_relationships:
            for field_name, field_value in (relationship_fields or {}).items():
                annotations.setdefault(field_name, field_value)

        if include_properties:
            for field_name, field_value in full_dict.items():
                if field_name.startswith("_") or not isinstance(field_value, property):
                    continue

                getter = field_value.fget
                if getter is None:
                    continue

                property_hints = t.get_type_hints(getter, include_extras=True)
                return_type = property_hints.get("return")
                if return_type is not None:  # pragma: no branch - unannotated properties are skipped
                    annotations[field_name] = return_type

        fields = {
            field_name: cls._unwrap_model_field_type(field_type) for field_name, field_type in annotations.items()
        }

        if include_unreadable:
            return fields

        return {field_name: field_type for field_name, field_type in fields.items() if cls._is_readable(field_name)}

    @classmethod
    def _is_readable(cls, field_name: str) -> bool:
        """
        Check whether a field can be shown in dumps and schemas.

        Use the database field's current readability setting, which can change at any time.
        """
        defined = next((vars(klass)[field_name] for klass in cls.__mro__ if field_name in vars(klass)), None)
        if isinstance(defined, TypedField) and defined._field is None and not defined.kwargs.get("readable", True):
            # the field itself is unbound, as it can be on a collect_into() target
            return False

        field = getattr(cls._table, to_snake(field_name), None) if cls._table is not None else defined
        return bool(getattr(field, "readable", True))

    @classmethod
    def _typedal_resolve_relationship_python_type(
        cls,
        relationship_value: t.Any,
    ) -> t.Any | None:
        relationship_type = getattr(relationship_value, "_type", None)
        if relationship_type is None:
            return None

        known_classes = db._known_classes() if (db := getattr(cls, "_db", None)) else {}

        return resolve_relationship_type(
            relationship_type,
            namespace=known_classes,
        )

    @classmethod
    def _typedal_collect_relationship_fields(
        cls,
        full_dict: dict[str, t.Any] | None = None,
    ) -> dict[str, t.Any]:
        relationship_fields: dict[str, t.Any] = {}

        relationship_items = (
            cls.get_relationships().items() if full_dict is None else filter_out(dict(full_dict), Relationship).items()
        )

        for field_name, relationship_value in relationship_items:
            relationship_type = cls._typedal_resolve_relationship_python_type(relationship_value)
            if relationship_type is not None:  # pragma: no branch - every relationship has a type
                relationship_fields[field_name] = relationship_type

        return relationship_fields


class TypedTable(_TypedTable, metaclass=TableMeta):
    """
    Enhanded modeling system on top of pydal's Table that adds typing and additional functionality.
    """

    # set up by 'new':
    _row: Row | None = None
    _rows: tuple[Row, ...] = ()

    _with: list[str]

    @classproperty
    def _hooks(cls) -> dict[str, list[t.Callable[..., t.Optional[bool]]]]:
        return {
            "before_insert": cls._before_insert,
            "after_insert": cls._after_insert,
            "before_update": cls._before_update,
            "after_update": cls._after_update,
            "before_delete": cls._before_delete,
            "after_delete": cls._after_delete,
        }

    def _setup_instance_methods(self: t.Self | type[t.Self]) -> None:
        # use setattr instead of self.x = y to make the typecheckers happier
        setattr(self, "as_dict", self._as_dict)
        setattr(self, "__json__", self._as_json)
        setattr(self, "as_json", self._as_json)
        setattr(self, "as_xml", self._as_xml)
        # setattr(self, "as_yaml", self._as_yaml)

        setattr(self, "update", self._update)
        setattr(self, "delete_record", self._delete_record)
        setattr(self, "update_record", self._update_record)

    def __new__(
        cls,
        row_or_id: t.Union[Row, Query, Set, int, str, "TypedTable", None] = None,
        **filters: t.Any,
    ) -> t.Self:
        """
        Create a Typed Rows model instance from an existing row, ID or query.

        Examples:
            MyTable(1)
            MyTable(id=1)
            MyTable(MyTable.id == 1)
        """
        if _type_getattribute(type(cls), "__getattribute__") is _META_GETATTRIBUTE:
            # skip TableMeta's column lookup for every hydrated row because field names can't start with "_"
            ensure = _type_getattribute(cls, "_ensure_table_defined")
            if getattr(ensure, "__func__", None) is _ENSURE_TABLE and ensure.__self__ is cls:
                table = _type_getattribute(cls, "_table") or ensure()  # same logic as TableMeta's _ensure_table_defined
            else:
                table = ensure()  # call the model's _ensure_table_defined override
        else:
            table = cls._ensure_table_defined()  # a metaclass with its own lookup
        if isinstance(row_or_id, TypedTable):
            # existing typed table instance!
            return t.cast(t.Self, row_or_id)

        elif isinstance(row_or_id, Row):
            row = row_or_id
        elif row_or_id is not None:
            require_permission(cls._permissions, "read")
            row = table(row_or_id, **filters)
        elif filters:
            require_permission(cls._permissions, "read")
            row = lookup_row(table, filters)
        else:
            # dummy object
            return super().__new__(cls)

        if not row:
            return None  # type: ignore

        inst = super().__new__(cls)

        # a model with its own __setattr__ or _setup_instance_methods sees every assignment, as before
        direct = (
            _type_getattribute(cls, "__setattr__") is _SETATTR
            and _type_getattribute(cls, "_setup_instance_methods") is _SETUP_INSTANCE_METHODS
            and _plain_instance_methods(cls)
        )
        own = inst.__dict__
        if direct:
            own["_row"] = row  # same as __setattr__ while the instance has no row yet
        else:
            inst._row = t.cast(Row, row)

        storage = row.__dict__ if type(row) is Row and type(row.__dict__) is dict else None
        if storage is not None and "id" in storage and _plain_storage(storage):
            # for a stock pydal Row, keys() and row[key] read directly from row.__dict__
            own.update(storage)
        elif hasattr(row, "id"):
            own.update(row)
        else:
            # deal with _extra (and possibly others?)
            # Row <{actual: {}, _extra: ...}>
            own.update(row[str(cls)])

        if hidden := back_reference_names(cls):
            drop_back_references(own, hidden)
        if direct:
            store_instance_methods(inst, own)
        else:
            inst._setup_instance_methods()
        return inst

    def __iter__(self) -> t.Generator[t.Any, None, None]:
        """
        Allows looping through the columns.
        """
        row = self._ensure_matching_row()
        yield from iter(row)

    def __getitem__(self, item: str) -> t.Any:  # ty: ignore[lost-keyword-for-regular-parameter]
        """
        Allows dictionary notation to get columns.
        """
        if item in self.__dict__:
            return self.__dict__.get(item)

        # fallback to lookup in row
        if self._row:
            return self._row[item]

        # nothing found!
        raise KeyError(item)

    def __getattr__(self, item: str) -> t.Any:
        """
        Allows dot notation to get columns.
        """
        if value := self.get(item):
            return value

        raise AttributeError(item)

    def __eq__(self, other: t.Any) -> bool:
        """
        Compare equal classes via their _row, since the other data is irrelevant for equality.
        """
        if type(self) is not type(other):
            return False

        return self._row == other._row

    def keys(self) -> list[str]:
        """
        Return the combination of row + relationship keys.

        Used by dict(row).
        """
        return list(self._row.keys() if self._row else ()) + getattr(self, "_with", [])

    def get(self, item: str, default: t.Any = None) -> t.Any:
        """
        Try to get a column from this instance, else return default.
        """
        try:
            return self.__getitem__(item)
        except KeyError:
            return default

    def __setitem__(self, key: str, value: t.Any) -> None:
        """
        Data can both be updated via dot and dict notation.
        """
        return setattr(self, key, value)

    def __int__(self) -> int:
        """
        Calling int on a model instance will return its id.
        """
        return getattr(self, "id", 0)

    def __bool__(self) -> bool:
        """
        If the instance has an underlying row with data, it is truthy.
        """
        return bool(getattr(self, "_row", False))

    def _ensure_matching_row(self) -> Row:
        row = getattr(self, "_row", None)
        return t.cast(Row, row) or throw(
            EnvironmentError("Trying to access non-existant row. Maybe it was deleted or not yet initialized?"),
        )

    def __repr__(self) -> str:
        """
        String representation of the model instance.
        """
        model_name = self.__class__.__name__
        model_data = {}

        if self._row:
            model_data = self._row.as_json()

        details = model_name
        details += f"({model_data})"

        if relationships := getattr(self, "_with", []):
            details += f" + {relationships}"

        return f"<{details}>"

    # serialization
    # underscore variants work for class instances (set up by _setup_instance_methods)

    @classmethod
    def as_dict(cls, flat: bool = False, sanitize: bool = True) -> AnyDict:
        """
        Dump the object to a plain dict.

        Can be used as both a class or instance method:
        - dumps the table info if it's a class
        - dumps the row info if it's an instance (see _as_dict)
        """
        table = cls._ensure_table_defined()
        result = table.as_dict(flat, sanitize)
        return result

    @classmethod
    def as_typeddict(
        cls,
        include_relationships: bool = True,
        include_properties: bool = True,
    ) -> type[dict[str, t.Any]]:
        """
        Return a runtime TypedDict type representing this model.

        Relationship fields and computed properties can be included or skipped.
        """
        registry = TypedDictRegistry()
        cached = registry.get(cls)
        if cached is not None:
            return cached

        fields = cls._collect_model_fields(
            include_relationships=include_relationships,
            include_properties=include_properties,
        )

        typed_dict = registry.create(cls, fields)
        fields = {
            field_name: cls._resolve_typeddict_field_type(
                field_type,
                include_relationships=include_relationships,
                include_properties=include_properties,
            )
            for field_name, field_type in fields.items()
        }

        typed_dict.__annotations__.update(fields)
        return typed_dict

    @classmethod
    def _resolve_typeddict_field_type(
        cls,
        field_type: t.Any,
        include_relationships: bool = False,
        include_properties: bool = False,
    ) -> t.Any:
        origin = t.get_origin(field_type)
        args = t.get_args(field_type)

        if origin is not None:
            resolved_args = tuple(
                cls._resolve_typeddict_field_type(
                    arg,
                    include_relationships=include_relationships,
                    include_properties=include_properties,
                )
                for arg in args
            )

            if origin in (t.Union, types.UnionType):
                if not resolved_args:  # pragma: no cover
                    return field_type

                union_type = resolved_args[0]
                for union_arg in resolved_args[1:]:
                    union_type = union_type | union_arg
                return union_type

            arg_spec: t.Any = resolved_args[0] if len(resolved_args) == 1 else resolved_args

            try:
                return origin[arg_spec]
            except TypeError:  # pragma: no cover
                return field_type

        if not isinstance(field_type, type):
            return field_type

        registry = TypedDictRegistry()

        if issubclass(field_type, TypedTable):
            return field_type.as_typeddict(
                include_relationships=include_relationships,
                include_properties=include_properties,
            )
        elif issubclass(field_type, enum.Enum):
            registry.add_to_world(field_type)

        return field_type

    @classmethod
    def as_typescript(cls) -> str:
        """
        Generate TypeScript schema output for this model using the shared registry/world.
        """
        TypedDictRegistry.clear()

        registry = TypedDictRegistry()
        cls.as_typeddict()
        return registry.get_typescript("as_typescript")

    @classmethod
    def as_json(cls, sanitize: bool = True, indent: t.Optional[int] = None, **kwargs: t.Any) -> str:
        """
        Dump the object to json.

        Can be used as both a class or instance method:
        - dumps the table info if it's a class
        - dumps the row info if it's an instance (see _as_json)
        """
        data = cls.as_dict(sanitize=sanitize)
        return as_json.encode(data, indent=indent, **kwargs)

    @classmethod
    def as_xml(cls, sanitize: bool = True) -> str:  # pragma: no cover
        """
        Dump the object to xml.

        Can be used as both a class or instance method:
        - dumps the table info if it's a class
        - dumps the row info if it's an instance (see _as_xml)
        """
        table = cls._ensure_table_defined()
        return table.as_xml(sanitize)

    @classmethod
    def as_yaml(cls, sanitize: bool = True) -> str:
        """
        Dump the object to yaml.

        Can be used as both a class or instance method:
        - dumps the table info if it's a class
        - dumps the row info if it's an instance (see _as_yaml)
        """
        table = cls._ensure_table_defined()
        return table.as_yaml(sanitize)

    def _as_dict(
        self,
        datetime_to_str: bool = False,
        custom_types: t.Iterable[type] | type | None = None,
    ) -> AnyDict:
        row = self._ensure_matching_row()

        if datetime_to_str or custom_types:
            result = row.as_dict(datetime_to_str=datetime_to_str, custom_types=custom_types)
        else:
            result = row_as_dict(row)

        def asdict_method(obj: t.Any) -> t.Any:  # pragma: no cover
            if hasattr(obj, "_as_dict"):  # typedal
                return obj._as_dict()
            elif hasattr(obj, "as_dict"):  # pydal
                return obj.as_dict()
            else:  # something else??
                return obj.__dict__

        if _with := getattr(self, "_with", None):
            for relationship in _with:
                data = self.get(relationship)

                if isinstance(data, list):
                    data = [asdict_method(_) for _ in data]
                elif data:
                    data = asdict_method(data)

                result[relationship] = data

        return result

    def _as_json(
        self,
        default: t.Callable[[t.Any], t.Any] | None = None,
        indent: t.Optional[int] = None,
        **kwargs: t.Any,
    ) -> str:
        data = self._as_dict()
        return as_json.encode(data, default=default, indent=indent, **kwargs)

    def _as_xml(self, sanitize: bool = True) -> str:  # noqa: ARG002  # pragma: no cover
        row = self._ensure_matching_row()
        # pydal's Row.as_xml has no sanitize flag (its first parameter is the
        # element name), so the argument is intentionally not forwarded.
        return row.as_xml()

    # def _as_yaml(self, sanitize: bool = True) -> str:
    #     row = self._ensure_matching_row()
    #     return t.cast(str, row.as_yaml(sanitize))

    def __setattr__(self, key: str, value: t.Any) -> None:
        """
        When setting a property on a Typed Table model instance, also update the underlying row.
        """
        if self._row and key in self._row.__dict__ and not callable(value):
            # enables `row.key = value; row.update_record()`
            self._row[key] = value

        super().__setattr__(key, value)

    @classmethod
    def update(cls: t.Type[T_MetaInstance], query: Query, **fields: t.Any) -> T_MetaInstance | None:
        """
        Update one record.

        Example:
            MyTable.update(MyTable.id == 1, name="NewName") -> MyTable
        """
        # todo: update multiple?
        if record := cls._find(query):
            return record.update_record(**fields)
        else:
            return None

    def _update(self: T_MetaInstance, **fields: t.Any) -> T_MetaInstance:
        require_permission(getattr(self, "_permissions", None), "update")
        row = self._ensure_matching_row()
        row.update(**fields)
        self.__dict__.update(**fields)
        return self

    def _update_record(self: T_MetaInstance, **fields: t.Any) -> T_MetaInstance:
        require_permission(getattr(self, "_permissions", None), "update")
        row = self._ensure_matching_row()
        joined: dict[str, list[int] | None] = self.__dict__.get("_joined", {})
        if not fields:
            _store_changed_lists(self, row, joined)
        new_row = row.update_record(**fields)
        # copy only row data so PyDAL's update_record and delete_record don't replace the instance methods that enforce
        # permissions
        data = dict(new_row).items()
        data = [(key, val) for key, val in data if not (callable(val) or isinstance(val, LazySet))]
        # joined records stay on the instance, unless this update replaced them
        self._update(**{key: val for key, val in data if key in fields or key not in joined})
        return self

    def update_record(self: T_MetaInstance, **fields: t.Any) -> T_MetaInstance:  # pragma: no cover
        """
        Here as a placeholder for _update_record.

        Will be replaced on instance creation!
        """
        return self._update_record(**fields)

    def _delete_record(self) -> int:
        """
        Actual logic in `pydal.helpers.classes.RecordDeleter`.
        """
        require_permission(getattr(self, "_permissions", None), "delete")
        row = self._ensure_matching_row()
        result = row.delete_record()
        self.__dict__ = {}  # empty self, since row is no more.
        self._row = None  # just to be sure
        self._setup_instance_methods()
        # ^ instance methods might've been deleted by emptying dict,
        # but we still want .as_dict to show an error, not the table's as_dict.
        return t.cast(int, result)

    def delete_record(self) -> int:  # pragma: no cover
        """
        Here as a placeholder for _delete_record.

        Will be replaced on instance creation!
        """
        return self._delete_record()

    @classmethod
    async def update_async(cls: t.Type[T_MetaInstance], query: Query, **fields: t.Any) -> T_MetaInstance | None:
        """
        Async twin of the `update()` classmethod.
        """
        # `cls` is typed as the model, whose metaclass `__getattr__` shadows `update` for mypy:
        update = t.cast(t.Callable[..., T_MetaInstance | None], cls.update)
        return await run_async(cls._ensure_db(), update, query, **fields)

    def _own_db(self) -> TypeDAL:
        """Return the database this row came from. The model may now be bound to a different database."""
        updater = self._row.get("update_record") if self._row else None
        return updater.db if isinstance(updater, RecordUpdater) else type(self)._ensure_db()

    async def update_record_async(self: T_MetaInstance, **fields: t.Any) -> T_MetaInstance:
        """
        Async twin of `update_record()`.
        """
        return await run_async(self._own_db(), self.update_record, **fields)

    async def delete_record_async(self) -> int:
        """
        Async twin of `delete_record()`.
        """
        return await run_async(self._own_db(), self.delete_record)

    # __del__ is also called on the end of a scope so don't remove records on every del!!

    # pickling:

    def __getstate__(self) -> AnyDict:
        """
        State to save when pickling.

        Prevents db connection from being pickled.
        Similar to as_dict but without changing the data of the relationships (dill does that recursively)
        """
        row = self._ensure_matching_row()
        result: AnyDict = row_as_dict(row)

        own = self.__dict__
        for marker in ("_with", "_nested"):
            if relationships := own.get(marker):
                result[marker] = relationships
                for relationship in relationships:
                    result[relationship] = self.get(relationship)

        result["_row"] = self._row.as_json() if self._row else ""
        return result

    def __setstate__(self, state: AnyDict) -> None:
        """
        Used by dill when loading from a bytestring.
        """
        # as_dict also includes table info, so dump as json to only get the actual row data
        # then create a new (more empty) row object:
        state["_row"] = Row(json.loads(state["_row"]))
        self.__dict__ |= state
        if stock_hydration(type(self)):
            store_instance_methods(self, self.__dict__)
        else:
            self._setup_instance_methods()

    @classmethod
    def _sql(cls) -> str:
        """
        Generate SQL Schema for this table via pydal2sql (if 'migrations' extra is installed).
        """
        try:
            import pydal2sql
        except ImportError as e:  # pragma: no cover
            raise RuntimeError("Can not generate SQL without the 'migration' extra or `pydal2sql` installed!") from e

        return pydal2sql.generate_sql(cls)  # ty: ignore[invalid-argument-type]

    def render(self, fields: list[Field] | None = None, compact: bool = False) -> t.Self:
        """
        Renders a copy of the object with potentially modified values.

        Args:
            fields: A list of fields to render. Defaults to all representable fields in the table.
            compact: Whether to return only the value of the first field if there is only one field.

        Returns:
            A copy of the object with potentially modified values.
        """
        assert self._db is not None, "TypedTable.render() requires a bound database"
        assert self._table is not None, "TypedTable.render() requires a bound table"
        assert self._relationships is not None, "TypedTable.render() requires relationship metadata"
        row = copy.deepcopy(self)
        keys = list(row)
        if not fields:
            fields = [self._table[f] for f in self._table._fields]
            fields = [f for f in fields if isinstance(f, Field) and f.represent]

        for field in fields:
            if field._table == self._table:
                row[field.name] = self._db.represent(
                    "rows_render",
                    field,
                    row[field.name],
                    row,
                )
            # else: relationship, different logic:

        for relation_name in getattr(row, "_with", []):
            if relation := self._relationships.get(relation_name):  # pragma: no branch - _with holds joined names
                relation_table = relation.table
                if isinstance(relation_table, str):
                    relation_table = self._db[relation_table]
                assert relation_table is not None, f"Relationship {relation_name!r} has no table"

                relation_row = row[relation_name]

                if relation_row is None:
                    row[relation_name] = None
                elif isinstance(relation_row, list):
                    # list of rows
                    combined = []

                    for related_og in relation_row:
                        related = copy.deepcopy(related_og)
                        for fieldname in related:
                            field = relation_table[fieldname]  # ty: ignore[not-subscriptable]
                            related[field.name] = self._db.represent(
                                "rows_render",
                                field,
                                related[field.name],
                                related,
                            )
                        combined.append(related)

                    row[relation_name] = combined
                else:
                    # 1 row
                    assert relation_row is not None, f"Relationship {relation_name!r} has no row"
                    for fieldname in relation_row:
                        field = relation_table[fieldname]  # ty: ignore[not-subscriptable]
                        row[relation_name][fieldname] = self._db.represent(
                            "rows_render",
                            field,
                            relation_row[field.name],
                            relation_row,
                        )

        if compact and len(keys) == 1 and keys[0] != "_extra":  # pragma: no cover
            return t.cast(t.Self, row[keys[0]])
        return row


# backwards compat:
TypedRow = TypedTable


def store_instance_methods(instance: TypedTable, storage: dict[str, t.Any]) -> None:
    """Store the instance methods directly in the instance's __dict__, as __setattr__ does for callables."""
    storage["as_dict"] = instance._as_dict
    storage["__json__"] = storage["as_json"] = instance._as_json
    storage["as_xml"] = instance._as_xml
    storage["update"] = instance._update
    storage["delete_record"] = instance._delete_record
    storage["update_record"] = instance._update_record


def _plain_storage(storage: dict[t.Any, t.Any]) -> bool:
    """Check whether a pydal Row with this __dict__ resolves every key to storage[key], as rows from a select do."""
    return (
        "_extra" not in storage  # row[key] would look in _extra first
        and "keys" not in storage  # dict.update(row) would call this instead of Row.keys
        and storage.keys().isdisjoint(_ROW_DATA_DESCRIPTORS)
        and set(map(type, storage)) == _STR_ONLY  # row[key] looks up str(key)
    )


# how pydal's Row.as_dict handles values of the exact types found in ordinary rows
_AS_DICT_KEEPS = frozenset(
    {types.NoneType, str, int, float, bool, list, dict, dt.date, dt.datetime, dt.time}  # as they are
)
_AS_DICT_CONVERTS: dict[type, t.Callable[[t.Any], t.Any]] = {Reference: int, decimal.Decimal: float}
_AS_DICT_DROPS = frozenset({RecordUpdater, RecordDeleter, LazySet})
_ROW_AS_DICT = Row.as_dict  # as it was at import


def row_as_dict(row: Row) -> AnyDict:
    """Return the same result as `row.as_dict()` in one pass when the row holds only the types listed above."""
    storage = row.__dict__
    if type(row) is not Row or Row.as_dict is not _ROW_AS_DICT or not _plain_storage(storage):
        return row.as_dict()

    result: AnyDict = {}
    for key, value in storage.items():
        value_type = type(value)
        if value_type in _AS_DICT_KEEPS:
            result[key] = value
        elif value_type in _AS_DICT_CONVERTS:
            result[key] = _AS_DICT_CONVERTS[value_type](value)
        elif value_type not in _AS_DICT_DROPS:
            return row.as_dict()
    return result


_BACK_REFERENCES: "weakref.WeakKeyDictionary[type, tuple[t.Any, tuple[str, ...]]]" = weakref.WeakKeyDictionary()


def back_reference_names(cls: type[_TypedTable]) -> tuple[str, ...]:
    """
    Return the names of model relationships that pydal's back-references would hide.

    pydal adds a LazySet to each row under the name of each table that references it. A relationship with the same name
    (`sidekick` for the table `sidekick`) takes precedence so its lazy policy applies.
    """
    table = _type_getattribute(cls, "_table")
    relationships = _type_getattribute(cls, "_relationships")
    if table is None or not relationships:
        return ()

    # tables and relationships that are defined later can add names
    state = (id(table), len(table._referenced_by), len(relationships))
    known = _BACK_REFERENCES.get(cls)
    if known is None or known[0] != state:
        link = table._db._referee_name
        added = {link % {"table": field.tablename, "field": field.name} for field in table._referenced_by if link}
        known = _BACK_REFERENCES[cls] = state, tuple(name for name in relationships if name in added)
    return known[1]


def drop_back_references(own: dict[str, t.Any], names: tuple[str, ...]) -> None:
    """
    Remove pydal's back-reference sets from the instance's __dict__ (see back_reference_names). The row keeps them.
    """
    for name in names:
        if type(own.get(name)) is LazySet:
            del own[name]


# plain class attribute lookup, without TableMeta.__getattribute__'s check for a column of that name
_type_getattribute = type.__getattribute__
_STR_ONLY = {str}
# TypedTable's own versions, as they were at import (see TypedTable.__new__)
_SETATTR = TypedTable.__setattr__
_SETUP_INSTANCE_METHODS = TypedTable._setup_instance_methods
# the names _setup_instance_methods sets on every instance
_INSTANCE_METHODS = ("as_dict", "__json__", "as_json", "as_xml", "update", "delete_record", "update_record")
_INSTANCE_ATTRIBUTES = ("_row", "_rows", "_with", "_nested", *_INSTANCE_METHODS)
_PLAIN_INSTANCE_METHODS: "weakref.WeakKeyDictionary[type, bool]" = weakref.WeakKeyDictionary()


def _plain_instance_methods(cls: type) -> bool:
    """Check whether setattr would only store the instance methods in the instance's __dict__ (once per class)."""
    try:
        return _PLAIN_INSTANCE_METHODS[cls]
    except KeyError:
        plain = _PLAIN_INSTANCE_METHODS[cls] = not any(
            # TypedTable.__setattr__ calls a mixin's __setattr__ later in the MRO for every assignment
            ("__setattr__" in vars(klass) and klass is not TypedTable and klass is not object)
            # a data descriptor (e.g. a property) of that name on the model would receive the assignment instead
            or any(
                hasattr(type(vars(klass)[name]), "__set__") or hasattr(type(vars(klass)[name]), "__delete__")
                for name in _INSTANCE_ATTRIBUTES
                if name in vars(klass)
            )
            for klass in cls.__mro__
        )
        return plain


# hooks a model can define to run its own code during row hydration
_HYDRATION_HOOKS = ("__new__", "__init__", "__setattr__", "__setitem__", "_setup_instance_methods", "from_row")


def _hydration_hook(cls: type, name: str) -> t.Any:
    """Return the current implementation of the hook on `cls`. TableMeta binds `from_row` to the class."""
    found = _type_getattribute(cls, name)
    return getattr(found, "__func__", found)


# TypedTable's own versions, as they were at import
_STOCK_HOOKS = tuple((name, _hydration_hook(TypedTable, name)) for name in _HYDRATION_HOOKS)
_STOCK_HYDRATION: "weakref.WeakKeyDictionary[type, bool]" = weakref.WeakKeyDictionary()


def stock_hydration(cls: type) -> bool:
    """Check whether this model uses only TypeDAL's own code to build instances."""
    # cache the initial check per class and check for replaced hooks on the model or TypedTable each time
    return _defined_with_stock_hydration(cls) and all(_hydration_hook(cls, name) is hook for name, hook in _STOCK_HOOKS)


def _defined_with_stock_hydration(cls: type) -> bool:
    """Check whether the model and all its bases, including mixins, use default instance construction."""
    try:
        return _STOCK_HYDRATION[cls]
    except KeyError:
        stock = _STOCK_HYDRATION[cls] = (
            type(cls) is TableMeta
            and not any(
                name in vars(klass)
                for klass in cls.__mro__
                if klass not in (TypedTable, _TypedTable, object)
                for name in _HYDRATION_HOOKS
            )
            and _plain_instance_methods(cls)
        )
        return stock


# TableMeta's own _ensure_table_defined, as it was at import (see TypedTable.__new__)
_ENSURE_TABLE = TableMeta._ensure_table_defined
_META_GETATTRIBUTE = TableMeta.__getattribute__
# names that Row looks up on the class before checking instance storage (__class__, __dict__, ...)
_ROW_DATA_DESCRIPTORS = frozenset(
    name
    for klass in Row.__mro__
    for name, found in vars(klass).items()
    if hasattr(type(found), "__set__") or hasattr(type(found), "__delete__")
)


# note: at the bottom to prevent circular import issues:
from .fields import TypedField, is_typed_field  # noqa: E402
from .query_builder import QueryBuilder, _rewrite_tables  # noqa: E402
from .relationships import Relationship, resolve_relationship_type  # noqa: E402
from .serializers.typescript import TypedDictRegistry  # noqa: E402
