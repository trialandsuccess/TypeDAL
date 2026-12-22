"""A per-adapter `parse` that decides once per column what pydal's `_parse` decides for every value."""

from __future__ import annotations

import datetime as dt
import decimal
import re
import types
import typing as t
from collections import defaultdict

from pydal.adapters.base import BaseAdapter, SQLAdapter
from pydal.objects import Row
from pydal.parsers import Parser, ParserMethodWrapper
from pydal.parsers.base import BasicParser, DateTimeParser
from pydal.parsers.sqlite import SQLiteParser

from ._gc import paused_gc
from .types import Reference, Rows, Table

# exact types for which parse_value's "try value.decode()" does nothing; other types take pydal's parse_value
_PLAIN_TYPES: frozenset[type] = frozenset(
    {str, int, float, bool, bytes, dt.datetime, dt.date, dt.time, decimal.Decimal, list, dict}
)

# planning the columns costs about two rows of pydal's loop, so smaller results are left to that loop
_PLAN_MIN_ROWS = 3

type Convert = t.Callable[[t.Any], t.Any]

# pydal's own parser methods, kept as they were at import so a later patch of these is noticed too
_PARSER_PARSE = Parser.parse
_PARSER_DEFAULT = Parser._default
_WRAPPER_CALL = ParserMethodWrapper._call
_WRAPPER_CALL_WITH_EXTRAS = ParserMethodWrapper._call_with_extras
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

# the methods fast_parse stands in for or relies on; any override of them keeps pydal's own parse
_STOCK_METHODS: dict[str, t.Any] = {
    "parse": SQLAdapter.parse,
    "_parse": BaseAdapter._parse,
    "parse_value": BaseAdapter.parse_value,
    "_parse_expand_colnames": BaseAdapter._parse_expand_colnames,
    "_add_operators_to_parsed_row": BaseAdapter._add_operators_to_parsed_row,
    "_add_reference_sets_to_parsed_row": BaseAdapter._add_reference_sets_to_parsed_row,
}
_STOCK_PARSE = _STOCK_METHODS["parse"]


def _stock(adapter: SQLAdapter) -> bool:
    """Whether this adapter parses with pydal's own code, parser and Row class (checked per call: they can change)."""
    cls = type(adapter)
    own = vars(adapter)
    parser = getattr(adapter, "parser", None)
    return (
        adapter.db.Row is Row  # pydal's _parse builds an extra Row per row, which a custom class may notice
        and all(getattr(cls, name, None) is stock for name, stock in _STOCK_METHODS.items())
        and not any(name in own for name in _STOCK_METHODS if name != "parse")
        and isinstance(parser, Parser)
        and type(parser).parse is _PARSER_PARSE
        and "parse" not in vars(parser)
        and type(getattr(parser, "registered", None)) is defaultdict  # pydal's own registry: .get finds what [] finds
    )


def _class_attribute(adapter: SQLAdapter, name: str) -> t.Any:
    """The attribute as found on the adapter's class, bound the way normal lookup binds it (skipping the instance)."""
    found = next(vars(klass)[name] for klass in type(adapter).__mro__ if name in vars(klass))
    get = getattr(type(found), "__get__", None)
    return get(found, adapter, type(adapter)) if get else found


def _stock_method(registered: t.Any) -> t.Callable[..., t.Any] | None:
    """The parser function behind a pydal `ParserMethodWrapper` that takes no extras, None for anything else."""
    if type(registered) is ParserMethodWrapper and getattr(registered.call, "__func__", None) is _WRAPPER_CALL:
        return t.cast(t.Callable[..., t.Any], registered.f)
    return None


def _boolean_converter(adapter: SQLAdapter, fallback: Convert) -> Convert:
    """Compare with the dialect's own true and false before pydal's parser looks at the first letter."""
    true, false = adapter.dialect.true, adapter.dialect.false
    if str(false)[:1].lower() == "t":
        return fallback  # pydal would read this dialect's false as True

    def to_bool(value: t.Any) -> t.Any:
        if value == true:
            return True
        if value == false:
            return False
        return fallback(value)

    return to_bool


_PLAIN_DATETIME = re.compile(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d{1,6})?", re.ASCII)


