"""
Core functionality of TypeDAL.
"""

from __future__ import annotations

# noinspection PyUnusedImports
import asyncio
import datetime as dt
import functools
import sys
import typing as t
import warnings
from pathlib import Path
from typing import Optional

import pydal
from pydal.base import TABLE_ARGS
from pydal.helpers.classes import ExecutionHandler

from .asynchronous import (
    AsyncSession,
    BlockingAccessHandler,
    ConnectionWorkerPool,
    ReadWorker,
    current_session,
    read_workers_supported,
    run_async,
)
from .config import LazyPolicy, TypeDALConfig, default_async_workers, load_config
from .extensions import install_extensions
from .helpers import (
    SYSTEM_SUPPORTS_TEMPLATES,
    default_representer,
    sql_escape_template,
    sql_expression,
    to_snake,
)
from .serializers.typescript import TypedDictRegistry
from .set_types import is_raw_condition, set_for

# noinspection PyUnusedImports
from .types import CacheStatus, Expression, Field, Template, UpdateSet

try:
    # python 3.14+
    from annotationlib import ForwardRef
except ImportError:  # pragma: no cover
    # python 3.13-
    from typing import ForwardRef

if t.TYPE_CHECKING:
    from .fields import TypedField
    from .query_builder import QueryBuilder
    from .types import AnyDict, DefineKwargs, Rows, T_Query, Table


def _expression_subclasses() -> t.Iterator[type[Expression]]:
    """
    Yield Expression and every (nested) subclass currently loaded, e.g. Field and TypedField.
    """
    seen: set[type[Expression]] = {Expression}
    stack: list[type[Expression]] = [Expression]
    while stack:
        for subclass in stack.pop().__subclasses__():
            if subclass not in seen:  # pragma: no branch - only multiple inheritance revisits a class
                seen.add(subclass)
                stack.append(subclass)

    return iter(seen)


@functools.cache
def _own_attributes(cls: type) -> frozenset[str]:
    """
    Return public attribute names defined on `cls` that do not exist on `pydal.DAL`.
    """
    return frozenset(name for name in dir(cls) if not name.startswith("_") and not hasattr(pydal.DAL, name))


def _purge_dialect_expressions(adapter: t.Any) -> None:
    """
    Undo pydal's global dialect-expression registration for a closed adapter.

    Some dialects (currently Postgres and Snowflake) register extra Expression methods
    (e.g. `.dow`, `.doy`) by stashing a wrapper per name in the process-wide, class-level
    `Expression._dialect_expressions_` dict. `Expression.__new__` then copies each wrapper
    onto every instantiated Expression subclass (Field, TypedField, ...) as a bound method.
    Both of those are permanent references living outside of any object graph tied to a
    specific db, so they are not reference cycles: closing the adapter and even running
    `gc.collect()` will not free it, and with it the entire db (tables, fields, models)
    it belongs to, for the lifetime of the process, unless explicitly undone here.
    """
    expressions = Expression._dialect_expressions_
    stale = [
        name
        for name, wrapper in expressions.items()
        if getattr(getattr(wrapper, "dialect", None), "adapter", None) is adapter
    ]

    if not stale:
        return

    for name in stale:
        del expressions[name]

    for cls in _expression_subclasses():
        for name in stale:
            if name in cls.__dict__:
                delattr(cls, name)


# note: these functions can not be moved to a different file,
#  because then they will have different globals and it breaks!


def evaluate_forward_reference_312(fw_ref: ForwardRef, namespace: t.Mapping[str, type]) -> type:  # pragma: no cover
    """
    Extract the original type from a forward reference string.

    Variant for python 3.12 and below
    """
    return t.cast(
        type,
        fw_ref._evaluate(  # ty: ignore[deprecated]
            localns=locals(),
            globalns=globals() | dict(namespace),
            recursive_guard=frozenset(),
        ),
    )


