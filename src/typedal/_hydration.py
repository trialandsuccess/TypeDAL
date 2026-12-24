"""Internal fast-path helpers for hydrating stock TypedTable instances and joined relationships."""

from __future__ import annotations

import typing as t
from collections import defaultdict
from dataclasses import dataclass

from ._gc import paused_gc
from .helpers import looks_like, normalize_table_key_name, normalize_table_keys
from .tables import (
    TypedTable,
    _plain_storage,
    _TypedTable,
    append_joined,
    attach_joined,
    back_reference_names,
    drop_back_references,
    stock_hydration,
)
from .types import Row, Rows, T_MetaInstance, Table

if t.TYPE_CHECKING:
    from .core import TypeDAL
    from .relationships import Relationship

_OBJECT_NEW = object.__new__


def build_stock_instance[T_Table: _TypedTable](
    model_cls: type[T_Table],
    inner_row: Row,
    storage: dict[str, t.Any],
    hidden: tuple[str, ...] = (),
) -> T_Table:
    """Construct a stock TypedTable instance from a plain Row dict. `hidden` is the result of back_reference_names."""
    instance = t.cast(TypedTable, _OBJECT_NEW(model_cls))
    own = instance.__dict__
    own["_row"] = inner_row
    own.update(storage)
    if hidden:
        drop_back_references(own, hidden)
    # inline store_instance_methods because it runs once per row and the call alone accounts for a tenth of hydration
    # time
    own["as_dict"] = instance._as_dict
    own["__json__"] = own["as_json"] = instance._as_json
    own["as_xml"] = instance._as_xml
    own["update"] = instance._update
    own["delete_record"] = instance._delete_record
    own["update_record"] = instance._update_record
    return t.cast(T_Table, instance)


def unwrap_plain_row(raw_row: object) -> tuple[Row, dict[str, t.Any], int] | None:
    """Return `(inner_row, storage, id)` when `raw_row` is a plain single-table Row, else `None`."""
    if type(raw_row) is not Row:
        return None
    raw_dict = raw_row.__dict__
    if type(raw_dict) is not dict:
        return None

    inner_row = next(iter(raw_dict.values())) if len(raw_dict) == 1 and "_extra" not in raw_dict else raw_row
    if type(inner_row) is not Row:
        return None
    storage = inner_row.__dict__
    if type(storage) is not dict:
        return None

    row_id = storage.get("id")
    if not row_id or not _plain_storage(storage):
        return None

    return inner_row, storage, t.cast(int, row_id)


def hydrate_plain_rows(
    rows: Rows,
    target_model: type[_TypedTable],
    model: type[T_MetaInstance],
    get_id: t.Callable[[Row, type[T_MetaInstance]], int],
) -> dict[int, T_MetaInstance]:
    """Hydrate a compact stock `Rows` object into `{id: instance}`."""
    target_model._ensure_table_defined()
    raw_records = rows.records
    records: dict[int, T_MetaInstance] = {}
    hidden = back_reference_names(target_model)

    with paused_gc(len(raw_records)):
        for row_idx, raw_row in enumerate(raw_records):
            unwrapped = unwrap_plain_row(raw_row)
            if unwrapped is not None:
                inner_row, storage, row_id = unwrapped
                records[row_id] = t.cast(T_MetaInstance, build_stock_instance(target_model, inner_row, storage, hidden))
            else:
                row = rows[row_idx]
                row_id = get_id(row, model)
                records[row_id] = t.cast(T_MetaInstance, target_model(row))

    return records


@dataclass(slots=True)
class _RelationPlan:
    """Store the plan and track instances seen for one relationship, possibly nested, during a joined collect()."""

    column: str
    alias_key: str
    fallback_name: str
    model: type[_TypedTable] | None  # None means a plain pydal table whose Rows are used as they are
    is_stock: bool
    hidden: tuple[str, ...]  # see back_reference_names
    multiple: bool
    nested: tuple[_RelationPlan, ...]
    # Use id(parent record) as the key for each {relation id: instance} mapping. The same row (e.g. an author) gets a
    # separate instance for each parent object that references it.
    seen_by_parent: dict[int, dict[t.Any, _TypedTable | Row]]


def _compile_relation_plan(
    relationships: dict[str, Relationship[t.Any]],
    db: TypeDAL,
    join_alias: t.Callable[[str, Relationship[t.Any]], str],
) -> tuple[_RelationPlan, ...]:
    nodes: list[_RelationPlan] = []
    for column, relation in relationships.items():
        relation_table = relation.get_table(db)
        model = t.cast(type[_TypedTable], relation_table) if looks_like(relation_table, TypedTable) else None
        is_stock = model is not None and stock_hydration(model)
        if model is not None and is_stock:
            model._ensure_table_defined()  # build_stock_instance doesn't check
        nodes.append(
            _RelationPlan(
                column=column,
                alias_key=join_alias(column, relation),
                fallback_name=relation.get_table_name(),
                model=model,
                is_stock=is_stock,
                hidden=back_reference_names(model) if model is not None and is_stock else (),
                multiple=relation.multiple,
                nested=_compile_relation_plan(relation.nested, db, join_alias),
                seen_by_parent=defaultdict(dict),
            )
        )
    return tuple(nodes)


