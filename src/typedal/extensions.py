"""
Instance-local extensions TypeDAL installs on each database's PyDAL adapter.

They patch only that adapter and its dialect, never PyDAL's global registrations.
"""

import functools
import typing as t
from decimal import Decimal, InvalidOperation

from pydal.objects import Expression

from .parsing import install_parse
from .pydal_compat import BaseAdapter, SQLAdapter, SQLDialect
from .set_types import as_query, is_raw_sql
from .updates import install_update
from .upsert import install_upsert


def _coerce_decimal(value: object) -> object:
    # PyDAL's own pre-representer turns "" into NULL for non-string types (an empty optional form field):
    if value is None or value == "":
        return value
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"Invalid decimal value: {str(value)[:32]!r}") from None
    if not number.is_finite():
        raise ValueError(f"Invalid decimal value: {str(value)[:32]!r}")
    return number


def install_decimal_guard(adapter: BaseAdapter) -> None:
    """
    Coerce values for decimal fields before PyDAL renders them into SQL.

    PyDAL's `decimal` representer inlines `str(value)` unquoted, so a string value for a decimal field (from request
    data, for example) ends up in the statement verbatim. Integer and double fields don't have this problem because
    their representers go through int() and float(). Patched on this adapter's representer only.
    """
    representer = getattr(adapter, "representer", None)
    if representer is None or getattr(representer, "_typedal_decimal_guard", None):
        return
    represent = representer.represent

    def guarded(value: object, field_type: object) -> object:
        if isinstance(field_type, str) and field_type.startswith("decimal"):
            value = _coerce_decimal(value)
        return represent(value, field_type)

    representer.represent = guarded
    representer._typedal_decimal_guard = guarded
    _install_bind_guard(adapter)


# What PyDAL's representers did with numeric values before it started binding them as parameters:
_NUMERIC_CONVERSIONS: dict[str, t.Callable[[t.Any], object]] = {
    "integer": int,
    "bigint": int,
    "double": float,
    "float": float,
}


def _install_bind_guard(adapter: BaseAdapter) -> None:
    """
    Validate numeric values PyDAL binds as parameters, like its representers did when it still inlined them.

    Since PyDAL 20261107.0, the SQLite and PostgreSQL compilers bind values instead of inlining them, and pass integer,
    float and decimal values through unconverted. That closes the decimal injection, but SQLite then stores any string
    in a numeric column (`insert(age="abc")` used to raise and now succeeds) and fails when reading it back.
    """
    compiler = getattr(adapter, "compiler", None)
    # Older PyDAL has no compiler, so this block only runs (and is only measured) on newer versions; CI tests both.
    if compiler is not None:  # pragma: no cover
        adapt_for_bind = compiler._adapt_for_bind

        def guarded(value: object, field_type: str) -> object:
            convert = _NUMERIC_CONVERSIONS.get(field_type)
            if convert is None and not field_type.startswith("decimal"):
                return adapt_for_bind(value, field_type)
            # an empty form field means NULL, as PyDAL's representers make it:
            if value == "":
                return None
            # bind a validated decimal as text, like the representer inlines it (sqlite3 can't bind a Decimal):
            return convert(value) if convert else str(_coerce_decimal(value))

        compiler._adapt_for_bind = guarded


def install_json_guard(adapter: SQLAdapter) -> None:
    """
    Escape strings when comparing them with JSON values in this adapter's dialect.

    PyDAL's `_binary_cmp` quotes strings without escaping them for operators such as `==`, `!=`, `<`, and `>`. This
    affects JSON columns and values extracted with `json_key_value` or `json_path_value`.
    """
    dialect = adapter.dialect
    compare = getattr(dialect, "_binary_cmp", None)
    if compare is None:  # pragma: no cover - only on other PyDAL versions
        return

    def guarded(op: str, first: t.Any, second: t.Any, null_form: str | None, query_env: dict[str, t.Any]) -> str:
        if first.type in ("json", "jsonb") and isinstance(second, str):
            return f"({adapter.expand(first, query_env=query_env)} {op} {adapter.adapt(str(second))})"
        return t.cast(str, compare(op, first, second, null_form, query_env))

    setattr(dialect, "_binary_cmp", guarded)


def install_join_filter_guard(adapter: SQLAdapter) -> None:
    """
    Apply the joined table's common and tenant filters even when its ON condition is raw SQL.

    PyDAL only applies these filters when the ON condition is a Query, so convert raw conditions such as
    `sql_expression()`.
    """
    dialect = adapter.dialect
    on = dialect.on

    def guarded(first: t.Any, second: t.Any, query_env: dict[str, t.Any] | None = None) -> str:
        if isinstance(second, (Expression, str)):
            second = as_query(adapter.db, second)
        return t.cast(str, on(first, second, query_env=query_env or {}))

    setattr(dialect, "on", guarded)


def install_raw_condition_guard(adapter: BaseAdapter) -> None:
    """
    Group raw conditions such as `sql_expression()` when this dialect combines them with AND.

    Parentheses keep an OR in the raw SQL grouped, as in `(x AND (a OR b))`.
    """
    dialect = adapter.dialect
    if not isinstance(dialect, SQLDialect):  # pragma: no cover - TypeDAL's tests only use SQL databases
        return
    both = dialect._and

    @functools.wraps(both)
    def _and(first: t.Any, second: t.Any, query_env: dict[str, t.Any] | None = None) -> str:
        first, second = (as_query(adapter.db, part) if is_raw_sql(part) else part for part in (first, second))
        return t.cast(str, both(first, second, query_env=query_env or {}))

    setattr(dialect, "_and", _and)


def install_extensions(adapter: BaseAdapter) -> None:
    """Install guards, upsert support, updates that report affected IDs, and row parsing on `adapter`."""
    install_decimal_guard(adapter)
    if isinstance(adapter.dialect, SQLDialect):  # pragma: no branch - TypeDAL's tests only use SQL databases
        install_json_guard(adapter)
        install_join_filter_guard(adapter)
    install_raw_condition_guard(adapter)
    install_upsert(adapter)
    install_update(adapter)
    install_parse(adapter)
