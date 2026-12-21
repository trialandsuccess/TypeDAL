"""
Contains base functionality related to Rows (raw result of a database query).
"""

from __future__ import annotations

import csv
import json
import typing as t

from .asynchronous import run_async
from .core import TypeDAL
from .fields import TypedField
from .helpers import mktable, paused_gc
from .query_builder import QueryBuilder
from .serializers import as_json
from .tables import TypedTable, _plain_storage, _TypedTable, stock_hydration
from .types import (
    AnyDict,
    Field,
    Metadata,
    PaginateDict,
    Pagination,
    Query,
    Row,
    Rows,
    Set,
    T_MetaInstance,
)


class TypedRows(t.Collection[T_MetaInstance], Rows):
    """
    Slighly enhaned and typed functionality on top of pydal Rows (the result of a select).
    """

    records: dict[int, T_MetaInstance]
    # _rows: Rows
    model: t.Type[T_MetaInstance]
    metadata: Metadata

    # pseudo-properties: actually stored in _rows
    db: TypeDAL
    colnames: list[str]
    fields: list[Field]
    colnames_fields: list[Field]
    response: list[tuple[t.Any, ...]]

    def __init__(
        self,
        rows: Rows,
        model: t.Type[T_MetaInstance],
        records: dict[int, T_MetaInstance] | None = None,
        metadata: Metadata | None = None,
        raw: dict[int, list[Row]] | None = None,
        _rows_assigned: bool = False,
    ) -> None:
        """
        Should not be called manually!

        Normally, the `records` from an existing `Rows` object are used
            but these can be overwritten with a `records` dict.
        `metadata` can be t.Any (un)structured data
        `model` is a Typed Table class
        """
        records = records or {self._get_id(row, model): model(row) for row in rows}
        if not _rows_assigned:
            if raw:
                for idx, entity in records.items():
                    val = tuple(raw.get(idx, ()))
                    if stock_hydration(type(entity)):
                        entity.__dict__["_rows"] = val
                    else:
                        entity._rows = val
            else:
                for entity in records.values():
                    if stock_hydration(type(entity)):
                        entity.__dict__["_rows"] = ()
                    else:
                        entity._rows = ()

        super().__init__(rows.db, records, rows.colnames, rows.compact, rows.response, rows.fields)
        self.model = model
        self.metadata = metadata or {}
        self.colnames = rows.colnames

    @staticmethod
    def _get_id(row: Row, model: t.Type[t.Any]) -> int:
        """
        Try to find the id field in a row.

        If _extra exists, the row changes:
        <Row {'test_relationship': {'id': 1}, '_extra': {'COUNT("test_relationship"."querytable")': 8}}>
        """
        if idx := getattr(row, "id", None):
            return t.cast(int, idx)
        elif main := getattr(row, str(model), None):
            return t.cast(int, main.id)
        else:  # pragma: no cover
            raise NotImplementedError(f"`id` could not be found for {row}")

    def __len__(self) -> int:
        """
        Return the count of rows.
        """
        return len(self.records)

    def __iter__(self) -> t.Iterator[T_MetaInstance]:  # ty: ignore[invalid-method-override]
        """
        Loop through the rows.
        """
        return iter(self.records.values())

    def __contains__(self, ind: t.Any) -> bool:
        """
        Check if an id exists in this result set.
        """
        return ind in self.records

    # TypedRows deliberately re-types pydal's row container: its elements are
    # _TypedTable instances, which are row-like but not pydal Rows. The overrides
    # below therefore narrow Row to T_MetaInstance and are not Liskov-substitutable.
    def first(self) -> T_MetaInstance | None:  # ty: ignore[invalid-method-override]
        """
        Get the row with the lowest id.
        """
        if not self.records:
            return None

        return next(iter(self))

    def last(self) -> T_MetaInstance | None:  # ty: ignore[invalid-method-override]
        """
        Get the row with the highest id.
        """
        if not self.records:
            return None

        max_id = max(self.records.keys())
        return self[max_id]

    def find(  # ty: ignore[invalid-method-override]
        self,
        f: t.Callable[[T_MetaInstance], Query],
        limitby: tuple[int, int] | None = None,
    ) -> "TypedRows[T_MetaInstance]":
        """
        Returns a new Rows object, a subset of the original object, filtered by the function `f`.
        """
        if not self.records:
            return self.__class__(self, self.model, {})

        records = {}
        if limitby:
            _min, _max = limitby
        else:
            _min, _max = 0, len(self)
        count = 0
        for i, row in self.records.items():
            if f(row):
                if _min <= count:
                    records[i] = row
                count += 1
                if count == _max:
                    break

        return self.__class__(self, self.model, records)

    def exclude(  # ty: ignore[invalid-method-override]
        self, f: t.Callable[[T_MetaInstance], Query]
    ) -> "TypedRows[T_MetaInstance]":
        """
        Remove elements matching `f` from these rows.

        Returns a new Rows object containing the removed elements.
        """
        if not self.records:
            return self.__class__(self, self.model, {})
        removed = {}
        to_remove = []
        for i in self.records:
            row = self[i]
            if f(row):
                removed[i] = self.records[i]
                to_remove.append(i)

        [self.records.pop(i) for i in to_remove]

        return self.__class__(
            self,
            self.model,
            removed,
        )

    def sort(  # ty: ignore[invalid-method-override]
        self, f: t.Callable[[T_MetaInstance], t.Any], reverse: bool = False
    ) -> list[T_MetaInstance]:
        """
        Returns a list of sorted elements (not sorted in place).
        """
        return [r for (r, s) in sorted(zip(self.records.values(), self), key=lambda r: f(r[1]), reverse=reverse)]

    def __str__(self) -> str:
        """
        Simple string representation.
        """
        return f"<TypedRows with {len(self)} records>"

    def __repr__(self) -> str:
        """
        Print a table on repr().
        """
        data = self.as_dict()
        try:
            headers = list(next(iter(data.values())).keys())
        except StopIteration:
            headers = []

        return mktable(data, headers)

    @t.overload
    def group_by_value[T: t.Any](
        self,
        *fields: "TypedField[T] | str | Field",
        one_result: t.Literal[True],
        **kwargs: t.Any,
    ) -> dict[T, T_MetaInstance]: ...

    @t.overload
    def group_by_value[T: t.Any](
        self,
        *fields: "TypedField[T] | str | Field",
        one_result: t.Literal[False] = False,
        **kwargs: t.Any,
    ) -> dict[T, list[T_MetaInstance]]: ...

    @t.overload
    def group_by_value[T: t.Any](
        self,
        *fields: "TypedField[T] | str | Field",
        one_result: bool,
        **kwargs: t.Any,
    ) -> dict[T, T_MetaInstance] | dict[T, list[T_MetaInstance]]: ...

    def group_by_value[T: t.Any](
        self,
        *fields: "TypedField[T] | str | Field",
        one_result: bool = False,
        **kwargs: t.Any,
    ) -> dict[T, T_MetaInstance] | dict[T, list[T_MetaInstance]]:
        """
        Group the rows by a specific field (which will be the dict key).
        """
        kwargs["one_result"] = one_result
        result = super().group_by_value(*fields, **kwargs)
        return t.cast(dict[T, T_MetaInstance] | dict[T, list[T_MetaInstance]], result)

    def as_csv(self) -> str:
        """
        Dump the data to csv.
        """
        return super().as_csv()

    def as_dict(
        self,
        key: str | Field | None = None,
        compact: bool = False,
        storage_to_dict: bool = False,
        datetime_to_str: bool = False,
        custom_types: list[type] | None = None,
    ) -> dict[int, AnyDict]:
        """
        Get the data in a dict of dicts.
        """
        if any([key, compact, storage_to_dict, datetime_to_str, custom_types]):
            # functionality not guaranteed
            if isinstance(key, Field):
                key = key.name

            return t.cast(
                dict[int, AnyDict],
                super().as_dict(
                    key or "id",
                    compact,
                    storage_to_dict,
                    datetime_to_str,
                    custom_types,
                ),
            )

        return {k: v.as_dict() for k, v in self.records.items()}

    def as_json(
        self,
        mode: str = "object",  # noqa: ARG002 - Required by PyDAL's method signature.
        default: t.Callable[[t.Any], t.Any] | None = None,
        *,
        indent: int | None = None,
        **kwargs: t.Any,
    ) -> str:
        """
        Turn the data into a dict and then dump to JSON.
        """
        data = self.as_list()

        return as_json.encode(data, default=default, indent=indent, **kwargs)

    def json(
        self,
        mode: str = "object",
        default: t.Callable[[t.Any], t.Any] | None = None,
        *,
        indent: int | None = None,
        **kwargs: t.Any,
    ) -> str:
        """
        Turn the data into a dict and then dump to JSON.
        """
        return self.as_json(mode=mode, default=default, indent=indent, **kwargs)

    def as_list(
        self,
        compact: bool = False,
        storage_to_dict: bool = False,
        datetime_to_str: bool = False,
        custom_types: list[type] | None = None,
    ) -> list[AnyDict]:
        """
        Get the data in a list of dicts.
        """
        if any([compact, storage_to_dict, datetime_to_str, custom_types]):
            return t.cast(list[AnyDict], super().as_list(compact, storage_to_dict, datetime_to_str, custom_types))

        return [_.as_dict() for _ in self.records.values()]

    def __getitem__(self, item: int) -> T_MetaInstance:  # ty: ignore[invalid-method-override]
        """
        You can get a specific row by ID from a typedrows by using rows[idx] notation.

        Since pydal's implementation differs (they expect a list instead of a dict with id keys),
        using rows[0] will return the first row, regardless of its id.
        """
        try:
            return self.records[item]
        except KeyError as e:
            if item == 0 and (row := self.first()):
                # special case: pydal internals think Rows.records is a list, not a dict
                return row

            raise e

    def get(self, item: int) -> t.Optional[T_MetaInstance]:
        """
        Get a row by ID, or receive None if it isn't in this result set.
        """
        return self.records.get(item)

    def update(self, **new_values: t.Any) -> bool:
        """
        Update the current rows in the database with new_values.
        """
        # cast to make mypy understand .id is a TypedField and not an int!
        table = t.cast(t.Type[TypedTable], self.model._ensure_table_defined())

        ids = set(self.column("id"))
        query = table.id.belongs(ids)
        return bool(self.db(query).update(**new_values))

    def delete(self) -> bool:
        """
        Delete the currently selected rows from the database.
        """
        # cast to make mypy understand .id is a TypedField and not an int!
        table = t.cast(t.Type[TypedTable], self.model._ensure_table_defined())

        ids = set(self.column("id"))
        query = table.id.belongs(ids)
        return bool(self.db(query).delete())

    async def update_async(self, **new_values: t.Any) -> bool:
        """
        Async twin of `update()`.
        """
        return await run_async(self.db, self.update, **new_values)

    async def delete_async(self) -> bool:
        """
        Async twin of `delete()`.
        """
        return await run_async(self.db, self.delete)

    def join(  # ty: ignore[invalid-method-override]
        self,
        field: "Field | TypedField[t.Any]",
        name: str | None = None,
        constraint: Query | None = None,
        fields: list[str | Field] | None = None,
        orderby: str | Field | None = None,
    ) -> T_MetaInstance:
        """
        This can be used to JOIN with some relationships after the initial select.

        Using the querybuilder's .join() method is prefered!
        """
        # TypedField is an Expression, not a pydal Field, but carries the
        # .name/.tablename attributes join() actually reads.
        result = super().join(field, name, constraint, fields or [], orderby)  # ty: ignore[invalid-argument-type]
        return t.cast(T_MetaInstance, result)

    def export_to_csv_file(
        self,
        ofile: t.TextIO,
        null: t.Any = "<NULL>",
        delimiter: str = ",",
        quotechar: str = '"',
        quoting: int = csv.QUOTE_MINIMAL,
        represent: bool = False,
        colnames: list[str] | None = None,
        write_colnames: bool = True,
        *args: t.Any,
        **kwargs: t.Any,
    ) -> None:
        """
        Shadow export_to_csv_file from Rows, but with typing.

        See http://web2py.com/books/default/chapter/29/06/the-database-abstraction-layer?search=export_to_csv_file#Exporting-and-importing-data
        """
        super().export_to_csv_file(
            ofile,
            null,
            *args,
            delimiter=delimiter,
            quotechar=quotechar,
            quoting=quoting,
            represent=represent,
            colnames=colnames or self.colnames,
            write_colnames=write_colnames,
            **kwargs,
        )

    @classmethod
    def from_rows(
        cls,
        rows: Rows,
        model: t.Type[T_MetaInstance],
        metadata: Metadata | None = None,
        into: t.Type[_TypedTable] | None = None,
        init: t.Callable[[_TypedTable, Row], None] | None = None,
    ) -> "TypedRows[T_MetaInstance]":
        """
        Internal method to convert a Rows object to a TypedRows.
        """
        target_model = into or model
        records: dict[int, T_MetaInstance] = {}

        if (
            init is None
            and cls._get_id is _STOCK_GET_ID
            and stock_hydration(target_model)
            and type(rows) is Rows
            and rows.compact
        ):
            target_model._ensure_table_defined()
            raw_records = rows.records
            object_new = object.__new__
            row_cls = Row
            plain_storage = _plain_storage

            def _hydrate_fast() -> None:
                for row_idx, raw_row in enumerate(raw_records):
                    if type(raw_row) is row_cls:
                        rdict = raw_row.__dict__
                        if type(rdict) is dict and len(rdict) == 1 and "_extra" not in rdict:
                            inner = next(iter(rdict.values()))
                        else:
                            inner = raw_row
                        if type(inner) is row_cls:
                            storage = inner.__dict__
                            if type(storage) is dict:
                                idx = storage.get("id")
                                if idx and plain_storage(storage):
                                    inst = t.cast(TypedTable, object_new(target_model))
                                    own = inst.__dict__
                                    own["_row"] = inner
                                    own.update(storage)
                                    own["as_dict"] = inst._as_dict
                                    own["__json__"] = own["as_json"] = inst._as_json
                                    own["as_xml"] = inst._as_xml
                                    own["update"] = inst._update
                                    own["delete_record"] = inst._delete_record
                                    own["update_record"] = inst._update_record
                                    own["_rows"] = ()
                                    records[idx] = t.cast(T_MetaInstance, inst)
                                    continue

                    row = rows[row_idx]
                    idx = cls._get_id(row, model)
                    instance = t.cast(T_MetaInstance, target_model(row))
                    instance.__dict__["_rows"] = ()
                    records[idx] = instance

            if len(raw_records) >= 100:
                with paused_gc():
                    _hydrate_fast()
            else:
                _hydrate_fast()
            return cls(rows, model, records=records, metadata=metadata, _rows_assigned=True)

        for row in rows:  # the order of the comprehension this replaces: id, instance, init
            idx = cls._get_id(row, model)
            instance = t.cast(T_MetaInstance, target_model(row))
            if init:
                init(instance, row)
            records[idx] = instance
        return cls(rows, model, records=records, metadata=metadata)

    def __getstate__(self) -> AnyDict:
        """
        Used by dill to dump to bytes (exclude db connection etc).
        """
        return {
            "metadata": json.dumps(self.metadata, default=str),
            "records": self.records,
            "model": str(self.model._table),
            "colnames": self.colnames,
        }

    def __setstate__(self, state: AnyDict) -> None:
        """
        Used by dill when loading from a bytestring.
        """
        state["metadata"] = json.loads(state["metadata"])
        self.__dict__.update(state)
        # db etc. set after undill by caching.py

    @t.overload
    def render(
        self,
        i: None = None,
        fields: list[Field] | None = None,
    ) -> t.Generator[T_MetaInstance, None, None]:
        """With no index, yield rendered rows as a generator."""

    @t.overload
    def render(
        self,
        i: int,
        fields: list[Field] | None = None,
    ) -> T_MetaInstance:
        """With an index, return one rendered row instance."""

    def render(  # ty: ignore[invalid-method-override]
        self,
        i: int | None = None,
        fields: list[Field] | None = None,
    ) -> t.Generator[T_MetaInstance, None, None] | T_MetaInstance:
        """
        Take an index and return a copy of the indexed row with values.

        Values are transformed via the "represent" attributes of the associated fields.

        Args:
            i: index. If not specified, a generator is returned for iteration
                over all the rows.
            fields: a list of fields to transform (if None, all fields with
                "represent" attributes will be transformed)
        """
        if i is None:
            # difference: uses .keys() instead of index
            return (self.render(i, fields=fields) for i in self.records)

        if not self.db.has_representer("rows_render"):  # pragma: no cover
            raise RuntimeError(
                "Rows.render() needs a `rows_render` representer in DAL instance",
            )

        row = self.records[i]
        return row.render(fields, compact=self.compact)