def _hydrate_maybe_stock[T_Table: _TypedTable](
    model_cls: type[T_Table],
    inner_row: Row,
    is_stock: bool,
    hidden: tuple[str, ...] = (),
) -> T_Table:
    if is_stock and type(inner_row) is Row:
        storage = inner_row.__dict__
        if type(storage) is dict and "id" in storage and _plain_storage(storage):
            return build_stock_instance(model_cls, inner_row, storage, hidden)
    return model_cls(inner_row)


def _set_value(record: _TypedTable | Row, is_stock: bool, name: str, value: t.Any) -> None:
    """
    Set the value as `attach_joined(record, name, value)` does.

    Use a faster path for a stock instance when `name` isn't a reference column.
    """
    if is_stock and name not in record.__dict__["_row"].__dict__:
        record.__dict__[name] = value
    else:
        attach_joined(record, name, value)


def _attach_relations(
    source: dict[str, t.Any] | Row,
    parent: _TypedTable | Row,
    parent_is_stock: bool,
    nodes: tuple[_RelationPlan, ...],
) -> None:
    """Attach the related records found in one joined row (`{joined table: its columns}`) to `parent`."""
    for node in nodes:
        alias = node.alias_key
        relation_data = source[alias] if alias in source else source.get(node.fallback_name)
        if not relation_data or (relation_id := relation_data.id) is None:
            continue  # the left join found no matching row

        seen = node.seen_by_parent[id(parent)]
        instance = seen.get(relation_id)
        if is_new := instance is None:
            if node.model is None:
                instance = relation_data
            else:
                instance = _hydrate_maybe_stock(node.model, relation_data, node.is_stock, node.hidden)
            seen[relation_id] = instance

        if node.nested:
            # check nested relationships even for an existing instance because this row may contain new related data
            # (e.g. a second article)
            if is_new:
                # access __dict__ directly because setattr or getattr would trigger the relationship descriptors
                own = instance.__dict__
                own["_nested"] = [child.column for child in node.nested]  # for __getstate__
                for child in node.nested:
                    own.setdefault(child.column, [] if child.multiple else None)
            _attach_relations(source, instance, node.is_stock, node.nested)

        if is_new and node.multiple:
            append_joined(parent, node.column, instance)
        elif is_new:
            _set_value(parent, parent_is_stock, node.column, instance)


def collect_joined_records[T_Table: _TypedTable](
    rows: Rows,
    db: TypeDAL,
    main_table: Table,
    into: type[T_Table],
    relationships: dict[str, Relationship[t.Any]],
    join_alias: t.Callable[[str, Relationship[t.Any]], str],
    init: t.Callable[[_TypedTable, Row], None] | None = None,
) -> tuple[dict[int, T_Table], dict[int, list[Row]]]:
    """Hydrate joined rows into `(records, raw_per_id)`, both keyed by the main table's row id."""
    records: dict[int, T_Table] = {}
    raw_per_id: dict[int, list[Row]] = defaultdict(list)

    main_table_name = str(main_table)
    into_stock = stock_hydration(into)
    if into_stock:
        into._ensure_table_defined()
    hidden = back_reference_names(into) if into_stock else ()
    plan = _compile_relation_plan(relationships, db, join_alias)

    # skip the GC pause when the caller provides `init`, which can take any amount of time
    with paused_gc(0 if init else len(rows)):
        for row in rows.records if type(rows) is Rows else rows:
            # each joined row has the form {joined table: its columns}. Reading a stock pydal Row through its __dict__
            # is much faster than Row lookups and gives the same results when there is no `_extra`.
            source: dict[str, t.Any] | Row = row
            if type(row) is Row and "_extra" not in row.__dict__:
                source = row.__dict__
                normalized = _OBJECT_NEW(Row)
                normalized.__dict__ = {normalize_table_key_name(key): value for key, value in source.items()}
            else:
                normalized = normalize_table_keys(row)

            main = source[main_table_name]
            main_id = main.id
            raw_per_id[main_id].append(normalized)

            record = records.get(main_id)
            if record is None:
                record = records[main_id] = _hydrate_maybe_stock(into, main, into_stock, hidden)
                if init:
                    init(record, row)
                if into_stock:
                    record.__dict__["_with"] = list(relationships)
                else:
                    record._with = list(relationships)
                for column, relationship in relationships.items():
                    _set_value(record, into_stock, column, [] if relationship.multiple else None)

            _attach_relations(source, record, into_stock, plan)

    return records, raw_per_id
