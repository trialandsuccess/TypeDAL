"""Deletes fetch the ids they need as raw values, without building a Row per id."""

import typing as t
from pathlib import Path

import pytest

from pydal.objects import Row, Rows

from src.typedal import TypeDAL, TypedTable
from src.typedal.set_types import UpdateSet
from src.typedal.helpers import first_column
from src.typedal.pydal_compat import SQLite

from .compat_support import adapters, make_db


class DeleteItem(TypedTable):
    name: str


def test_first_column() -> None:
    assert first_column([(1, "x"), (2, "y")], [], ["a", "b"], blob_decode=True, cacheable=False) == [1, 2]
    assert first_column([]) == []


class NormalizedRow(Row):
    def __getitem__(self, key: str) -> t.Any:
        value = super().__getitem__(key)
        return value * 10 if key == "id" and "_extra" in self.__dict__ else value


class ReversedRows(Rows):
    def __iter__(self) -> t.Iterator[t.Any]:
        yield from reversed(list(super().__iter__()))


class NormalizedRowDAL(TypeDAL):
    Row = NormalizedRow


class ReversedRowsDAL(TypeDAL):
    Rows = ReversedRows


class NormalizingSQLite(SQLite):
    def parse(self, rows: t.Any, fields: t.Any, colnames: list[str], *args: t.Any, **kwargs: t.Any) -> t.Any:
        if colnames == ["id"]:
            rows = [(row[0] * 10,) for row in rows]
        return super().parse(rows, fields, colnames, *args, **kwargs)


class ResolvingSQLite(SQLite):
    def expand_all(self, fields: t.Any, tabledict: t.Any) -> t.Any:
        if tuple(fields) == ("id",) and len(tabledict) == 1:
            return [next(iter(tabledict.values()))._id]
        return super().expand_all(fields, tabledict)


ADAPTERS = {"adapter": NormalizingSQLite, "expansion": ResolvingSQLite}


@pytest.mark.parametrize("custom", ["row", "adapter", "expansion"])
def test_custom_parsing_still_builds_the_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, custom: str) -> None:
    if custom in ADAPTERS:
        monkeypatch.setitem(adapters._registry_, "sqlite", ADAPTERS[custom])
    cls = NormalizedRowDAL if custom == "row" else TypeDAL
    db = make_db(f"sqlite://{tmp_path / 'custom.db'}", tmp_path, cls=cls, enable_typedal_caching=True)
    try:
        db.define(DeleteItem)
        for name in "abc":
            DeleteItem.insert(name=name)
        db.delete_item.id.filter_out = lambda value: value * 10  # cache dependencies are stored under these ids
        query = DeleteItem.where(DeleteItem.name != "").cache()
        assert sorted(r.name for r in query.collect()) == ["a", "b", "c"]
        assert query.collect().metadata["cache"]["status"] == "cached"

        assert db(db.delete_item.name == "a").delete() == 1
        assert sorted(r.name for r in query.collect()) == ["b", "c"]  # the cache hook found the dependency
        assert DeleteItem.where(name="b").delete() == [20]  # custom parsing produced the returned id
    finally:
        db.close()


def test_custom_rows_keep_their_order(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'custom.db'}", tmp_path, cls=ReversedRowsDAL, enable_typedal_caching=False)
    try:
        db.define(DeleteItem)
        for name in "abc":
            DeleteItem.insert(name=name)
        assert DeleteItem.where(DeleteItem.name != "").delete() == [3, 2, 1]
    finally:
        db.close()


class ReversedSet(UpdateSet):
    def select(self, *fields: t.Any, **attributes: t.Any) -> t.Any:
        rows = super().select(*fields, **attributes)
        if fields == ("id",):
            rows.records.reverse()
        return rows


class ReversedSetDAL(TypeDAL):
    def where(self, query: t.Any = None, ignore_common_filters: bool | None = None) -> t.Any:
        return ReversedSet(self, super().where(query, ignore_common_filters).query)


@pytest.mark.parametrize("cached", [False, True])
def test_custom_set_select_still_builds_the_ids(tmp_path: Path, cached: bool) -> None:
    db = make_db(f"sqlite://{tmp_path / 'set.db'}", tmp_path, cls=ReversedSetDAL, enable_typedal_caching=cached)
    try:
        db.define(DeleteItem)
        DeleteItem.insert(name="one")
        DeleteItem.insert(name="two")
        if cached:
            query = DeleteItem.where(DeleteItem.id > 0).cache()
            assert len(query.collect()) == 2
            assert db(db.delete_item.id > 0).delete() == 2
            assert len(query.collect()) == 0
        else:
            assert DeleteItem.where(DeleteItem.id > 0).delete() == [2, 1]
    finally:
        db.close()
