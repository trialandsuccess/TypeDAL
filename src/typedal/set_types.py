"""
TypeDAL's PyDAL Set subclasses with affected-ID update callbacks.

Separate from updates.py (the adapter and dialect extensions) so that types.py can re-export these classes:
this module only needs pydal at runtime.
"""

from __future__ import annotations

import functools
import operator
import typing as t
from dataclasses import dataclass

from pydal.objects import Expression as PydalExpression
from pydal.objects import Field as PydalField
from pydal.objects import Query as PydalQuery
from pydal.objects import Set

if t.TYPE_CHECKING:
    from pydal import DAL

    from .types import Expression, Field, OpRow, PrimaryKey, Query, Table, UpsertKeyValue


@dataclass
class UpdateResult:
    """Rowcount and IDs, collected only when requested or needed by after-hooks."""

    count: int
    ids: list[PrimaryKey]


class UpdateAdapter(t.Protocol):
    """Typed interface for the adapter's instance-local `update_with_ids` extension (see updates.install_update)."""

    def update_with_ids(self, table: Table, query: Query | None, fields: list[tuple[Field, t.Any]]) -> UpdateResult:
        """Update the matching rows and return the rowcount and their primary keys."""
        ...

    def delete_with_ids(self, rows: UpdateSet, table: Table) -> list[PrimaryKey]:
        """Delete the matching rows and return their primary keys."""
        ...


def key_fields(table: Table) -> list[Field]:
    """The primary key columns: `id` for normal tables, `primarykey=[...]` for keyed tables."""
    primarykey = getattr(table, "_primarykey", None)
    if primarykey:
        return [table[name] for name in primarykey]
    return [table._id]


def key_value(fields: list[Field], values: t.Sequence[UpsertKeyValue]) -> PrimaryKey:
    """A scalar for single-column keys (so integer ids stay plain ints), a tuple for composite keys."""
    return values[0] if len(fields) == 1 else tuple(values)


def match_fields(pairs: t.Iterable[tuple[Field, t.Any]]) -> Query:
    """AND together `field == value` for every pair; there must be at least one."""
    return functools.reduce(operator.and_, (field == value for field, value in pairs))


def ids_query(table: Table, ids: list[PrimaryKey]) -> Query:
    """Match exactly the rows identified by `ids` (as produced by `key_value`)."""
    fields = key_fields(table)
    if len(fields) == 1:
        if len(ids) == 1:
            return fields[0] == ids[0]
        return fields[0].belongs(ids)
    if not ids:
        return fields[0].belongs(ids)
    # composite keys (more than one key field) are always tuples, see key_value
    matches = [match_fields(zip(fields, t.cast("tuple[UpsertKeyValue, ...]", key), strict=True)) for key in ids]
    # combine in pairs: a chain of ORs would be nested as deep as there are ids, and hit the recursion limit
    while len(matches) > 1:
        matches = [functools.reduce(operator.or_, matches[index : index + 2]) for index in range(0, len(matches), 2)]
    return matches[0]


def affected_set(table: Table, ids: list[PrimaryKey]) -> AffectedSet:
    """After-hooks must still see rows that no longer match a common filter."""
    return AffectedSet(table._db, ids_query(table, ids), ids)


def is_raw_condition(condition: object) -> t.TypeIs[Expression | str]:
    """Return True when `condition` is a non-empty raw SQL string or expression."""
    return isinstance(condition, (PydalExpression, str)) and not isinstance(condition, PydalField) and bool(condition)


def as_query(db: DAL, condition: Expression | str, ignore_common_filters: bool | None = None) -> Query:
    """Wrap a raw SQL condition in a parenthesized Query so PyDAL applies filters safely."""

    def grouped(raw: Expression | str, query_env: dict[str, t.Any] | None = None) -> str:
        return f"({db._adapter.expand(raw, query_env=query_env or {})})"

    if isinstance(condition, str):
        condition = PydalExpression(db, db._adapter.dialect.raw, condition)
    return PydalQuery(db, grouped, condition, ignore_common_filters=bool(ignore_common_filters))


def _contains_raw_sql(node: object) -> bool:
    if not isinstance(node, (PydalQuery, PydalExpression)) or isinstance(node, PydalField):
        return False
    if isinstance(node.op, str) or getattr(node.op, "__name__", None) == "raw":
        return True
    return _contains_raw_sql(node.first) or _contains_raw_sql(node.second)


def set_for(db: DAL, query: t.Any, ignore_common_filters: bool | None = None) -> UpdateSet:
    """Return the Set for a query or raw condition."""
    if is_raw_condition(query):
        query = as_query(db, query, ignore_common_filters)
    return RawSet(db, query) if _contains_raw_sql(query) else UpdateSet(db, query)


def is_raw_sql(condition: object) -> bool:
    """Return True when `condition` is a raw SQL Expression."""
    return (
        isinstance(condition, PydalExpression)
        and not isinstance(condition, PydalQuery)
        and getattr(condition.op, "__name__", None) == "raw"
    )


