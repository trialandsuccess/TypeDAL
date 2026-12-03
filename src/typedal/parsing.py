"""A per-adapter `parse` that decides once per column what pydal's `_parse` decides for every value."""

from __future__ import annotations

import datetime as dt
import decimal
import types
import typing as t
from collections import defaultdict

from pydal.adapters.base import BaseAdapter, SQLAdapter
from pydal.objects import Row
from pydal.parsers import Parser, ParserMethodWrapper

from .types import Rows

# exact types for which parse_value's "try value.decode()" does nothing; other types take pydal's parse_value
_PLAIN_TYPES: frozenset[type] = frozenset(
    {str, int, float, bool, bytes, dt.datetime, dt.date, dt.time, decimal.Decimal, list, dict}
)

# planning the columns costs about two rows of pydal's loop, so smaller results are left to that loop
_PLAN_MIN_ROWS = 3

# how a column's value is converted:
_RAW = 0  # the registered parser is the default one, which returns the value as-is
_DIRECT = 1  # a registered parser method without extras: f(parser, value)
_WRAPPED = 2  # any other registered parser: wrapper(value, field_type)
_GENERIC = 3  # blob, custom, unregistered or non-string field types: adapter.parse_value(...)

# pydal's own parser methods, kept as they were at import so a later patch of these is noticed too
_PARSER_PARSE = Parser.parse
_PARSER_DEFAULT = Parser._default
_WRAPPER_CALL = ParserMethodWrapper._call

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


def _column_plan(adapter: SQLAdapter, tmp: tuple[t.Any, ...], cacheable: bool) -> tuple[t.Any, ...]:
    """Everything `_parse` works out per value that is in fact fixed for the column."""
    tablename, fieldname, table, field, field_type, field_itype = tmp

    kind, convert = _GENERIC, None
    if type(field_type) is str and field_type != "blob":  # exact: an SQLCustomType may also be a str
        convert = adapter.parser.registered.get(field_itype)  # get: a missing type stays pydal's (defaultdict) lookup
        if convert is None:
            kind = _GENERIC
        elif getattr(convert, "__func__", None) is _PARSER_DEFAULT:
            kind, convert = _RAW, None
        elif type(convert) is ParserMethodWrapper and getattr(convert.call, "__func__", None) is _WRAPPER_CALL:
            kind, convert = _DIRECT, types.MethodType(convert.f, convert.parser)  # what __call__ -> _call does
        else:
            kind = _WRAPPED

    is_id = field_type == "id"
    return (
        tablename,
        fieldname,
        table,
        field_type,
        field_itype,
        kind,
        convert,
        field.filter_out,
        is_id and fieldname != "id" and "id" not in table.fields,  # backward compatible `id` alias
        is_id and not cacheable,  # record operators (update_record, ...)
        is_id and not cacheable and hasattr(table, "_referenced_by"),  # lazy sets of referencing tables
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
    make_row = adapter.db.Row
    parse_value = adapter.parse_value
    add_operators = adapter._add_operators_to_parsed_row
    add_reference_sets = adapter._add_reference_sets_to_parsed_row
    plain_types = _PLAIN_TYPES

    plan = [_column_plan(adapter, tmp, cacheable) for tmp in tmps]
    # virtual fields per table, in pydal's order; mostly there are none at all
    virtuals = [(tablename, fields_virtual[tablename][1], fields_lazy[tablename][1]) for tablename in fields_virtual]
    has_virtuals = any(virtual or lazy for _, virtual, lazy in virtuals)

    new_rows = []
    for row in rows:
        colsets: dict[str, t.Any] = {}
        j = 0  # a manual counter: enumerate would add a tuple unpack per value in this hot loop
        for tablename, fieldname, table, ft, fit, kind, convert, filter_out, alias_id, operators, references in plan:
            value = row[j]
            j += 1  # noqa: SIM113
            colset = colsets.get(tablename)
            if colset is None:
                colset = colsets[tablename] = make_row()
            if kind == _GENERIC or type(value) not in plain_types:
                # also covers None for custom types, whose decoder pydal calls even then
                if value is not None or kind == _GENERIC:
                    value = parse_value(value, fit, ft, blob_decode)
            elif kind == _DIRECT:
                value = convert(value)
            elif kind == _WRAPPED:
                value = convert(value, ft)
            if filter_out:
                value = filter_out(value)
            colset[fieldname] = value
            if alias_id:
                colset["id"] = value
            if operators:
                add_operators(value, table, colset)
                if references:  # a 'nested_select' table has no _referenced_by
                    add_reference_sets(value, table, tablename, colset)

        new_row = make_row(**colsets)
        if has_virtuals:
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
        new_rows.append(new_row)
    return new_rows


def install_parse(adapter: BaseAdapter) -> None:
    """Use `fast_parse` on this adapter, unless its class customises any part of pydal's parsing."""
    cls = type(adapter)
    if not isinstance(adapter, SQLAdapter) or "parse" in vars(adapter):
        return
    if any(getattr(cls, name, None) is not stock for name, stock in _STOCK_METHODS.items()):
        return
    adapter.parse = types.MethodType(fast_parse, adapter)  # ty: ignore[invalid-assignment]
