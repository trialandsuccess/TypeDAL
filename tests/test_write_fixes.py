"""Writes that used to lose, change or misreport data, on every database TypeDAL supports."""

import datetime as dt
import enum
import typing as t
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from pydal import Field
from testcontainers.community.mysql import MySqlContainer

from src.typedal import QueryBuilder, TypeDAL, TypedField, TypedTable
from src.typedal.fields import DecimalField

from .compat_support import make_db


class Plain(enum.Enum):
    DRAFT = "draft"
    DONE = "done"


class Text(str, enum.Enum):
    DRAFT = "draft"
    DONE = "done"


class Number(enum.Enum):
    LOW = 1
    HIGH = 2


class Amount(enum.Enum):
    HALF = Decimal("0.50")


class WriteArticle(TypedTable):
    plain: Plain
    text: Text = TypedField(Text, default=Text.DRAFT)
    number: Number
    amount: Amount | None


class WriteName(TypedTable):
    name: str


class WriteNote(TypedTable):
    body: str | None


class WriteTags(TypedTable):
    tags: list[str]


class WriteAlarm(TypedTable):
    at = TypedField(dt.time, default=dt.time(23, 59, 59, 600000))
    note: str | None


class WriteLedger(TypedTable):
    amount = DecimalField(18, 6)
    extra = DecimalField(18, 6, notnull=False)
    checked = DecimalField(18, 6, notnull=False, requires=[])


@pytest.fixture(scope="module", params=["sqlite", "postgres", "mysql:8.4", "mariadb:11"])
def uri(request: pytest.FixtureRequest) -> Iterator[str]:
    if request.param == "sqlite":
        yield "sqlite://writes.sqlite"
    elif request.param == "postgres":
        from tests.conftest import postgres

        yield "postgres://" + postgres.get_connection_url().split("://")[-1]
    else:
        with MySqlContainer(request.param) as container:
            yield "mysql://" + container.get_connection_url().split("://")[-1]


@pytest.fixture
def db(uri: str, tmp_path: Path) -> Iterator[TypeDAL]:
    db = make_db(uri, tmp_path)
    try:
        yield db
    finally:
        db.rollback()
        for name in reversed(list(db.tables)):
            db[name].drop("cascade" if db._dbname == "postgres" else "")
        db.commit()
        db.close()


def test_enum_members_are_stored_as_their_value(db: TypeDAL) -> None:
    db.define(WriteArticle)
    row = WriteArticle.insert(plain=Plain.DRAFT, number=Number.LOW, amount=Amount.HALF)
    assert (row.plain, row.text, row.number, row.amount) == (Plain.DRAFT, Text.DRAFT, Number.LOW, Amount.HALF)
    assert list(db.executesql("SELECT plain, text, number FROM write_article")[0]) == ["draft", "draft", 1]

    # a bare update_record() writes the parsed values back
    row.update_record()
    assert WriteArticle(row.id).plain is Plain.DRAFT
    row.update_record(plain=Plain.DONE, text=Text.DONE)
    assert WriteArticle.where(plain=Plain.DONE).where(WriteArticle.text == Text.DONE).count() == 1
    assert WriteArticle.where(WriteArticle.number.belongs([member.value for member in Number])).count() == 1
    assert WriteArticle.where(WriteArticle.text.contains(Text.DONE)).count() == 1

    rows = WriteArticle.bulk_insert([{"plain": Plain.DRAFT, "number": number} for number in Number])
    assert [row.number for row in rows] == [Number.LOW, Number.HIGH]


def test_documented_enum_conversion(db: TypeDAL) -> None:
    db.define(WriteArticle)
    WriteArticle.insert(plain="Plain.DRAFT", number=1)
    for member in Plain:
        WriteArticle.where(WriteArticle.plain == f"Plain.{member.name}").update(plain=member)
    assert WriteArticle(1).plain is Plain.DRAFT