def evaluate_forward_reference_313(fw_ref: ForwardRef, namespace: t.Mapping[str, type]) -> type:  # pragma: no cover
    """
    Extract the original type from a forward reference string.

    Variant for python 3.13
    """
    return t.cast(
        type,
        fw_ref._evaluate(  # ty: ignore[deprecated]
            localns=locals(),
            globalns=globals() | dict(namespace),
            recursive_guard=frozenset(),
            type_params=(),  # suggested since 3.13 (warning) and not supported before. Mandatory after 1.15!
        ),
    )


def evaluate_forward_reference_314(fw_ref: ForwardRef, namespace: t.Mapping[str, type]) -> type:  # pragma: no cover
    """
    Extract the original type from a forward reference string.

    Variant for python 3.14 (and hopefully above)
    """
    return t.cast(
        type,
        fw_ref.evaluate(
            locals=locals(),
            globals=globals() | dict(namespace),
            type_params=(),
        ),
    )


def evaluate_forward_reference(
    fw_ref: ForwardRef,
    namespace: t.Mapping[str, type] | None = None,
) -> type:  # pragma: no cover
    """
    Extract the original type from a forward reference string.

    Automatically chooses strategy based on current Python version.
    """
    if sys.version_info.minor < 13:
        return evaluate_forward_reference_312(fw_ref, namespace=namespace or {})
    elif sys.version_info.minor == 13:
        return evaluate_forward_reference_313(fw_ref, namespace=namespace or {})
    else:
        return evaluate_forward_reference_314(fw_ref, namespace=namespace or {})


def resolve_annotation_313(ftype: str, namespace: t.Mapping[str, type] | None = None) -> type:  # pragma: no cover
    """
    Resolve an annotation that's in string representation.

    Variant for Python 3.13
    """
    fw_ref: ForwardRef = t.get_args(t.Type[ftype])[0]  # ty: ignore[invalid-type-form]
    return evaluate_forward_reference(fw_ref, namespace=namespace)


def resolve_annotation_314(ftype: str, namespace: t.Mapping[str, type] | None = None) -> type:  # pragma: no cover
    """
    Resolve an annotation that's in string representation.

    Variant for Python 3.14 + using annotationlib
    """
    fw_ref = ForwardRef(ftype)
    return evaluate_forward_reference(fw_ref, namespace=namespace)


def resolve_annotation(ftype: str, namespace: t.Mapping[str, type] | None = None) -> type:  # pragma: no cover
    """
    Resolve an annotation that's in string representation.

    Automatically chooses strategy based on current Python version.
    """
    if sys.version_info.major != 3:
        raise EnvironmentError("Only python 3 is supported.")
    elif sys.version_info.minor <= 13:
        return resolve_annotation_313(ftype, namespace=namespace)
    else:
        return resolve_annotation_314(ftype, namespace=namespace)


if t.TYPE_CHECKING:
    # `pydal.DAL` is exported by pydal-stubs as a gradual alias, so subclassing
    # it directly would make TypeDAL inherit from `Any` and lose the whole pydal
    # API. `DALBase` is the nominal surface; it exists only for type checkers.
    from pydal.base import DALBase as _TypeDALBase
else:
    _TypeDALBase = pydal.DAL


