"""Parse rows faster by deciding once per column how to convert its values. PyDAL decides that for every value."""

from __future__ import annotations

import datetime as dt
import decimal
import re
import types
import typing as t

from pydal.objects import Row

from ._gc import paused_gc
from .pydal_compat import (
    BaseAdapter,
    BasicParser,
    DateTimeParser,
    Parser,
    ParserMethodWrapper,
    SQLAdapter,
    SQLiteParser,
    from_pydal,
)
from .types import Reference, Rows, Table

# The decode step in `parse_value` leaves these exact types unchanged. Pass other types to PyDAL's `parse_value`.
_PLAIN_TYPES: frozenset[type] = frozenset(
    (str, int, float, bool, bytes, dt.datetime, dt.date, dt.time, decimal.Decimal, list, dict)
)

_PLAN_MIN_ROWS = 3

type Convert = t.Callable[[t.Any], t.Any]

_BASIC_ID = BasicParser._id.f
_BASIC_INT = BasicParser._integer.f
_BASIC_BIGINT = BasicParser._bigint.f
_BASIC_FLOAT = BasicParser._float.f
_BASIC_DOUBLE = BasicParser._double.f
_BASIC_BOOL = BasicParser._boolean.f
_BASIC_REFERENCE = BasicParser._reference.f
_DT_DATETIME = DateTimeParser._datetime.f
_SQLITE_DATETIME = SQLiteParser._datetime.f
_OBJECT_NEW = object.__new__


