"""A per-adapter `parse` that decides once per column what pydal's `_parse` decides for every value."""

from __future__ import annotations

import datetime as dt
import decimal
import types
import typing as t
from collections import defaultdict

from pydal.adapters.base import BaseAdapter, SQLAdapter
from pydal.objects import Reference, Row
from pydal.parsers import Parser, ParserMethodWrapper
from pydal.parsers.base import BasicParser, DateTimeParser
from pydal.parsers.sqlite import SQLiteParser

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
_FAST_INT = 4  # stock id/integer/bigint: exact int passes through, else convert(value)
_FAST_FLOAT = 5  # stock float/double: exact float passes through, else convert(value)
_FAST_BOOL = 6  # stock boolean: exact bool or dialect true/false fast path, else convert(value)
_FAST_DATETIME = 7  # stock datetime: naive ISO str via fromisoformat, else convert(value)
_FAST_SQLITE_DATETIME = 8  # stock SQLite datetime: exact datetime passes through, naive ISO str via fromisoformat
_FAST_REFERENCE = 9  # stock reference without dot: construct Reference with hoisted table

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
_FROMISOFORMAT = dt.datetime.fromisoformat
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


def _column_plan(adapter: SQLAdapter, tmp: tuple[t.Any, ...], cacheable: bool) -> tuple[t.Any, ...]:
    """Everything `_parse` works out per value that is in fact fixed for the column."""
    tablename, fieldname, table, field, field_type, field_itype = tmp

    kind, convert = _GENERIC, None
    extra: t.Any = None
    if type(field_type) is str and field_type != "blob":  # exact: an SQLCustomType may also be a str
        registered = adapter.parser.registered
        convert = registered.get(field_itype)  # get: a missing type stays pydal's (defaultdict) lookup
        if convert is None:
            kind = _GENERIC
        elif getattr(convert, "__func__", None) is _PARSER_DEFAULT:
            kind, convert = _RAW, None
        elif type(convert) is ParserMethodWrapper and getattr(convert.call, "__func__", None) is _WRAPPER_CALL:
            func = convert.f
            bound = types.MethodType(func, convert.parser)  # what __call__ -> _call does
            if func is _BASIC_ID or func is _BASIC_INT:
                kind, convert = _FAST_INT, bound
            elif func is _BASIC_BIGINT:
                int_reg = registered.get("integer")
                if (
                    type(int_reg) is ParserMethodWrapper
                    and getattr(int_reg.call, "__func__", None) is _WRAPPER_CALL
                    and int_reg.f is _BASIC_INT
                ):
                    kind, convert = _FAST_INT, types.MethodType(_BASIC_INT, int_reg.parser)
                else:
                    kind, convert = _DIRECT, bound
            elif func is _BASIC_FLOAT:
                kind, convert = _FAST_FLOAT, bound
            elif func is _BASIC_DOUBLE:
                flt_reg = registered.get("float")
                if (
                    type(flt_reg) is ParserMethodWrapper
                    and getattr(flt_reg.call, "__func__", None) is _WRAPPER_CALL
                    and flt_reg.f is _BASIC_FLOAT
                ):
                    kind, convert = _FAST_FLOAT, types.MethodType(_BASIC_FLOAT, flt_reg.parser)
                else:
                    kind, convert = _DIRECT, bound
            elif func is _BASIC_BOOL:
                true_val = adapter.dialect.true
                false_val = adapter.dialect.false
                if str(false_val)[:1].lower() != "t":
                    kind, convert, extra = _FAST_BOOL, bound, (true_val, false_val)
                else:
                    kind, convert = _DIRECT, bound
            elif func is _SQLITE_DATETIME:
                kind, convert = _FAST_SQLITE_DATETIME, bound
            elif func is _DT_DATETIME:
                kind, convert = _FAST_DATETIME, bound
            else:
                kind, convert = _DIRECT, bound
        elif (
            type(convert) is ParserMethodWrapper
            and getattr(convert.call, "__func__", None) is _WRAPPER_CALL_WITH_EXTRAS
            and convert.f is _BASIC_REFERENCE
        ):
            referee = convert.extra(convert.parser, field_type)["referee"]
            if "." in referee:
                kind, convert = _RAW, None
            elif not adapter.db._lazy_tables:
                kind, convert, extra = _FAST_REFERENCE, convert, adapter.db[referee]
            else:
                kind = _WRAPPED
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
        extra,
        field.filter_out,
        is_id and fieldname != "id" and "id" not in table.fields,  # backward compatible `id` alias
        is_id and not cacheable,  # record operators (update_record, ...)
        is_id and not cacheable and bool(getattr(table, "_referenced_by", None)),  # lazy sets of referencing tables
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


