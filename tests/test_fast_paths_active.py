"""
Canary: on a stock pydal adapter every fast path is switched on.

Each fast path first checks that pydal's own code is in use and silently falls back when it is not, so a pydal
release that moves or renames what those checks look at would turn them all off without failing any other test.
If this fails after a pydal upgrade, update the checks (see `pydal` in pyproject.toml), not this test.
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

    # bulk insert: the adapter and the table allow multi-row statements, and one is sent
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

    # row parsing: installed, considered stock, and an ordinary select plans its columns
    assert getattr(adapter.parse, "__func__", None) is parsing.fast_parse
    assert parsing._stock(adapter)
    planned: list[int] = []
    plan = parsing._column_plan
    monkeypatch.setattr(parsing, "_column_plan", lambda *a: planned.append(1) or plan(*a))
    selected = cdb(table).select()
    assert planned

    # delete: ids are fetched without building Row objects
    assert plain_rows(cdb(table))

    # cache invalidation: writes probe first instead of always deleting
    assert _dependency_probe_sql(cdb, "canary_thing") is not None
    assert _stock_query_building(cdb)  # and its SQL is built once per table

    # hydration: TableMeta's lookup is recognised and a selected Row's storage can be copied as it is
    assert type.__getattribute__(type(CanaryThing), "__getattribute__") is tables._META_GETATTRIBUTE
    storage = selected[0].__dict__
    assert type(selected[0]) is Row and type(storage) is dict
    assert tables._plain_storage(storage)