_PLAIN_DATETIME = re.compile(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d", re.ASCII)
_NOTHING: frozenset[type] = frozenset()
_ONLY_NONE: frozenset[type] = frozenset((types.NoneType,))
_PLAIN_OR_NONE = _PLAIN_TYPES | _ONLY_NONE
# these parsers pass the value to the parser registered for another type, which may be custom
_DELEGATES: dict[t.Any, tuple[str, t.Any]] = {
    _BASIC_BIGINT: ("integer", _BASIC_INT),
    _BASIC_DOUBLE: ("float", _BASIC_FLOAT),
}


def _parser_function(registered: t.Any) -> t.Callable[..., t.Any] | None:
    if (
        type(registered) is ParserMethodWrapper
        and getattr(registered.call, "__func__", None) is ParserMethodWrapper._call
    ):
        return t.cast(t.Callable[..., t.Any], registered.f)
    return None


def _boolean_converter(adapter: SQLAdapter, fallback: Convert) -> Convert:
    true, false = adapter.dialect.true, adapter.dialect.false
    if str(false)[:1].lower() == "t":
        return fallback  # preserve PyDAL's behaviour for this dialect, where the false literal parses as `True`

    def to_bool(value: t.Any) -> t.Any:
        if value == true:
            return True
        if value == false:
            return False
        return fallback(value)

    return to_bool


def _datetime_converter(_adapter: SQLAdapter, fallback: Convert) -> Convert:
    fromisoformat = dt.datetime.fromisoformat
    plain_datetime = _PLAIN_DATETIME.fullmatch

    def to_datetime(value: t.Any) -> t.Any:
        if type(value) is str and plain_datetime(value):
            try:
                return fromisoformat(value)
            except ValueError:  # let PyDAL raise its own error for invalid values
                pass
        return fallback(value)

    return to_datetime


def _convert_with_type(
    adapter: SQLAdapter, registered: t.Any, field_type: str
) -> tuple[frozenset[type], Convert | None]:
    if (
        type(registered) is ParserMethodWrapper
        and getattr(registered.call, "__func__", None) is ParserMethodWrapper._call_with_extras
        and registered.f is _BASIC_REFERENCE
    ):
        referee = registered.extra(registered.parser, field_type)["referee"]  # noqa: S610 - PyDAL parser helper, not Django
        if "." in referee:
            return _PLAIN_OR_NONE, None
        # leave undefined tables to PyDAL because it looks up the target table only when a row references it
        if not adapter.db._lazy_tables and referee in adapter.db.tables:
            table = adapter.db[referee]

            def to_reference(value: t.Any) -> Reference:
                ref = Reference(value)
                ref._table, ref._record = table, None
                return ref

            return _ONLY_NONE, to_reference

    return _ONLY_NONE, lambda value: registered(value, field_type)


# for each PyDAL parser with a shortcut, list the types it leaves unchanged and a faster converter factory if available
_SHORTCUTS: dict[t.Any, tuple[frozenset[type], t.Callable[[SQLAdapter, Convert], Convert] | None]] = {
    _BASIC_ID: (_ONLY_NONE | {int}, None),
    _BASIC_INT: (_ONLY_NONE | {int}, None),
    _BASIC_FLOAT: (_ONLY_NONE | {float}, None),
    _BASIC_BOOL: (_ONLY_NONE | {bool}, _boolean_converter),
    _DT_DATETIME: (_ONLY_NONE, _datetime_converter),
    _SQLITE_DATETIME: (_ONLY_NONE | {dt.datetime}, _datetime_converter),
}


def _conversion(adapter: SQLAdapter, field_type: t.Any, field_itype: str) -> tuple[frozenset[type], Convert | None]:
    """
    Return `(unchanged, convert)` for a column's `adapter.parse_value` shortcut.

    Keep values whose exact types are in `unchanged`. Use `convert` for other types in `_PLAIN_TYPES` when a converter
    is available. Pass remaining values to `parse_value`.
    """
    # check for the exact `str` type because an `SQLCustomType` can also be a `str`
    if type(field_type) is not str or field_type == "blob":
        return _NOTHING, None
    registry = adapter.parser.registered
    registered = registry.get(field_itype)
    if registered is None:
        return _NOTHING, None
    if getattr(registered, "__func__", None) is Parser._default:
        return _PLAIN_OR_NONE, None

    method = _parser_function(registered)
    if method is None:
        return _convert_with_type(adapter, registered, field_type)

    convert = types.MethodType(method, registered.parser)
    if method in _DELEGATES:
        other_type, other_method = _DELEGATES[method]
        if _parser_function(registry.get(other_type)) is other_method:
            method = other_method
    unchanged, faster = _SHORTCUTS.get(method, (_ONLY_NONE, None))
    return unchanged, faster(adapter, convert) if faster else convert


def _operator_setter(adapter: SQLAdapter, table: Table, tablename: str) -> t.Callable[[t.Any, Row], None]:
    db = adapter.db
    record_operators = tuple(db.record_operators.items())
    lazy_tables = db._lazy_tables
    has_references = bool(getattr(table, "_referenced_by", None))  # a `nested_select` table has no `_referenced_by`
    add_operators = adapter._add_operators_to_parsed_row
    add_reference_sets = adapter._add_reference_sets_to_parsed_row

    def set_operators(row_id: t.Any, colset: Row) -> None:
        if lazy_tables:
            add_operators(row_id, table, colset)
        else:
            storage = colset.__dict__
            for key, operator in record_operators:
                storage[key] = operator(colset, table, row_id)
        if has_references:
            add_reference_sets(row_id, table, tablename, colset)

    return set_operators


def _column_plan(adapter: SQLAdapter, tmp: tuple[t.Any, ...], cacheable: bool) -> tuple[t.Any, ...]:
    tablename, fieldname, table, field, field_type, field_itype = tmp
    unchanged, convert = _conversion(adapter, field_type, field_itype)
    is_id = field_type == "id"
    return (
        fieldname,
        field_type,
        field_itype,
        unchanged,
        convert,
        field.filter_out,
        # keep the `id` alias for callers that use it to read a renamed ID field
        is_id and fieldname != "id" and "id" not in table.fields,
        _operator_setter(adapter, table, tablename) if is_id and not cacheable else None,
    )


def fast_parse(
    adapter: SQLAdapter,
    rows: t.Sequence[t.Sequence[t.Any]],
    fields: list[t.Any],
    colnames: list[str],
    blob_decode: bool = True,
    cacheable: bool = False,
) -> Rows:
    """
    Implement `SQLAdapter.parse`, but decide how to parse a column once instead of for every value.
    """
    if (
        not isinstance(rows, (list, tuple))
        or len(rows) < _PLAN_MIN_ROWS
        # use PyDAL's parser with custom `Row` classes, which may depend on the extra `Row` that `_parse` creates for
        # each result
        or adapter.db.Row is not Row
        or not from_pydal(type(adapter.parser))
    ):
        return t.cast(Rows, BaseAdapter.parse(adapter, rows, fields, colnames, blob_decode, cacheable))

    fields_virtual, fields_lazy, tmps = adapter._parse_expand_colnames(fields)
    if len(tmps) == len(colnames) and all(tmps):
        with paused_gc(len(rows)):
            new_rows = _parse_field_rows(adapter, rows, tmps, blob_decode, cacheable, fields_virtual, fields_lazy)
    else:
        new_rows = [
            adapter._parse(row, tmps, fields, colnames, blob_decode, cacheable, fields_virtual, fields_lazy)
            for row in rows
        ]

    db = adapter.db
    rowsobj = db.Rows(db, new_rows, colnames, rawrows=rows, fields=fields)
    for tablename, tmp in fields_virtual.items():
        table = tmp[0]
        for item in table.virtualfields:
            try:  # noqa: SIM105 - contextlib.suppress would also take matching exceptions out of an ExceptionGroup
                rowsobj = rowsobj.setvirtualfields(**{tablename: item})
            except (KeyError, AttributeError):
                pass
    return t.cast(Rows, rowsobj)


def _parse_field_rows(
    adapter: SQLAdapter,
    rows: t.Sequence[t.Sequence[t.Any]],
    tmps: list[tuple[t.Any, ...]],
    blob_decode: bool,
    cacheable: bool,
    fields_virtual: dict[str, t.Any],
    fields_lazy: dict[str, t.Any],
) -> list[t.Any]:
    object_new = _OBJECT_NEW
    parse_value = adapter.parse_value
    plain_types = _PLAIN_TYPES
    columns_by_table: dict[str, list[tuple[t.Any, ...]]] = {}
    for index, tmp in enumerate(tmps):
        columns_by_table.setdefault(tmp[0], []).append((index, *_column_plan(adapter, tmp, cacheable)))
    plan = list(columns_by_table.items())
    virtuals = [(tablename, fields_virtual[tablename][1], fields_lazy[tablename][1]) for tablename in fields_virtual]
    has_virtuals = any(virtual or lazy for _, virtual, lazy in virtuals)

    new_rows: list[Row] = []

    for row in rows:
        new_row = object_new(Row)
        tables = new_row.__dict__
        for tablename, columns in plan:
            colset = tables[tablename] = object_new(Row)
            storage = colset.__dict__
            for (
                index,
                fieldname,
                field_type,
                field_itype,
                unchanged,
                convert,
                filter_out,
                alias_id,
                add_operators,
            ) in columns:
                value = row[index]
                value_type = type(value)
                if value_type not in unchanged:
                    if convert is not None and value_type in plain_types:
                        value = convert(value)
                    else:
                        value = parse_value(value, field_itype, field_type, blob_decode)
                if filter_out:
                    value = filter_out(value)
                storage[fieldname] = value
                if alias_id:
                    storage["id"] = value
                if add_operators:
                    add_operators(value, colset)
        new_rows.append(new_row)

    if has_virtuals:
        for new_row in new_rows:
            for tablename, virtual, lazy in virtuals:
                for name, virtual_field in virtual:
                    try:  # noqa: SIM105 - as above, an ExceptionGroup passes through as in pydal
                        new_row[tablename][name] = virtual_field.f(new_row)
                    except (AttributeError, KeyError):
                        pass
                for name, virtual_method in lazy:
                    try:  # noqa: SIM105
                        new_row[tablename][name] = virtual_method.handler(virtual_method.f, new_row)
                    except (AttributeError, KeyError):
                        pass

    return new_rows


def install_parse(adapter: BaseAdapter) -> None:
    """Install `fast_parse` on PyDAL SQL adapters that use `BaseAdapter.parse`."""
    cls = type(adapter)
    if isinstance(adapter, SQLAdapter) and from_pydal(cls) and cls.parse is BaseAdapter.parse:
        adapter.parse = types.MethodType(fast_parse, adapter)  # ty: ignore[invalid-assignment]