def _datetime_converter(_adapter: SQLAdapter, fallback: Convert) -> Convert:
    """Read `YYYY-MM-DD?HH:MM:SS[.ffffff]` with `fromisoformat`; pydal's parser gets everything else."""
    fromisoformat = dt.datetime.fromisoformat
    plain_datetime = _PLAIN_DATETIME.fullmatch

    def to_datetime(value: t.Any) -> t.Any:
        if type(value) is str and plain_datetime(value):
            try:
                return fromisoformat(value)
            except ValueError:  # e.g. month 13: pydal's own error
                pass
        return fallback(value)

    return to_datetime


def _convert_with_type(
    adapter: SQLAdapter, registered: t.Any, field_type: str
) -> tuple[frozenset[type], Convert | None]:
    """`_conversion` for a parser that is also given the field type."""
    if (
        type(registered) is ParserMethodWrapper
        and getattr(registered.call, "__func__", None) is _WRAPPER_CALL_WITH_EXTRAS
        and registered.f is _BASIC_REFERENCE
    ):
        referee = registered.extra(registered.parser, field_type)["referee"]  # noqa: S610 - PyDAL parser helper, not Django
        if "." in referee:
            return _PLAIN_OR_NONE, None
        # a table that isn't defined (yet) only matters to pydal once a row refers to it
        if not adapter.db._lazy_tables and referee in adapter.db.tables:
            table = adapter.db[referee]

            def to_reference(value: t.Any) -> Reference:  # as pydal's, without looking the table up for every value
                ref = Reference(value)
                ref._table, ref._record = table, None
                return ref

            return _ONLY_NONE, to_reference

    return _ONLY_NONE, lambda value: registered(value, field_type)


_NOTHING: frozenset[type] = frozenset()
_ONLY_NONE: frozenset[type] = frozenset({types.NoneType})
_PLAIN_OR_NONE = _PLAIN_TYPES | _ONLY_NONE

# pydal's parsers with a shortcut: the types whose values they return as they are, and what makes a faster converter
_SHORTCUTS: dict[t.Any, tuple[frozenset[type], t.Callable[[SQLAdapter, Convert], Convert] | None]] = {
    _BASIC_ID: (_ONLY_NONE | {int}, None),
    _BASIC_INT: (_ONLY_NONE | {int}, None),
    _BASIC_FLOAT: (_ONLY_NONE | {float}, None),
    _BASIC_BOOL: (_ONLY_NONE | {bool}, _boolean_converter),
    _DT_DATETIME: (_ONLY_NONE, _datetime_converter),
    _SQLITE_DATETIME: (_ONLY_NONE | {dt.datetime}, _datetime_converter),
}
# these hand the value to the parser registered for another type, which may be custom
_DELEGATES: dict[t.Any, tuple[str, t.Any]] = {
    _BASIC_BIGINT: ("integer", _BASIC_INT),
    _BASIC_DOUBLE: ("float", _BASIC_FLOAT),
}


def _conversion(adapter: SQLAdapter, field_type: t.Any, field_itype: str) -> tuple[frozenset[type], Convert | None]:
    """
    How `adapter.parse_value` treats the values of a column, as `(unchanged, convert)`.

    Values of the types in `unchanged` stay as they are, `convert` is for the other plain types (see _PLAIN_TYPES).
    What neither covers has to go through `parse_value` itself.
    """
    if type(field_type) is not str or field_type == "blob":  # exact: an SQLCustomType may also be a str
        return _NOTHING, None
    registry = adapter.parser.registered
    registered = registry.get(field_itype)
    if registered is None:  # that lookup stays pydal's (a defaultdict)
        return _NOTHING, None
    if getattr(registered, "__func__", None) is _PARSER_DEFAULT:
        return _PLAIN_OR_NONE, None

    method = _stock_method(registered)
    if method is None:
        return _convert_with_type(adapter, registered, field_type)

    convert = types.MethodType(method, registered.parser)  # what __call__ -> _call does
    if method in _DELEGATES:
        other_type, other_method = _DELEGATES[method]
        if _stock_method(registry.get(other_type)) is other_method:
            method = other_method
    unchanged, faster = _SHORTCUTS.get(method, (_ONLY_NONE, None))
    return unchanged, faster(adapter, convert) if faster else convert


def _operator_setter(adapter: SQLAdapter, table: Table, tablename: str) -> t.Callable[[t.Any, Row], None]:
    """What pydal's `_parse` does with the parsed id of a row that isn't cacheable."""
    db = adapter.db
    record_operators = tuple(db.record_operators.items())
    lazy_tables = db._lazy_tables
    has_references = bool(getattr(table, "_referenced_by", None))  # a 'nested_select' table has no _referenced_by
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
    """Everything `_parse` works out per value that is in fact fixed for the column (see _parse_field_rows)."""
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
        is_id and fieldname != "id" and "id" not in table.fields,  # backward compatible `id` alias
        _operator_setter(adapter, table, tablename) if is_id and not cacheable else None,  # update_record, ...
    )


