"""Faster hydration produces the same model instances and TypedRows as before, even for unusual rows and models."""

import typing as t
from pathlib import Path

import pytest
from pydal.objects import Row

from src.typedal import TypeDAL, TypedRows, TypedTable
from src.typedal import tables

from .compat_support import make_db

METHODS = ["as_dict", "__json__", "as_json", "as_xml", "update", "delete_record", "update_record"]
mixin_log: list[str] = []


class LoggingMixin:
    def __setattr__(self, key: str, value: t.Any) -> None:
        mixin_log.append(key)
        super().__setattr__(key, value)


class HydMixedIn(TypedTable, LoggingMixin):
    name: str


class Recording:
    """A data descriptor that receives the value from object.__setattr__ in place of a write to the instance dict."""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __get__(self, instance: t.Any, owner: type) -> t.Any:
        return self if instance is None else instance.__dict__.get(f"_recorded_{self.name}")

    def __set__(self, instance: t.Any, value: t.Any) -> None:
        instance.__dict__[f"_recorded_{self.name}"] = value


class HydDescriptor(TypedTable):
    name: str
    as_xml = Recording()


class HydPlain(TypedTable):
    name: str


class HydOther(TypedTable):
    name: str


class HydOwnTable(TypedTable):
    name: str

    @classmethod
    def _ensure_table_defined(cls) -> t.Any:
        return HydOther._table  # the constructor honours the model's own _ensure_table_defined


class HydMovesId(TypedTable):
    name: str

    def _setup_instance_methods(self) -> None:
        super()._setup_instance_methods()
        if isinstance(self._row, Row):
            self._row.id += 100


@pytest.fixture
def hdb(tmp_path: Path) -> t.Iterator[TypeDAL]:
    db = make_db(f"sqlite://{tmp_path / 'hyd.db'}", tmp_path, enable_typedal_caching=False)
    try:
        for model in (HydMixedIn, HydDescriptor, HydPlain, HydOther, HydOwnTable, HydMovesId):
            db.define(model)
        for model in (HydMixedIn, HydDescriptor, HydPlain, HydMovesId):
            model.insert(name="x")
        HydOther.insert(name="other")
        HydPlain.insert(name="y")
        mixin_log.clear()
        yield db
    finally:
        db.close()


def describe(inst: t.Any) -> list[t.Any]:
    """Return the instance __dict__ with bound methods reduced to their function, since instances never share those."""
    return [(k, getattr(v, "__func__", v), getattr(v, "__self__", inst) is inst) for k, v in inst.__dict__.items()]


def test_a_mixin_setattr_after_typedtable_sees_the_methods(hdb: TypeDAL) -> None:
    inst = HydMixedIn.first()
    assert mixin_log == ["_row", *METHODS, "_rows"]
    assert inst.as_dict()["name"] == "x"


def test_a_data_descriptor_gets_the_method(hdb: TypeDAL) -> None:
    inst = HydDescriptor.first()
    assert "as_xml" not in inst.__dict__
    # the descriptor stored the value as it would during setattr
    assert inst.__dict__["_recorded_as_xml"] == inst._as_xml
    assert inst.as_dict()["name"] == "x"


def test_own_ensure_table_defined(hdb: TypeDAL) -> None:
    assert HydOwnTable(1).name == "other"  # its own table (hyd_own_table) is empty


class OwnRow(Row):
    """Its values are looked up with row[key], since a subclass can change that."""


ROWS = [
    {"id": 1, "name": "plain"},
    {"id": 1, "name": "a", "keys": lambda: ("id",)},  # dict.update calls the row's own keys()
    {"id": 1, 2: "int key"},  # row[2] looks up "2"
    {"id": 1, "_extra": {"name": "extra"}, "name": "own"},  # row[key] looks in _extra first
]


@pytest.mark.parametrize("data", ROWS)
def test_rows_hydrate_as_before(hdb: TypeDAL, data: dict[t.Any, t.Any]) -> None:
    def build(row: Row) -> t.Any:
        row.__dict__.update(data)
        try:
            return describe(HydPlain(row))
        except Exception as error:  # noqa: BLE001
            return type(error)

    assert build(Row()) == build(OwnRow())


def test_a_column_named_like_an_attribute_of_every_object(hdb: TypeDAL) -> None:
    row = Row()
    row.__dict__.update({"id": 1, "__class__": "value"})
    assert HydPlain(row).__dict__["__class__"] is Row  # what row["__class__"] finds


def test_from_rows_reads_the_id_first(hdb: TypeDAL) -> None:
    rows = hdb(hdb.hyd_plain).select(orderby=hdb.hyd_plain.id)
    assert list(TypedRows.from_rows(rows, HydPlain, into=HydMovesId).records) == [1, 2]


def test_from_rows_checks_init_per_row(hdb: TypeDAL) -> None:
    seen: list[int] = []

    class Once:
        def __bool__(self) -> bool:
            return not seen

        def __call__(self, instance: t.Any, row: Row) -> None:
            seen.append(row.id)

    rows = hdb(hdb.hyd_plain).select(orderby=hdb.hyd_plain.id)
    TypedRows.from_rows(rows, HydPlain, init=t.cast(t.Any, Once()))
    assert seen == [1]


class RedirectMeta(tables.TableMeta):
    def __getattribute__(self, col: str) -> t.Any:
        if col == "_table" and type.__getattribute__(self, "_table") is not None:
            return type.__getattribute__(HydOther, "_table")  # a metaclass with its own lookup
        return super().__getattribute__(col)


class HydRedirected(TypedTable, metaclass=RedirectMeta):
    name: str


def test_a_metaclass_with_its_own_lookup(hdb: TypeDAL) -> None:
    hdb.define(HydRedirected)
    assert HydRedirected(1).name == "other"  # its own table is empty


class ShiftedRows(TypedRows):  # type: ignore[type-arg]
    @staticmethod
    def _get_id(row: Row, model: t.Any) -> int:
        return t.cast(int, row.id) + 100


def test_rows_with_their_own_ids(hdb: TypeDAL) -> None:
    rows = hdb(hdb.hyd_plain).select(orderby=hdb.hyd_plain.id)
    assert list(ShiftedRows.from_rows(rows, HydPlain).records) == [101, 102]
