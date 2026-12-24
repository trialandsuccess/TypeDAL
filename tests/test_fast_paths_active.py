"""
Check that every fast path runs on an unmodified PyDAL adapter.

If PyDAL moves or renames code that a fast path checks for, TypeDAL silently falls back and other tests can still pass.
If this test fails after a PyDAL upgrade, update the checks and keep this test as written (see `pydal` in
pyproject.toml).
"""

import typing as t
from pathlib import Path

import pytest

from pydal.objects import Row

from src.typedal import TypedTable, parsing, tables
from src.typedal.caching import _dependency_probe_sql
from src.typedal.helpers import _stock_select, plain_rows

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


def test_fast_paths_are_active_on_stock_adapters(
    cdb: t.Any, statements: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    statements.clear()
    rows = CanaryThing.bulk_insert([{"name": f"n{i}", "amount": i} for i in range(5)])
    inserts = [s for s in statements if s.startswith("INSERT")]
    assert len(rows) == 5
    assert len(inserts) == 1 and " RETURNING " in inserts[0]

    # check that the select calls `_column_plan` because both parsers return the same rows
    planned: list[int] = []
    plan = parsing._column_plan
    monkeypatch.setattr(parsing, "_column_plan", lambda *a: planned.append(1) or plan(*a))
    selected = cdb(cdb.canary_thing).select()
    assert planned

    selection = cdb(cdb.canary_thing)
    assert _stock_select(selection, cdb._adapter, {})
    assert plain_rows(selection)

    assert _dependency_probe_sql(cdb, "canary_thing") is not None
    assert "canary_thing" in vars(cdb)["_typedal_dependency_probes"]

    assert tables.stock_hydration(CanaryThing)
    assert type(selected[0]) is Row and tables._plain_storage(selected[0].__dict__)
