"""
Canary test for whether every fast path runs on a stock pydal adapter.

Each fast path checks for stock pydal code and falls back silently if the check fails. A pydal release that moves or
renames the code those checks rely on could disable every fast path while the other tests still pass. If this fails
after a pydal upgrade, keep this test as written and update the checks (see `pydal` in pyproject.toml).
"""

import typing as t
from pathlib import Path

import pytest

from pydal.objects import Row

from src.typedal import TypedTable, parsing, tables
from src.typedal.bulk_insert import _can_batch, _plain_table
from src.typedal.caching import _dependency_probe_sql, _stock_query_building
from src.typedal.helpers import plain_rows

from .compat_support import compat_uri, drop_all, make_db  # noqa: F401 - fixture


class CanaryThing(TypedTable):
    name: str
    amount: int


@pytest.fixture
def cdb(compat_uri: str, tmp_path: Path) -> t.Iterator[t.Any]:  # noqa: F811
    db = make_db(compat_uri, tmp_path)
    db.define(CanaryThing)
    db.commit()
    yield db
    drop_all(db)


def test_fast_paths_are_active_on_stock_adapters(cdb: t.Any, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = cdb._adapter
    table = cdb.canary_thing

    # the adapter and table support multi-row inserts, and bulk insert sends one multi-row statement
    assert _can_batch(table)
    assert _plain_table(table, [[(table.name, "x"), (table.amount, 1)]])
    statements: list[str] = []
    execute = type(adapter).execute
    monkeypatch.setattr(
        type(adapter), "execute", lambda self, *a, **k: statements.append(a[0]) or execute(self, *a, **k)
    )
    rows = CanaryThing.bulk_insert([{"name": f"n{i}", "amount": i} for i in range(5)])
    inserts = [s for s in statements if s.lstrip().upper().startswith("INSERT")]
    assert len(rows) == 5
    assert len(inserts) == 1 and " RETURNING " in inserts[0]

    # the installed row parser passes the stock check and builds a column plan for an ordinary select
    assert getattr(adapter.parse, "__func__", None) is parsing.fast_parse
    assert parsing._stock(adapter)
    planned: list[int] = []
    plan = parsing._column_plan
    monkeypatch.setattr(parsing, "_column_plan", lambda *a: planned.append(1) or plan(*a))
    selected = cdb(table).select()
    assert planned

    # delete fetches ids without building Row objects
    assert plain_rows(cdb(table))

    # writes probe for cache dependencies before deciding whether to delete cache entries
    assert _dependency_probe_sql(cdb, "canary_thing") is not None
    assert _stock_query_building(cdb)  # the probe SQL is built once per table

    # hydration recognises TableMeta's lookup and can copy a selected Row's storage directly
    assert type.__getattribute__(type(CanaryThing), "__getattribute__") is tables._META_GETATTRIBUTE
    storage = selected[0].__dict__
    assert type(selected[0]) is Row and type(storage) is dict
    assert tables._plain_storage(storage)
