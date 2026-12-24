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


ROWS = [
    {"id": 1, "name": "plain"},
    {"id": 1, "name": "a", "keys": lambda: ("id",)},  # dict.update calls the row's own keys()
    {"id": 1, 2: "int key"},  # row[2] looks up "2"
    {"id": 1, "__class__": "dunder"},  # row["__class__"] finds Row's attribute first
    {"id": 1, "_extra": {"name": "extra"}, "name": "own"},  # row[key] looks in _extra first
]


@pytest.mark.parametrize("data", ROWS)
def test_rows_hydrate_as_before(hdb: TypeDAL, monkeypatch: pytest.MonkeyPatch, data: dict[t.Any, t.Any]) -> None:
    def build() -> t.Any:
        row = Row()
        row.__dict__.update(data)
        try:
            return describe(HydPlain(row))
        except Exception as error:  # noqa: BLE001
            return type(error)

    fast = build()
    monkeypatch.setattr(tables, "_plain_storage", lambda storage: False)  # the row[key] route
    assert fast == build()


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


def test_plain_rows_store_the_same(hdb: TypeDAL, monkeypatch: pytest.MonkeyPatch) -> None:
    fast = HydPlain.first()
    with monkeypatch.context() as patch:
        patch.setattr(tables, "_plain_storage", lambda storage: False)
        slow = HydPlain.first()
    assert describe(fast) == describe(slow)  # same keys, order and values


class RedirectMeta(tables.TableMeta):
    def __getattribute__(self, col: str) -> t.Any:
        if col == "_table" and type.__getattribute__(self, "_table") is not None:
            return type.__getattribute__(HydOther, "_table")  # a metaclass with its own lookup
        return super().__getattribute__(col)


class HydRedirected(TypedTable, metaclass=RedirectMeta):
    name: str


class HydBorrowed(TypedTable):
    name: str


def test_table_lookups_that_lead_elsewhere(hdb: TypeDAL, monkeypatch: pytest.MonkeyPatch) -> None:
    hdb.define(HydRedirected)
    hdb.define(HydBorrowed)
    assert HydRedirected(1).name == "other"  # its own table is empty
    monkeypatch.setattr(HydBorrowed, "_ensure_table_defined", HydOther._ensure_table_defined)
    assert HydBorrowed(1).name == "other"  # another model's bound method


class SwapRow(Row):
    """
    Checking this row's truth value swaps the model's backing row.

    Assignment must read the backing row again after the check.
    """

    holder: t.ClassVar[list[t.Any]] = []

    def __bool__(self) -> bool:
        if self.holder:
            inst, replacement = self.holder.pop()
            object.__setattr__(inst, "_row", replacement)
        return True


def test_assignment_reads_the_row_after_its_truth_check(hdb: TypeDAL) -> None:
    row = SwapRow(id=1, name="x")
    inst = HydPlain(row)
    replacement = Row(id=1, name="x")
    SwapRow.holder.append((inst, replacement))
    inst.name = "z"
    assert replacement.name == "z"
    assert row.name == "x"


class KeysDict(dict):  # type: ignore[type-arg]
    def keys(self) -> t.Any:
        return ["id"]


def test_row_storage_that_is_not_a_plain_dict(hdb: TypeDAL) -> None:
    row = Row()
    row.__dict__ = KeysDict(id=1, name="a")
    assert "name" not in HydPlain(row).__dict__  # dict.update(row) used the row's keys(), as before


def test_from_rows_looks_up_get_id_per_row(hdb: TypeDAL, monkeypatch: pytest.MonkeyPatch) -> None:
    class OwnRows(TypedRows):  # type: ignore[type-arg]
        pass

    def init(instance: t.Any, row: Row) -> None:
        monkeypatch.setattr(OwnRows, "_get_id", staticmethod(lambda row, model: row.id + 100))

    rows = hdb(hdb.hyd_plain).select(orderby=hdb.hyd_plain.id)
    assert list(OwnRows.from_rows(rows, HydPlain, init=init).records) == [1, 102]


class LendingMeta(tables.TableMeta):
    def __getattribute__(self, col: str) -> t.Any:
        if col == "_ensure_table_defined" and type.__getattribute__(self, "_table") is not None:
            return HydOther._ensure_table_defined  # another model's bound method, from the metaclass
        return super().__getattribute__(col)


class HydLent(TypedTable, metaclass=LendingMeta):
    name: str


def test_a_metaclass_lookup_is_used_for_the_table(hdb: TypeDAL) -> None:
    hdb.define(HydLent)
    assert HydLent(1).name == "other"  # its own table is empty
