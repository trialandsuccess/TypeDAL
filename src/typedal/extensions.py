"""
Instance-local extensions TypeDAL installs on each database's PyDAL adapter.

They patch only that adapter and its dialect, never PyDAL's global registrations.
"""

import datetime as dt
import enum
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


# PyDAL adds this character around `list:string` items that start or end with "|", and strips it when reading.
_UNIT_SEPARATOR = "\x1f"


def _separate(item: str, edges: tuple[str, ...]) -> str:
    before = _UNIT_SEPARATOR if item.startswith(edges) else ""
    after = _UNIT_SEPARATOR if item.endswith(edges) else ""
    return f"{before}{item}{after}"


def _bar_encoded(adapter: BaseAdapter) -> bool:
    """Return True when `adapter` stores lists as "|a|b|" rather than as native arrays."""
    return "||" in str(adapter.representer.represent(["a|b"], "list:string"))


def _enum_value(value: object) -> object:
    return value.value if isinstance(value, enum.Enum) else value


def _normalize(value: object, field_type: str) -> object:
    """Convert a Python value to what a field of `field_type` should store or be compared with."""
    if field_type.startswith("decimal"):
        return _coerce_decimal(_enum_value(value))
    if field_type.startswith("list:") and isinstance(value, (list, tuple, set, frozenset)):
        return [_enum_value(item) for item in value]
    if field_type == "time" and isinstance(value, dt.time):
        # PyDAL cuts off the fraction on insert, but not in defaults and queries
        return value.replace(microsecond=0)
    return _enum_value(value)


def install_value_guard(adapter: BaseAdapter) -> None:
    """
    Normalize values before PyDAL renders them into SQL.

    Enum members become their value; PyDAL would store `str(member)`, which is "Status.DRAFT" for most enums.

    Decimals are validated: PyDAL's `decimal` representer inlines `str(value)` unquoted, so a string value for a
    decimal field (from request data, for example) ends up in the statement verbatim. Integer and double fields don't
    have this problem because their representers go through int() and float().

    Patched on this adapter's representer only.
    """
    representer = getattr(adapter, "representer", None)
    if representer is None or getattr(representer, "_typedal_value_guard", None):
        return
    represent = representer.represent

    def guarded(value: object, field_type: object) -> object:
        if isinstance(field_type, str):
            value = _normalize(value, field_type)
            if (
                field_type == "list:string"
                and isinstance(value, list)
                and any(isinstance(item, str) and _UNIT_SEPARATOR in (item[:1], item[-1:]) for item in value)
                and _bar_encoded(adapter)
            ):
                # double a separator that is part of the item, because reading strips one
                value = [_separate(item, (_UNIT_SEPARATOR,)) if isinstance(item, str) else item for item in value]
        return represent(value, field_type)

    representer.represent = guarded
    representer._typedal_value_guard = guarded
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
            value = _normalize(value, field_type)
            convert = _NUMERIC_CONVERSIONS.get(field_type)
            if convert is None and not field_type.startswith("decimal"):
                return adapt_for_bind(value, field_type)
            # an empty form field means NULL, as PyDAL's representers make it:
            if value == "":
                return None
            # bind a validated decimal as text, like the representer inlines it (sqlite3 can't bind a Decimal):
            return convert(value) if convert else str(value)

        compiler._adapt_for_bind = guarded


def install_contains_guard(adapter: SQLAdapter) -> None:
    """Make `contains()` search for enum values and list items in the form they are stored in."""
    dialect = adapter.dialect
    contains = dialect.contains

    @functools.wraps(contains)
    def guarded(first: t.Any, second: t.Any, *args: t.Any, **kwargs: t.Any) -> str:
        second = _enum_value(second)
        if (
            first.type == "list:string"
            and isinstance(second, str)
            and second.strip("|" + _UNIT_SEPARATOR) != second
            and _bar_encoded(adapter)
        ):
            second = _separate(second, ("|", _UNIT_SEPARATOR))
        return t.cast(str, contains(first, second, *args, **kwargs))

    setattr(dialect, "contains", guarded)


def install_empty_insert(adapter: SQLAdapter) -> None:
    """Use MySQL's own syntax for an INSERT without values; it doesn't support `DEFAULT VALUES`."""
    if adapter.dbengine == "mysql":
        setattr(adapter.dialect, "insert_empty", "INSERT INTO {}() VALUES ();".format)


def install_json_guard(adapter: SQLAdapter) -> None:
    """Escape string operands when comparing against JSON expressions."""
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
    """Wrap raw SQL join conditions in a Query so PyDAL applies table filters."""
    dialect = adapter.dialect
    on = dialect.on

    def guarded(first: t.Any, second: t.Any, query_env: dict[str, t.Any] | None = None) -> str:
        if isinstance(second, (Expression, str)):
            second = as_query(adapter.db, second)
        return t.cast(str, on(first, second, query_env=query_env or {}))

    setattr(dialect, "on", guarded)


def install_raw_condition_guard(adapter: BaseAdapter) -> None:
    """Parenthesize raw SQL conditions when combined with AND."""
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
    """Install TypeDAL's query guards, write helpers, and fast row parser on `adapter`."""
    install_value_guard(adapter)
    if isinstance(adapter.dialect, SQLDialect):  # pragma: no branch - TypeDAL's tests only use SQL databases
        install_contains_guard(adapter)
        install_empty_insert(adapter)
        install_json_guard(adapter)
        install_join_filter_guard(adapter)
    install_raw_condition_guard(adapter)
    install_upsert(adapter)
    install_update(adapter)
    install_parse(adapter)