def test_list_items(db: TypeDAL) -> None:
    db.define(WriteTags)
    items = ["a\x1f", "\x1fa", "\x1fa|", "|b", "b|", "c|d", "plain"]
    row = WriteTags.insert(tags=items)
    assert row.tags == items
    for item in items:
        assert WriteTags.where(WriteTags.tags.contains(item)).count() == 1, item
    assert WriteTags.where(WriteTags.tags.contains("|plain")).count() == 0
    assert WriteTags.insert(tags=[Plain.DRAFT]).tags == ["draft"]


def test_try_define_keeps_uncommitted_writes(db: TypeDAL) -> None:
    db.define(WriteName)
    db.executesql("CREATE TABLE write_note (id INTEGER PRIMARY KEY, body VARCHAR(20))")
    db.commit()
    # nothing to keep:
    db.try_define(WriteNote)
    WriteName.insert(name="Ann")
    db.try_define(WriteNote)
    db.commit()
    assert WriteName.count() == 1


def test_try_define_after_a_failed_statement(db: TypeDAL) -> None:
    db.executesql("CREATE TABLE write_note (id INTEGER PRIMARY KEY, body VARCHAR(20))")
    db.commit()
    with pytest.raises(Exception, match="nonexistent"):
        db.executesql("SELECT * FROM nonexistent")
    db.try_define(WriteNote)
    assert WriteNote.count() == 0


def test_rollback_to_a_savepoint_that_is_gone(db: TypeDAL) -> None:
    db.define(WriteName)
    db.commit()
    WriteName.insert(name="Ann")
    db._rollback_to("missing")
    assert WriteName.count() == 0


def test_validated_decimals_keep_their_digits(db: TypeDAL) -> None:
    db.define(WriteLedger)
    amount = Decimal("15812819376.734202")
    values, errors = WriteLedger.amount.validate(str(amount))
    assert (values, errors) == (amount, None)
    row, errors = WriteLedger.validate_and_insert(amount=amount, extra=None)
    assert not errors
    if db._dbname != "sqlite":  # which stores decimals as floats
        assert row.amount == amount
    assert WriteLedger.validate_and_insert(amount="abc")[1]
    assert WriteLedger.checked.requires == []


def test_delete_reports_every_deleted_row(db: TypeDAL) -> None:
    db.define(WriteName)
    WriteName.insert(name="x")
    after = []
    WriteName.before_delete_once(lambda _: WriteName.insert(name="x") and None)
    WriteName.after_delete(lambda _: after.append(True) and None)
    assert WriteName.where(name="x").delete() == [1, 2]
    assert WriteName.count() == 0
    assert after == [True]

    WriteName.before_delete(lambda _: True)
    WriteName.insert(name="x")
    assert WriteName.where(name="x").delete() == []
    assert WriteName.count() == 1


def test_delete_without_matches_or_a_plain_select(db: TypeDAL, monkeypatch: pytest.MonkeyPatch) -> None:
    db.define(WriteName)
    assert WriteName.where(name="x").delete() == []
    monkeypatch.setattr("src.typedal.updates.plain_rows", lambda _: False)
    WriteName.insert(name="x")
    assert WriteName.where(name="x").delete() == [1]


def test_delete_uses_the_adapters_own_delete(db: TypeDAL, monkeypatch: pytest.MonkeyPatch) -> None:
    db.define(WriteName)
    WriteName.insert(name="x")
    adapter_class = type(db._adapter)
    delete = adapter_class.delete
    deleted: list[str] = []

    def own_delete(self: t.Any, table: t.Any, query: t.Any) -> t.Any:
        deleted.append(table._tablename)
        return delete(self, table, query)

    monkeypatch.setattr(adapter_class, "delete", own_delete, raising=False)
    assert WriteName.where(name="x").delete() == [1]
    assert "write_name" in deleted


def test_delete_locks_rows_before_reading_them(db: TypeDAL, uri: str, tmp_path: Path) -> None:
    if db._dbname != "mysql":
        pytest.skip("only MySQL and MariaDB need a lock")
    db.define(WriteName)
    WriteName.insert(name="x")
    db.commit()
    other = make_db(uri, tmp_path, enable_typedal_caching=False)
    errors: list[str] = []

    def change_row(_: t.Any) -> None:
        other.executesql("SET innodb_lock_wait_timeout = 1")
        with pytest.raises(Exception) as error:
            other.executesql("UPDATE write_name SET name = 'y'")
        errors.append(str(error.value))
        other.rollback()

    try:
        WriteName.before_delete(change_row)
        assert db(db.write_name.id > 0).delete() == 1
        assert "Lock wait timeout" in errors[0]
    finally:
        other.close()


