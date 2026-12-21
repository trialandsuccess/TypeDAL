"""Internal fast-path helpers for hydrating stock TypedTable instances and joined relationships."""

from __future__ import annotations

import typing as t
from collections import defaultdict
from dataclasses import dataclass

from .helpers import looks_like, normalize_table_key_name, normalize_table_keys, paused_gc
from .tables import TypedTable, _plain_storage, _TypedTable, stock_hydration
from .types import Row, Rows, Table, T_MetaInstance

if t.TYPE_CHECKING:
    from .core import TypeDAL
    from .relationships import Relationship

_OBJECT_NEW = object.__new__


def build_stock_instance[T_Table: _TypedTable](
    model_cls: type[T_Table],
    inner_row: Row,
    storage: dict[str, t.Any],
    set_empty_rows: bool = False,
) -> T_Table:
    """Construct a stock TypedTable instance directly from a plain Row dict."""
    instance = t.cast(TypedTable, _OBJECT_NEW(model_cls))
    own = instance.__dict__
    own["_row"] = inner_row
    own.update(storage)
    own["as_dict"] = instance._as_dict
    own["__json__"] = own["as_json"] = instance._as_json
    own["as_xml"] = instance._as_xml
    own["update"] = instance._update
    own["delete_record"] = instance._delete_record
    own["update_record"] = instance._update_record
    if set_empty_rows:
        own["_rows"] = ()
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
    """Hydrate a compact stock `Rows` object into `{id: instance}` with `_rows = ()` already set."""
    target_model._ensure_table_defined()
    raw_records = rows.records
    records: dict[int, T_MetaInstance] = {}

    def _run() -> None:
        for row_idx, raw_row in enumerate(raw_records):
            unwrapped = unwrap_plain_row(raw_row)
            if unwrapped is not None:
                inner_row, storage, row_id = unwrapped
                records[row_id] = t.cast(T_MetaInstance, build_stock_instance(target_model, inner_row, storage, True))
            else:
                row = rows[row_idx]
                row_id = get_id(row, model)
                instance = t.cast(T_MetaInstance, target_model(row))
                instance.__dict__["_rows"] = ()
                records[row_id] = instance

    if len(raw_records) >= 100:
        with paused_gc():
            _run()
    else:
        _run()
    return records


@dataclass(slots=True)
class _RelationPlan:
    """Pre-compiled per-query metadata for one relationship node in a joined collect()."""

    column: str
    alias_key: str
    fallback_name: str
    relation_table: type[_TypedTable] | Table
    is_typed: bool
    is_stock: bool
    multiple: bool
    nested: tuple[_RelationPlan, ...]
    seen_by_parent: dict[int, dict[t.Any, _TypedTable | Row]]


def _compile_relation_plan(
    relationships: dict[str, Relationship[t.Any]],
    db: TypeDAL,
    join_alias: t.Callable[[str, Relationship[t.Any]], str],
) -> tuple[_RelationPlan, ...]:
    nodes: list[_RelationPlan] = []
    for column, relation in relationships.items():
        relation_table = relation.get_table(db)
        is_typed = looks_like(relation_table, TypedTable)
        is_stock = is_typed and isinstance(relation_table, type) and stock_hydration(relation_table)
        if is_stock and isinstance(relation_table, type):
            relation_table._ensure_table_defined()
        nested_plan = _compile_relation_plan(relation.nested, db, join_alias) if relation.nested else ()
        nodes.append(
            _RelationPlan(
                column=column,
                alias_key=join_alias(column, relation),
                fallback_name=relation.get_table_name(),
                relation_table=relation_table,
                is_typed=is_typed,
                is_stock=is_stock,
                multiple=relation.multiple,
                nested=nested_plan,
                seen_by_parent={},
            )
        )
    return tuple(nodes)


def _hydrate_maybe_stock[T_Table: _TypedTable](
    model_cls: type[T_Table],
    inner_row: Row,
    is_stock: bool,
) -> T_Table:
    if is_stock and type(inner_row) is Row:
        storage = inner_row.__dict__
        if type(storage) is dict and "id" in storage and _plain_storage(storage):
            return build_stock_instance(model_cls, inner_row, storage)
    return model_cls(inner_row)