class TypeDAL(_TypeDALBase):
    """
    Drop-in replacement for pyDAL with layer to convert class-based table definitions to classical pydal define_tables.
    """

    _config: TypeDALConfig
    _builder: TableDefinitionBuilder

    # similar to the insert/update/delete hooks at table-level but for .collect/.execute:
    # note: return values are ignored!
    _before_collect: list[t.Callable[["QueryBuilder[t.Any]"], None]]
    _after_collect: list[t.Callable[["QueryBuilder[t.Any]", "TypedRows[t.Any]", "Rows"], None]]
    _before_execute: list[t.Callable[["QueryBuilder[t.Any]"], None]]
    _after_execute: list[t.Callable[["QueryBuilder[t.Any]", "Rows"], None]]

    # thread offload engine backing every `*_async` method (see typedal.asynchronous):
    _async_workers: ConnectionWorkerPool
    _async_readers: ConnectionWorkerPool | None

    # pydal runs these around every statement; drop BlockingAccessHandler to disable the guard.
    execution_handlers: list[type[ExecutionHandler]] = [
        *_TypeDALBase.execution_handlers,
        BlockingAccessHandler,
    ]

    def __init__(
        self,
        uri: Optional[str] = None,  # default from config or 'sqlite:memory'
        pool_size: int | None = None,  # default 1 if sqlite else 3
        folder: Optional[str | Path] = None,  # default 'databases' in config
        db_codec: str = "UTF-8",
        check_reserved: Optional[list[str]] = None,
        migrate: Optional[bool] = None,  # default True by config
        fake_migrate: Optional[bool] = None,  # default False by config
        migrate_enabled: bool = True,
        fake_migrate_all: bool = False,
        decode_credentials: bool = False,
        driver_args: Optional[AnyDict] = None,
        adapter_args: Optional[AnyDict] = None,
        attempts: int = 5,
        auto_import: bool = False,
        bigint_id: bool = False,
        debug: bool = False,
        lazy_tables: bool = False,
        db_uid: Optional[str] = None,
        after_connection: t.Callable[..., t.Any] | None = None,
        tables: Optional[list[str]] = None,
        ignore_field_case: bool = True,
        entity_quoting: bool = True,
        table_hash: Optional[str] = None,
        enable_typedal_caching: bool | None = None,
        use_pyproject: bool | str = True,
        use_env: bool | str = True,
        connection: Optional[str] = None,
        config: Optional[TypeDALConfig] = None,
        lazy_policy: LazyPolicy | None = None,
        async_workers: Optional[int] = None,  # default: `default_async_workers(pool_size)`
        async_read_workers: Optional[int] = None,
    ) -> None:
        """
        Adds some internal tables after calling pydal's default init.

        Set enable_typedal_caching to False to disable this behavior.
        """
        config = config or load_config(connection, _use_pyproject=use_pyproject, _use_env=use_env)
        # nobody named `async_workers`, so it is still derived from `pool_size` - which the
        # update below may change.
        derived_workers = config.async_workers == default_async_workers(config.pool_size)
        config.update(
            database=uri,
            dialect=uri.split(":")[0] if uri and ":" in uri else None,
            folder=str(folder) if folder is not None else None,
            migrate=migrate,
            fake_migrate=fake_migrate,
            caching=enable_typedal_caching,
            pool_size=pool_size,
            lazy_policy=lazy_policy,
            async_workers=async_workers,
            async_read_workers=async_read_workers,
        )

        if async_workers is None and derived_workers:
            config.update(async_workers=default_async_workers(config.pool_size))

        self._config = config
        self.db = self
        self._builder = TableDefinitionBuilder(self)

        self._before_collect = []
        self._after_collect = []
        self._before_execute = []
        self._after_execute = []

        # one worker thread is one pydal connection, so the bound is the connection bound.
        # `pool_size` is only a floor: with fewer workers than concurrently open sessions, a
        # session that awaits another one (a child task, say) waits for a worker that is only
        # released when it itself finishes. no threads are started until the first async call.
        self._async_workers = ConnectionWorkerPool(self, config.async_workers)
        self._async_readers = None

        if config.folder:
            Path(config.folder).mkdir(exist_ok=True)

        super().__init__(
            config.database,
            config.pool_size,
            config.folder,
            db_codec,
            check_reserved,
            config.migrate,
            config.fake_migrate,
            migrate_enabled,
            fake_migrate_all,
            decode_credentials,
            driver_args,
            adapter_args,
            attempts,
            auto_import,
            bigint_id,
            debug,
            lazy_tables,
            db_uid,
            after_connection,
            tables,
            ignore_field_case,
            entity_quoting,
            table_hash,
        )

        install_extensions(self._adapter)

        if config.async_read_workers > 0 and read_workers_supported(self._adapter):
            self._async_readers = ConnectionWorkerPool(
                self, config.async_read_workers, worker_class=ReadWorker, name="typedal-async-read"
            )

        if config.caching:
            define_cache_models(self)

    def define_table(self, tablename: str, *fields: Field | Table | str, **kwargs: t.Any) -> Table:
        """
        Define a pydal table, allowing names that collide with TypeDAL attributes.

        pydal rejects table names that already exist as attributes on the DAL instance. For names added by
        TypeDAL, this defines the table and binds it to `db.<tablename>`, shadowing the attribute on this
        instance only. TypeDAL calls its own methods via the class; callers can reach a shadowed method the
        same way (e.g. `TypeDAL.session(db)`).
        """
        if not isinstance(tablename, str) or tablename in self.tables or tablename not in _own_attributes(type(self)):
            # redefines pass through: pydal skips its attribute check for tables already in self.tables
            return super().define_table(tablename, *fields, **kwargs)

        # pydal's define_table checks, without hasattr(self, tablename):
        if invalid_kwargs := set(kwargs) - TABLE_ARGS:
            raise SyntaxError(f'invalid table "{tablename}" attributes: {invalid_kwargs}')
        if not fields and "fields" in kwargs:
            fields = kwargs["fields"]
        if self._check_reserved:
            self.check_reserved_keyword(tablename)

        # define eagerly: lazy tables rely on __getattr__, which is bypassed when a class attribute exists
        table = self.lazy_define_table(tablename, *fields, **kwargs)
        self.tables.append(tablename)
        return table

    def session(self) -> AsyncSession:
        """
        Open an async transaction: `async with db.session(): ...`.

        Inside the block, every `*_async` call and every `await session.run_sync(...)` runs on one
        worker thread, hence one connection, hence one transaction - committed when the block
        ends, rolled back if it raised. Outside a session, `*_async` calls commit individually.

        The session belongs to the task that opened it. A task started inside the block
        (`create_task`, `gather`) does not join it; those calls autocommit as usual.
        """
        return AsyncSession(self)

    async def run_sync[**P, T](self, fn: t.Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """
        Run sync TypeDAL code on a worker thread without blocking the event loop.

        Inside a session it joins that transaction; outside one it commits on return.
        """
        return await run_async(self, fn, *args, **kwargs)

    async def commit_async(self) -> None:
        """
        Commit the current async session's transaction.

        Outside a session there is nothing to commit: flat `*_async` calls already committed.
        """
        if session := current_session(self):
            await session.commit()

    async def rollback_async(self) -> None:
        """
        Roll back the current async session's transaction.

        Outside a session there is nothing to roll back: flat `*_async` calls already committed.
        """
        if session := current_session(self):
            await session.rollback()

    async def executesql_async(self, *args: t.Any, **kwargs: t.Any) -> list[t.Any]:
        """
        Async twin of `executesql()`.
        """
        return await run_async(self, self.executesql, *args, **kwargs)

    async def close_async(self) -> None:
        """
        Stop the async worker threads, closing the connection each one holds.

        Only needed when the database outlives its async usage; `close()` does this too.
        """
        await asyncio.get_running_loop().run_in_executor(None, self._shutdown_async_workers)

    def _shutdown_async_workers(self) -> None:
        try:
            self._async_workers.shutdown()
        finally:
            if self._async_readers is not None:
                self._async_readers.shutdown()

    def close(self) -> None:
        """Close the database connection and unbind all defined TypedTable models."""
        self._shutdown_async_workers()
        adapter = self._adapter
        try:
            super().close()
        finally:
            for model in set(self._builder.class_map.values()):
                # a model defined on several databases is bound to the last one; leave that binding be:
                if model._db is self:
                    model.unbind()
            self._builder.class_map.clear()

            if adapter is not None:  # pragma: no branch - defensive cleanup
                adapter.db = None
                _purge_dialect_expressions(adapter)

            for table_name in tuple(getattr(self, "tables", ())):
                table: Table | None = getattr(self, table_name, None)
                if table is None:  # pragma: no cover
                    continue

                for hook_name in (
                    "_before_insert",
                    "_after_insert",
                    "_before_update",
                    "_after_update",
                    "_before_delete",
                    "_after_delete",
                ):
                    hooks = getattr(table, hook_name, None)
                    if isinstance(hooks, list):  # pragma: no branch - defensive cleanup
                        hooks.clear()

                if hasattr(table, "_db"):  # pragma: no branch - defensive cleanup
                    table._db = None

                for field_name in getattr(table, "fields", ()):
                    field: Field | None = getattr(table, field_name, None)
                    if field is None:  # pragma: no cover
                        continue

                    if hasattr(field, "_db"):  # pragma: no branch - defensive cleanup
                        field._db = None
                    if hasattr(field, "db"):  # pragma: no branch - defensive cleanup
                        field.db = None
                    if hasattr(field, "table"):  # pragma: no branch - defensive cleanup
                        field.table = None
                    if hasattr(field, "_table"):  # pragma: no branch - defensive cleanup
                        field._table = None
                    if hasattr(field, "requires"):  # pragma: no branch - defensive cleanup
                        field.requires = []

    def _savepoint(self) -> str | None:
        """Start a savepoint when there may be uncommitted work, or return None if that isn't possible or needed."""
        adapter = self._adapter
        name = "typedal_try_define"
        # on SQLite, a savepoint outside a transaction would start one
        supported = adapter.dbengine in ("postgres", "mysql") or getattr(adapter.connection, "in_transaction", False)
        if not supported or getattr(adapter.connection, "autocommit", False) is True:
            return None
        try:
            adapter.execute(f"SAVEPOINT {name}")
        except Exception:
            # the transaction has already failed, so it can only be rolled back
            return None
        return name

    def _rollback_to(self, savepoint: str | None) -> None:
        if savepoint:
            try:
                self._adapter.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                return
            except Exception:  # noqa: S110
                # a commit removed the savepoint (and saved the caller's writes); MySQL commits on DDL
                pass
        self.rollback()

    def try_define[T: t.Any](self, model: t.Type[T], verbose: bool = False) -> t.Type[T]:
        """
        Try to define a model with migrate or fall back to fake migrate.
        """
        savepoint = self._savepoint()
        try:
            return type(self).define(self, model, migrate=self._migrate)
        except Exception as e:
            # clean up, but keep what the caller wrote before this:
            self._rollback_to(savepoint)
            # check instance attributes only so a matching class method is not passed to delattr
            if (tablename := type(self).to_snake(model.__name__)) and tablename in vars(self):  # pragma: no branch
                delattr(self, tablename)

            if verbose:
                warnings.warn(
                    f"{model} could not be migrated, try faking",
                    source=e,
                    category=RuntimeWarning,
                    stacklevel=2,
                )

            # try again:
            return type(self).define(self, model, migrate=self._migrate, fake_migrate=self._migrate, redefine=True)

    default_kwargs: t.ClassVar[AnyDict] = {
        # fields are 'required' (notnull) by default:
        "notnull": True,
    }

    @t.overload
    def define[T: t.Any](
        self,
        maybe_cls: None = None,
        **kwargs: t.Unpack[DefineKwargs],
    ) -> t.Callable[[t.Type[T]], t.Type[T]]:
        """
        Typing Overload for define without a class.

        @db.define()
        class MyTable(TypedTable): ...
        """

    @t.overload
    def define[T: t.Any](self, maybe_cls: t.Type[T], **kwargs: t.Unpack[DefineKwargs]) -> t.Type[T]:
        """
        Typing Overload for define with a class.

        @db.define
        class MyTable(TypedTable): ...
        """

    def define[T: t.Any](
        self,
        maybe_cls: t.Type[T] | None = None,
        **kwargs: t.Unpack[DefineKwargs],
    ) -> t.Type[T] | t.Callable[[t.Type[T]], t.Type[T]]:
        """
        Define a `TypedTable` class on this database.

        Can be used as a decorator on a class that inherits `TypedTable`,
          or as a regular method if you need to define your classes before you have access to a 'db' instance.

        You can also pass extra arguments to db.define_table.
            See http://www.web2py.com/books/default/chapter/29/06/the-database-abstraction-layer#Table-constructor

        Example:
            @db.define
            class Person(TypedTable):
                ...

            class Article(TypedTable):
                ...

            # at a later time:
            db.define(Article)

        Returns:
            the result of pydal.define_table
        """

        def wrapper(cls: t.Type[T]) -> t.Type[T]:
            """Define and return a TypedTable class bound to this DB instance."""
            return self._builder.define(cls, **kwargs)

        if maybe_cls:
            return wrapper(maybe_cls)

        return wrapper

    def __call__(self, *_args: T_Query, **kwargs: t.Any) -> "TypedSet":
        """
        A db instance can be called directly to perform a query.

        Usually, only a query is passed.

        Example:
            db(query).select()

        """
        # heterogeneous on purpose: this list is splatted across pydal's
        # (query, ignore_common_filters) parameters.
        args: list[t.Any] = list(_args)
        if args:
            cls = args[0]
            if isinstance(cls, bool):
                raise ValueError("Don't actually pass a bool to db()! Use a query instead.")

            if isinstance(cls, type) and issubclass(type(cls), type) and issubclass(cls, TypedTable):
                # table defined without @db.define decorator!
                _cls: t.Type[TypedTable] = cls
                args[0] = _cls.id != None

        _set = super().__call__(*args, **kwargs)
        return t.cast(TypedSet, _set)

    def where(self, query: T_Query | AnyDict | None = None, ignore_common_filters: bool | None = None) -> "UpdateSet":
        """Build a PyDAL Set with TypeDAL's affected-ID update callbacks."""
        condition: t.Any = query
        if not is_raw_condition(condition):
            condition = super().where(query, ignore_common_filters=ignore_common_filters).query
        return set_for(self, condition, ignore_common_filters)

    def __getitem__(self, key: str) -> "Table":
        """
        Allows dynamically accessing a table by its name as a string.

        If you need the TypedTable class instead of the pydal table, use find_model instead.

        Example:
            db['users'] -> user
        """
        return super().__getitem__(str(key))

    def find_model(self, table_name: str) -> t.Type["TypedTable"] | None:
        """
        Retrieves a mapped table class by its name.

        This method searches for a table class matching the given table name
        in the defined class map dictionary. If a match is found, the corresponding
        table class is returned; otherwise, None is returned, indicating that no
        table class matches the input name.

        Args:
            table_name: The rname of the table to retrieve the mapped class for.

        Returns:
            The mapped table class if it exists, otherwise None.
        """
        return self._builder.class_map.get(table_name, None)

    @property
    def _class_map(self) -> dict[str, t.Type["TypedTable"]]:
        # alias for backward-compatibility
        return self._builder.class_map

    def _known_classes(self) -> dict[str, t.Type["TypedTable"]]:
        """
        Return currently defined TypedTable classes keyed by class name.

        Useful when resolving forward references in annotations/relationships.
        """
        return {table.__name__: table for table in self._class_map.values()}

    @staticmethod
    def to_snake(camel: str) -> str:
        """
        Moved to helpers, kept as a static method for legacy reasons.
        """
        return to_snake(camel)

    def executesql(
        self,
        query: str | Template,
        placeholders: t.Iterable[str] | dict[str, str] | None = None,
        as_dict: bool = False,
        fields: t.Iterable[Field | TypedField[t.Any]] | None = None,
        colnames: t.Iterable[str] | None = None,
        as_ordered_dict: bool = False,
    ) -> list[t.Any]:
        """
        Executes a raw SQL statement or a TypeDAL template query.

        If `query` is provided as a `Template` and the system supports template
        rendering, it will be processed with `sql_escape_template` before being
        executed. Otherwise, the query is passed to the underlying DAL as-is.

        Args:
            query (str | Template): The SQL query to execute, either a plain
                string or a `Template` (created via the `t""` syntax).
            placeholders (Iterable[str] | dict[str, str] | None, optional):
                Parameters to substitute into the SQL statement. Can be a sequence
                (for positional parameters) or a dictionary (for named parameters).
                Usually not applicable when using a t-string, since template
                expressions handle interpolation directly.
            as_dict (bool, optional): If True, return rows as dictionaries keyed by
                column name. Defaults to False.
            fields (Iterable[Field | TypedField] | None, optional): Explicit set of
                fields to map results onto. Defaults to None.
            colnames (Iterable[str] | None, optional): Explicit column names to use
                in the result set. Defaults to None.
            as_ordered_dict (bool, optional): If True, return rows as `OrderedDict`s
                preserving column order. Defaults to False.

        Returns:
            list[t.Any]: The query result set. Typically a list of tuples if
            `as_dict` and `as_ordered_dict` are False, or a list of dict-like
            objects if those flags are enabled.
        """
        if SYSTEM_SUPPORTS_TEMPLATES and isinstance(query, Template):  # pragma: no cover
            query = sql_escape_template(self, query)

        rows: list[t.Any] = super().executesql(
            query,
            placeholders=placeholders,
            as_dict=as_dict,
            fields=fields,
            colnames=colnames,
            as_ordered_dict=as_ordered_dict,
        )

        return rows

    def sql_expression(
        self,
        sql_fragment: str | Template,
        *raw_args: t.Any,
        output_type: str | None = None,
        **raw_kwargs: t.Any,
    ) -> Expression:
        """
        Creates a pydal Expression object representing a raw SQL fragment.

        Args:
            sql_fragment: The raw SQL fragment.
                In python 3.14+, this can also be a t-string. In that case, don't pass other args or kwargs.
            *raw_args: Arguments to be interpolated into the SQL fragment.
            output_type: The expected output type of the expression.
            **raw_kwargs: Keyword arguments to be interpolated into the SQL fragment.

        Returns:
            A pydal Expression object.
        """
        return sql_expression(self, sql_fragment, *raw_args, output_type=output_type, **raw_kwargs)

    def memoize[T: t.Any](
        self,
        func: t.Callable[..., T],
        # should be TypedRows[TypedTable] or TypedTable but for some reason that breaks
        *args: t.Any,
        key: str | None = None,
        ttl: int | dt.timedelta | dt.datetime | None = None,
        # should be P.kwargs but for some reason that breaks
        **kwargs: t.Any,
    ) -> tuple[T, CacheStatus]:
        """
        Cache the result of a function applied to TypedRow(s).

        Tracks dependencies on the table(s) so the cache invalidates
        when those rows are updated/deleted.

        Args:
            func: Function to cache
            *args: Can contain TypedRow, TypedRows, or other args
            key: Cache key (required for lambdas)
            ttl: Time to live in seconds/timedelta, or datetime to expire at
            **kwargs: Passed to func

        Returns:
            Cached result or fresh computation
        """
        return memoize(self, func, *args, key=key, ttl=ttl, **kwargs)  # ty: ignore[invalid-argument-type]

    def as_typescript(self, *tables: str | type[TypedTable]) -> str:
        """
        Generate a TypeScript schema string for all currently defined typedal models.
        """
        TypedDictRegistry.clear()  # clean registry in order to apply 'tables' filtering
        registry = TypedDictRegistry()

        do_filter: t.Callable[[str], bool]
        if tables:
            names = {
                model.__name__
                for table in tables
                if (model := (type(self).find_model(self, table) if isinstance(table, str) else table))
            }

            do_filter = lambda name: name in names  # noqa: E731
        else:
            do_filter = lambda name: not name.startswith("_")  # noqa: E731

        # Ensure all currently defined models are registered into the TypedDict registry/world.
        for model in self._class_map.values():
            if do_filter(model.__name__):
                model.as_typeddict()

        return registry.get_typescript("as_typescript")


TypeDAL.representers.setdefault("rows_render", default_representer)

# note: these imports exist at the bottom of this file to prevent circular import issues:

from .fields import *  # noqa: E402 F403 # isort: skip ; to fill globals() scope
from .define import TableDefinitionBuilder  # noqa: E402
from .rows import TypedRows, TypedSet  # noqa: E402
from .tables import TypedTable  # noqa: E402

from .caching import (  # isort: skip # noqa: E402
    define_cache_models,
    memoize,
)