def test_update_reports_rows_that_already_match(db: TypeDAL) -> None:
    db.define(WriteName)
    WriteName.bulk_insert([{"name": "Ann"}, {"name": "Bob"}])
    updated: list[t.Any] = []
    WriteName.after_update(lambda rows, _: updated.append(rows.count()) and None)
    assert sorted(WriteName.where(WriteName.id > 0).update(name="Ann")) == [1, 2]
    assert updated == [2]


def test_update_of_the_primary_key(db: TypeDAL) -> None:
    db.define(WriteName)
    WriteName.insert(name="Ann")
    updated: list[t.Any] = []
    WriteName.after_update(lambda rows, _: updated.append([row.id for row in rows.select()]) and None)
    assert WriteName.where(id=1).update(id=100) == [100]
    assert WriteName.where(id=100).update(id="200") == [200]
    assert WriteName.where(id=200).update(id=WriteName.id * 2) == [400]
    assert updated == [[100], [200], [400]]


def test_update_error_handler(db: TypeDAL) -> None:
    db.define_table("coded", Field("code", length=20, unique=True))
    db.coded.bulk_insert([{"code": "a"}, {"code": "b"}])
    db.commit()
    updated: list[t.Any] = []
    db.coded._after_update.append(lambda *_: updated.append(1))
    with pytest.raises(Exception, match=r"(?i)unique|duplicate"):
        db(db.coded.code == "b").update(code="a")
    db.rollback()
    db.coded._on_update_error = lambda *_: 0
    assert db(db.coded.code == "b").update(code="a") == 0
    assert updated == []


def test_composite_keys(db: TypeDAL) -> None:
    db.define_table(
        "stock", Field("shop", "integer"), Field("code", length=20), Field("n", "integer"), primarykey=["shop", "code"]
    )
    for shop in range(601):
        db.stock.insert(shop=shop, code="x", n=0)
    counts: list[int] = []
    db.stock._after_update.append(lambda rows, _: counts.append(rows.count()))
    db(db.stock.n == 0).update(n=1)
    assert counts == [601]
    assert db(db.stock.shop == 5).update_ids(code="y") == [(5, "y")]
    if db._dbname == "sqlite":
        return  # PyDAL can't delete from tables without an id on SQLite
    assert db(db.stock.shop < 2).delete_ids() in ([(0, "x"), (1, "x")], [(1, "x"), (0, "x")])


def test_time_fractions(db: TypeDAL) -> None:
    db.define(WriteAlarm)
    value = dt.time(8, 30, 15, 600000)
    default = WriteAlarm.insert(note="default")
    given = WriteAlarm.insert(at=dt.time(23, 59, 59, 600000))
    assert default.at == given.at == dt.time(23, 59, 59)
    WriteAlarm.insert(at=value)
    assert WriteAlarm.where(WriteAlarm.at == value).count() == 1


def test_insert_without_values(db: TypeDAL) -> None:
    db.define(WriteNote)
    assert WriteNote.insert().body is None
    assert "INSERT INTO" in WriteNote._insert()


def test_cancelled_delete_record_keeps_the_instance(db: TypeDAL) -> None:
    db.define(WriteName)
    row = WriteName.insert(name="Ann")
    WriteName.before_delete_once(lambda _: True)
    assert row.delete_record() == 0
    assert row.name == "Ann"
    assert row.delete_record() == 1
    assert not row


def test_delete_with_a_custom_id_name(db: TypeDAL) -> None:
    db.define_table("legacy", Field("uid", "id"), Field("n", "integer"))
    db.legacy.insert(n=1)
    assert QueryBuilder(db.legacy).where(db.legacy.n > 0).delete() == [1]