def fast_parse(adapter: SQLAdapter, *args: t.Any, **kwargs: t.Any) -> Rows:
    """`SQLAdapter.parse`, with the per-column decisions of `_parse` and `parse_value` taken once."""
    try:
        small = len(args[0]) < _PLAN_MIN_ROWS
    except (IndexError, TypeError):  # rows passed by keyword, or an iterator: _fast_parse sorts those out
        small = False
    if small and type(adapter).parse is _STOCK_PARSE:
        # too few rows to plan for (a select by id): pydal's own parse, without paying for the checks below
        return t.cast(Rows, _STOCK_PARSE(adapter, *args, **kwargs))
    if not _stock(adapter):
        # parsing was customised after this was installed: what would run without it, called the same way
        return t.cast(Rows, _class_attribute(adapter, "parse")(*args, **kwargs))
    return _fast_parse(adapter, *args, **kwargs)


def _fast_parse(
    adapter: SQLAdapter,
    rows: t.Sequence[t.Sequence[t.Any]],
    fields: list[t.Any],
    colnames: list[str],
    blob_decode: bool = True,
    cacheable: bool = False,
) -> Rows:
    """The body of `fast_parse` for an adapter that parses as pydal does."""
    fields_virtual, fields_lazy, tmps = adapter._parse_expand_colnames(fields)
    try:
        row_count = len(rows)
    except TypeError:  # an iterator: size unknown
        row_count = _PLAN_MIN_ROWS

    if row_count < _PLAN_MIN_ROWS or len(tmps) != len(colnames) or not all(tmps):
        # nothing to gain, or columns that are not plain fields: pydal's own loop
        new_rows = [
            adapter._parse(row, tmps, fields, colnames, blob_decode, cacheable, fields_virtual, fields_lazy)
            for row in rows
        ]
    else:
        with paused_gc(row_count):
            new_rows = _parse_field_rows(adapter, rows, tmps, blob_decode, cacheable, fields_virtual, fields_lazy)

    db = adapter.db
    rowsobj = db.Rows(db, new_rows, colnames, rawrows=rows, fields=fields)
    # old style virtual fields, as in pydal's parse
    for tablename, tmp in fields_virtual.items():
        table = tmp[0]
        for item in table.virtualfields:
            try:  # noqa: SIM105 - contextlib.suppress would also take matching exceptions out of an ExceptionGroup
                rowsobj = rowsobj.setvirtualfields(**{tablename: item})
            except (KeyError, AttributeError):  # to avoid breaking virtualfields when partial select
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
    """The loop of `_parse` for rows that consist of table fields only."""
    object_new = _OBJECT_NEW
    parse_value = adapter.parse_value
    plain_types = _PLAIN_TYPES
    columns_by_table: dict[str, list[tuple[t.Any, ...]]] = {}
    for index, tmp in enumerate(tmps):
        columns_by_table.setdefault(tmp[0], []).append((index, *_column_plan(adapter, tmp, cacheable)))
    plan = list(columns_by_table.items())
    # virtual fields per table, in pydal's order; mostly there are none at all
    virtuals = [(tablename, fields_virtual[tablename][1], fields_lazy[tablename][1]) for tablename in fields_virtual]
    has_virtuals = any(virtual or lazy for _, virtual, lazy in virtuals)

    new_rows: list[Row] = []

    # hot loop: Rows are made and filled through their __dict__, past Row.__init__ and Row.__setitem__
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
                    except (AttributeError, KeyError):  # not enough fields for the virtual field
                        pass
                for name, virtual_method in lazy:
                    try:  # noqa: SIM105
                        new_row[tablename][name] = virtual_method.handler(virtual_method.f, new_row)
                    except (AttributeError, KeyError):
                        pass

    return new_rows


def install_parse(adapter: BaseAdapter) -> None:
    """Use `fast_parse` on this adapter, unless its class customises any part of pydal's parsing."""
    cls = type(adapter)
    if not isinstance(adapter, SQLAdapter) or "parse" in vars(adapter):
        return
    if any(getattr(cls, name, None) is not stock for name, stock in _STOCK_METHODS.items()):
        return
    adapter.parse = types.MethodType(fast_parse, adapter)  # ty: ignore[invalid-assignment]