class UpdateSet(Set):
    """A real PyDAL Set with affected-ID after-update callback semantics."""

    def where(self, query: Query | None, ignore_common_filters: bool = False) -> UpdateSet:
        """Narrow this set."""
        if query is None:
            return self
        if is_raw_condition(query):
            query = as_query(self.db, query, ignore_common_filters)
        rows = super().where(query, ignore_common_filters=ignore_common_filters)
        # rebuild the set from the narrower query because some `affected_ids` may no longer match
        return set_for(self.db, rows.query)

    def _update_row(self, fields: dict[str, t.Any]) -> tuple[Table, OpRow]:
        """The table this set updates and the validated changes; refuses an update without any."""
        table = self.db._adapter.get_table(self.query)
        row = table._fields_and_values_for_update(fields)
        if not row.op_values():
            raise ValueError("No fields to update")
        return table, row

    def _write(self, table: Table, row: OpRow, run_callbacks: bool, need_ids: bool = False) -> UpdateResult:
        """
        Run the update, with PyDAL's before- and after-hooks when `run_callbacks`.

        The affected IDs are only collected when the caller (`need_ids`) or an after-hook needs them.
        """
        if run_callbacks and any(hook(self, row) for hook in table._before_update):
            return UpdateResult(0, [])
        if not need_ids and not (run_callbacks and table._after_update):
            count = self.db._adapter.update(table, self.query, row.op_values())
            return UpdateResult(count, [])
        adapter = t.cast("UpdateAdapter", self.db._adapter)
        result = adapter.update_with_ids(table, self.query, row.op_values())
        if result.ids and run_callbacks:
            rows = affected_set(table, result.ids)
            for hook in table._after_update:
                hook(rows, row)
        return result

    def update_ids(self, **fields: t.Any) -> list[PrimaryKey]:
        """Update the matching rows, running hooks, and return the primary keys of the updated rows."""
        return self._write(*self._update_row(fields), run_callbacks=True, need_ids=True).ids

    def update(self, **fields: t.Any) -> int:
        """Update the matching rows, running hooks, and return the rowcount."""
        return self._write(*self._update_row(fields), run_callbacks=True).count

    def _apply_update(self, table: Table, row: OpRow, run_callbacks: bool) -> int:
        """Route PyDAL's validated updates through the same affected-ID callbacks."""
        return self._write(table, row, run_callbacks=run_callbacks).count

    def update_naive(self, **fields: t.Any) -> int:
        """Update the matching rows without running any hooks and return the rowcount."""
        return self._write(*self._update_row(fields), run_callbacks=False).count

    def delete_ids(self) -> list[PrimaryKey]:
        """Delete the matching rows, running hooks, and return the primary keys of the deleted rows."""
        table = self.db._adapter.get_table(self.query)
        if any(hook(self) for hook in table._before_delete):
            return []
        ids = t.cast("UpdateAdapter", self.db._adapter).delete_with_ids(self, table)
        if ids:
            for hook in table._after_delete:
                hook(self)
        return ids


class RawSet(UpdateSet):
    """UpdateSet that applies common and tenant filters to all tables selected with raw SQL."""

    def _filtered(self, fields: tuple[t.Any, ...], attributes: dict[str, t.Any]) -> UpdateSet:
        if t.cast("Query", self.query).ignore_common_filters:
            return UpdateSet(self.db, self.query)

        adapter = self.db._adapter
        joins: list[t.Any] = []
        for name in ("join", "left"):
            value = attributes.get(name) or ()
            joins.extend(value if isinstance(value, (list, tuple)) else (value,))

        related = adapter.tables(*joins, attributes.get("orderby"), attributes.get("groupby"))
        tables = adapter.tables(*adapter.expand_all(fields, related)) | related
        for join in joins:
            # PyDAL applies a joined table's filters in its ON clause
            if isinstance(join, PydalExpression):
                tables.pop(join.first._tablename, None)

        tables |= adapter.tables(self.query)
        query = adapter.common_filter(self.query, list(tables.values()))
        return UpdateSet(self.db, query, ignore_common_filters=True)

    def select(self, *fields: t.Any, **attributes: t.Any) -> t.Any:
        """See Set.select."""
        return self._filtered(fields, attributes).select(*fields, **attributes)

    def _select(self, *fields: t.Any, **attributes: t.Any) -> t.Any:
        return self._filtered(fields, attributes)._select(*fields, **attributes)

    def iterselect(self, *fields: t.Any, **attributes: t.Any) -> t.Any:
        """See Set.iterselect."""
        return self._filtered(fields, attributes).iterselect(*fields, **attributes)

    def nested_select(self, *fields: t.Any, **attributes: t.Any) -> t.Any:
        """See Set.nested_select."""
        return self._filtered(fields, attributes).nested_select(*fields, **attributes)

    def cte(self, name: str, *fields: t.Any, **attributes: t.Any) -> t.Any:
        """See Set.cte."""
        return self._filtered(fields, attributes).cte(name, *fields, **attributes)


class AffectedSet(UpdateSet):
    """An ID-restricted hook Set carrying the IDs already obtained by the write."""

    def __init__(self, db: DAL, query: Query, affected_ids: list[PrimaryKey]):
        """Match the affected rows by key, ignoring common filters (the update may have moved them out)."""
        super().__init__(db, query, ignore_common_filters=True)
        self.affected_ids = affected_ids