def _parse_naive_datetime(value: str, fallback: t.Callable[[t.Any], t.Any]) -> t.Any:
    """Fast ISO datetime parser for naive strings, falling back to pydal's parser on tz suffixes or odd formats."""
    if len(value) >= 19:
        tail = value[19:]
        if not tail or ("+" not in tail and "-" not in tail and "Z" not in tail and "z" not in tail):
            try:
                return _FROMISOFORMAT(value)
            except ValueError:
                pass
    return fallback(value)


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
    parse_value = adapter.parse_value
    add_operators = adapter._add_operators_to_parsed_row
    add_reference_sets = adapter._add_reference_sets_to_parsed_row
    plain_types = _PLAIN_TYPES
    object_new = _OBJECT_NEW
    dt_type = dt.datetime
    ref_cls = Reference

    plan = [_column_plan(adapter, tmp, cacheable) for tmp in tmps]
    # virtual fields per table, in pydal's order; mostly there are none at all
    virtuals = [(tablename, fields_virtual[tablename][1], fields_lazy[tablename][1]) for tablename in fields_virtual]
    has_virtuals = any(virtual or lazy for _, virtual, lazy in virtuals)

    db = adapter.db
    record_ops = tuple(db.record_operators.items())
    lazy_tables = db._lazy_tables

    # Check if all columns belong to a single table (the common case for plain selects)
    first_table = plan[0][0] if plan else None
    single_table = first_table is not None and all(entry[0] == first_table for entry in plan)

    new_rows: list[t.Any] = []
    append_row = new_rows.append

    if single_table:
        for row in rows:
            colset = object_new(Row)
            colset_dict = colset.__dict__
            j = 0  # a manual counter: enumerate would add a tuple unpack per value in this hot loop
            for (
                tablename,
                fieldname,
                table,
                ft,
                fit,
                kind,
                convert,
                extra,
                filter_out,
                alias_id,
                operators,
                references,
            ) in plan:
                value = row[j]
                j += 1  # noqa: SIM113
                vtype = type(value)
                if kind == _RAW:
                    if value is not None and vtype not in plain_types:
                        value = parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_INT:
                    if vtype is not int:
                        if value is not None:
                            value = convert(value) if vtype in plain_types else parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_FLOAT:
                    if vtype is not float:
                        if value is not None:
                            value = convert(value) if vtype in plain_types else parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_BOOL:
                    if vtype is not bool and value is not None:
                        if value == extra[0]:
                            value = True
                        elif value == extra[1]:
                            value = False
                        elif vtype in plain_types:
                            value = convert(value)
                        else:
                            value = parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_SQLITE_DATETIME:
                    if vtype is not dt_type and value is not None:
                        if vtype is str:
                            value = _parse_naive_datetime(value, convert)
                        elif vtype in plain_types:
                            value = convert(value)
                        else:
                            value = parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_DATETIME:
                    if value is not None:
                        if vtype is str:
                            value = _parse_naive_datetime(value, convert)
                        elif vtype in plain_types:
                            value = convert(value)
                        else:
                            value = parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_REFERENCE:
                    if value is not None:
                        if vtype in plain_types:
                            ref = ref_cls(value)
                            ref._table, ref._record = extra, None
                            value = ref
                        else:
                            value = parse_value(value, fit, ft, blob_decode)
                elif kind == _GENERIC or vtype not in plain_types:
                    # also covers None for custom types, whose decoder pydal calls even then
                    if value is not None or kind == _GENERIC:
                        value = parse_value(value, fit, ft, blob_decode)
                elif kind == _DIRECT:
                    value = convert(value)
                elif kind == _WRAPPED:
                    value = convert(value, ft)
                if filter_out:
                    value = filter_out(value)
                colset_dict[fieldname] = value
                if alias_id:
                    colset_dict["id"] = value
                if operators:
                    if lazy_tables:
                        add_operators(value, table, colset)
                    else:
                        for op_key, op_cls in record_ops:
                            colset_dict[op_key] = op_cls(colset, table, value)
                    if references:  # a 'nested_select' table has no _referenced_by
                        add_reference_sets(value, table, tablename, colset)

            new_row = object_new(Row)
            new_row.__dict__ = {first_table: colset}
            append_row(new_row)
    else:
        for row in rows:
            colsets: dict[str, t.Any] = {}
            j = 0
            for (
                tablename,
                fieldname,
                table,
                ft,
                fit,
                kind,
                convert,
                extra,
                filter_out,
                alias_id,
                operators,
                references,
            ) in plan:
                value = row[j]
                j += 1  # noqa: SIM113
                colset = colsets.get(tablename)
                if colset is None:
                    colset = colsets[tablename] = object_new(Row)
                colset_dict = colset.__dict__
                vtype = type(value)
                if kind == _RAW:
                    if value is not None and vtype not in plain_types:
                        value = parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_INT:
                    if vtype is not int:
                        if value is not None:
                            value = convert(value) if vtype in plain_types else parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_FLOAT:
                    if vtype is not float:
                        if value is not None:
                            value = convert(value) if vtype in plain_types else parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_BOOL:
                    if vtype is not bool and value is not None:
                        if value == extra[0]:
                            value = True
                        elif value == extra[1]:
                            value = False
                        elif vtype in plain_types:
                            value = convert(value)
                        else:
                            value = parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_SQLITE_DATETIME:
                    if vtype is not dt_type and value is not None:
                        if vtype is str:
                            value = _parse_naive_datetime(value, convert)
                        elif vtype in plain_types:
                            value = convert(value)
                        else:
                            value = parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_DATETIME:
                    if value is not None:
                        if vtype is str:
                            value = _parse_naive_datetime(value, convert)
                        elif vtype in plain_types:
                            value = convert(value)
                        else:
                            value = parse_value(value, fit, ft, blob_decode)
                elif kind == _FAST_REFERENCE:
                    if value is not None:
                        if vtype in plain_types:
                            ref = ref_cls(value)
                            ref._table, ref._record = extra, None
                            value = ref
                        else:
                            value = parse_value(value, fit, ft, blob_decode)
                elif kind == _GENERIC or vtype not in plain_types:
                    if value is not None or kind == _GENERIC:
                        value = parse_value(value, fit, ft, blob_decode)
                elif kind == _DIRECT:
                    value = convert(value)
                elif kind == _WRAPPED:
                    value = convert(value, ft)
                if filter_out:
                    value = filter_out(value)
                colset_dict[fieldname] = value
                if alias_id:
                    colset_dict["id"] = value
                if operators:
                    if lazy_tables:
                        add_operators(value, table, colset)
                    else:
                        for op_key, op_cls in record_ops:
                            colset_dict[op_key] = op_cls(colset, table, value)
                    if references:
                        add_reference_sets(value, table, tablename, colset)

            new_row = object_new(Row)
            new_row.__dict__ = colsets
            append_row(new_row)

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