def _apply_relation_plan(
    row_dict: dict[str, t.Any] | None,
    row: Row,
    parent_record: _TypedTable | Row,
    parent_stock: bool,
    nodes: tuple[_RelationPlan, ...],
) -> None:
    parent_id = id(parent_record)
    parent_own = parent_record.__dict__ if parent_stock else None
    parent_row_dict = (
        parent_own["_row"].__dict__ if parent_own is not None and type(parent_own.get("_row")) is Row else None
    )

    for node in nodes:
        if row_dict is not None:
            relation_data = row_dict.get(node.alias_key)
            if relation_data is None and node.alias_key not in row_dict:
                relation_data = row_dict.get(node.fallback_name)
        else:
            relation_data = row[node.alias_key] if node.alias_key in row else row.get(node.fallback_name)

        if not relation_data:
            continue

        if type(relation_data) is Row and type(relation_data.__dict__) is dict:
            rel_id = relation_data.__dict__.get("id")
        else:
            rel_id = relation_data.id
        if rel_id is None:
            continue

        seen_for_parent = node.seen_by_parent.get(parent_id)
        if seen_for_parent is not None and (existing := seen_for_parent.get(rel_id)) is not None:
            if node.nested:
                _apply_relation_plan(row_dict, row, existing, node.is_stock, node.nested)
            continue

        if seen_for_parent is None:
            seen_for_parent = node.seen_by_parent[parent_id] = {}

        if node.is_typed and isinstance(node.relation_table, type) and issubclass(node.relation_table, _TypedTable):
            instance: _TypedTable | Row = _hydrate_maybe_stock(node.relation_table, relation_data, node.is_stock)
        else:
            instance = relation_data
        seen_for_parent[rel_id] = instance

        if node.nested:
            inst_own = instance.__dict__
            for child in node.nested:
                if child.column not in inst_own:
                    inst_own[child.column] = [] if child.multiple else None
            _apply_relation_plan(row_dict, row, instance, node.is_stock, node.nested)

        if node.multiple:
            target_list = parent_own[node.column] if parent_own is not None else parent_record[node.column]
            target_list.append(instance)
        elif parent_own is not None:
            parent_own[node.column] = instance
            if parent_row_dict is not None:
                parent_row_dict[node.column] = instance
        else:
            parent_record[node.column] = instance


def collect_joined_records[T_Table: _TypedTable](
    rows: Rows,
    db: TypeDAL,
    main_table: Table,
    into: type[T_Table],
    relationships: dict[str, Relationship[t.Any]],
    join_alias: t.Callable[[str, Relationship[t.Any]], str],
    init: t.Callable[[_TypedTable, Row], None] | None = None,
) -> tuple[dict[int, T_Table], dict[int, list[Row]]]:
    """Hydrate joined rows into `(records, raw_per_id)` using a pre-compiled relationship plan."""
    records: dict[int, T_Table] = {}
    raw_per_id: dict[int, list[Row]] = defaultdict(list)

    main_table_name = str(main_table)
    into_stock = stock_hydration(into)
    if into_stock:
        into._ensure_table_defined()

    rel_cols = tuple(relationships.keys())
    rel_defaults = tuple((col, rel.multiple) for col, rel in relationships.items())
    plan = _compile_relation_plan(relationships, db, join_alias)

    norm_first_keys: t.KeysView[str] | None = None
    norm_key_pairs: tuple[tuple[str, str], ...] = ()
    raw_rows_iter: t.Iterable[Row] = rows.records if type(rows) is Rows else rows

    for row in raw_rows_iter:
        row_dict = row.__dict__ if type(row) is Row and type(row.__dict__) is dict else None
        if row_dict is not None and "_extra" not in row_dict:
            main = row_dict.get(main_table_name)
            if main is None:
                main = row[main_table]
            row_keys = row_dict.keys()
            if row_keys != norm_first_keys:
                norm_first_keys = row_keys
                norm_key_pairs = tuple((raw_key, normalize_table_key_name(raw_key)) for raw_key in row_keys)
            norm_row = _OBJECT_NEW(Row)
            norm_row.__dict__ = {norm_key: row_dict[raw_key] for raw_key, norm_key in norm_key_pairs}
        else:
            row_dict = None
            main = row[main_table]
            norm_row = normalize_table_keys(row)

        if type(main) is Row and type(main.__dict__) is dict and "id" in main.__dict__:
            main_id = main.__dict__["id"]
        else:
            main_id = main.id

        raw_per_id[main_id].append(norm_row)

        parent_record = records.get(main_id)
        if parent_record is None:
            parent_record = _hydrate_maybe_stock(into, main, into_stock)
            records[main_id] = parent_record
            if init:
                init(parent_record, row)
            if into_stock:
                parent_own = parent_record.__dict__
                parent_row_dict = parent_own["_row"].__dict__ if type(parent_own.get("_row")) is Row else None
                parent_own["_with"] = list(rel_cols)
                for col, multiple in rel_defaults:
                    default_val: list[_TypedTable | Row] | None = [] if multiple else None
                    parent_own[col] = default_val
                    if parent_row_dict is not None:
                        parent_row_dict[col] = default_val
            else:
                parent_record._with = list(rel_cols)
                for col, multiple in rel_defaults:
                    parent_record[col] = [] if multiple else None

        _apply_relation_plan(row_dict, row, parent_record, into_stock, plan)

    return records, raw_per_id