class PaginatedRows(TypedRows[T_MetaInstance]):
    """
    Extension on top of rows that is used when calling .paginate() instead of .collect().
    """

    _query_builder: QueryBuilder[T_MetaInstance]

    @property
    def data(self) -> list[T_MetaInstance]:
        """
        Get the underlying data.
        """
        return list(self.records.values())

    @property
    def pagination(self) -> Pagination:
        """
        Get all page info.
        """
        pagination_data = self.metadata["pagination"]

        has_next_page = pagination_data["current_page"] < pagination_data["max_page"]
        has_prev_page = pagination_data["current_page"] > 1
        return {
            "total_items": pagination_data["rows"],
            "current_page": pagination_data["current_page"],
            "per_page": pagination_data["limit"],
            "total_pages": pagination_data["max_page"],
            "has_next_page": has_next_page,
            "has_prev_page": has_prev_page,
            "next_page": pagination_data["current_page"] + 1 if has_next_page else None,
            "prev_page": pagination_data["current_page"] - 1 if has_prev_page else None,
        }

    def next(self) -> t.Self:
        """
        Get the next page.
        """
        data = self.metadata["pagination"]
        if data["current_page"] >= data["max_page"]:
            raise StopIteration("Final Page")

        return t.cast(t.Self, self._query_builder.paginate(limit=data["limit"], page=data["current_page"] + 1))

    def previous(self) -> t.Self:
        """
        Get the previous page.
        """
        data = self.metadata["pagination"]
        if data["current_page"] <= 1:
            raise StopIteration("First Page")

        return t.cast(t.Self, self._query_builder.paginate(limit=data["limit"], page=data["current_page"] - 1))

    def as_dict(self, *_: t.Any, **__: t.Any) -> PaginateDict:  # type: ignore
        """
        Convert to a dictionary with pagination info and original data.

        All arguments are ignored!
        """
        return {"data": super().as_dict(), "pagination": self.pagination}


class TypedSet(Set):  # pragma: no cover
    """
    Used to make pydal Set more typed.

    This class is not actually used, only 'cast' by TypeDAL.__call__
    """

    def count(self, distinct: bool | Field | TypedField[t.Any] = False, cache: AnyDict | None = None) -> int:
        """
        Count returns an int.
        """
        result = super().count(distinct, cache)
        return result

    def select(self, *fields: t.Any, **attributes: t.Any) -> TypedRows[T_MetaInstance]:
        """
        Select returns a TypedRows of a user defined table.

        Example:
            result: TypedRows[MyTable] = db(MyTable.id > 0).select()

            for row in result:
                reveal_type(row)  # MyTable
        """
        rows = super().select(*fields, **attributes)
        return t.cast(TypedRows[T_MetaInstance], rows)


_STOCK_GET_ID = TypedRows._get_id

# note: these imports exist at the bottom of this file to prevent circular import issues:
