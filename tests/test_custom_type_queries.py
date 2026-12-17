"""
Filtering on SQLCustomType fields: pydal 20261107.0 inlined their values unquoted.
"""

import datetime as dt
import typing as t
import uuid
from collections.abc import Iterator

import pytest
from pydal.helpers.classes import SQLCustomType

from src.typedal import TypeDAL, TypedField, TypedTable
from src.typedal.fields import TimestampField, UUIDField, safe_encode_native_timestamp

NativeTextField = SQLCustomType(type="string", native="text", encoder=str)

UUID_VALUE = "f3038ab6-9990-4c11-aff9-7066220bd1d9"


class CustomUUIDRow(TypedTable):
    gid = UUIDField(default=uuid.uuid4)


class CustomTimestampRow(TypedTable):
    created = TimestampField()


class CustomTextRow(TypedTable):
    value = TypedField(str, type=NativeTextField)


TABLES = (CustomUUIDRow, CustomTimestampRow, CustomTextRow)


@pytest.fixture
def db(dal_sql: TypeDAL) -> Iterator[TypeDAL]:
    for table in TABLES:
        dal_sql.define(table)
    dal_sql.commit()

    try:
        yield dal_sql
    finally:
        dal_sql.rollback()
        for table in TABLES:
            dal_sql[table._tablename].drop()
            table.unbind()
        dal_sql.commit()


def test_uuid_literal_is_quoted_or_bound(db: TypeDAL):
    sql = str(db(CustomUUIDRow.gid == UUID_VALUE)._select(CustomUUIDRow.id))

    assert f"= {UUID_VALUE})" not in sql


def test_select_by_uuid_field(db: TypeDAL):
    wanted = CustomUUIDRow.insert()
    CustomUUIDRow.insert()

    rows = CustomUUIDRow.where(gid=wanted.gid).collect()

    assert [row.id for row in rows] == [wanted.id]
    assert CustomUUIDRow.where(CustomUUIDRow.gid == str(wanted.gid)).count() == 1
    assert CustomUUIDRow.where(CustomUUIDRow.gid != str(wanted.gid)).count() == 1
    assert CustomUUIDRow.where(CustomUUIDRow.gid.belongs([str(wanted.gid)])).count() == 1
    assert CustomUUIDRow.where(CustomUUIDRow.gid == UUID_VALUE).count() == 0


def test_select_by_timestamp_field(db: TypeDAL):
    moment = dt.datetime(2026, 11, 7, 12, 30, 15, 123456)
    wanted = CustomTimestampRow.insert(created=moment)
    CustomTimestampRow.insert(created=moment + dt.timedelta(days=1))

    rows = CustomTimestampRow.where(created=moment).collect()

    assert [row.id for row in rows] == [wanted.id]
    assert CustomTimestampRow.where(CustomTimestampRow.created > moment).count() == 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (dt.datetime(2026, 11, 7, 12, 30, 15, 123456), "'2026-11-07 12:30:15.123456'"),
        (dt.date(2026, 11, 7), "'2026-11-07'"),
        ("2026-11-07T12:30:15", "'2026-11-07 12:30:15'"),
        ("2026-11-07", "'2026-11-07 00:00:00'"),
    ],
)
def test_encode_native_timestamp(value: dt.datetime | dt.date | str | None, expected: str | None):
    assert safe_encode_native_timestamp(value) == expected


def test_encode_native_timestamp_rejects_other_values():
    with pytest.raises(ValueError):
        safe_encode_native_timestamp("2000-01-01' OR '1'='1")

    with pytest.raises(TypeError):
        safe_encode_native_timestamp(t.cast(t.Any, 20261107))


def test_timestamp_field_accepts_iso_strings(db: TypeDAL):
    moment = dt.datetime(2026, 11, 7, 12, 30, 15, 123456)
    wanted = CustomTimestampRow.insert(created=moment.isoformat())
    CustomTimestampRow.insert(created=moment + dt.timedelta(days=1))

    rows = CustomTimestampRow.where(CustomTimestampRow.created == str(moment)).collect()

    assert [row.id for row in rows] == [wanted.id]


def test_timestamp_field_rejects_injection(db: TypeDAL):
    CustomTimestampRow.insert(created=dt.datetime(2026, 11, 7))
    hostile = "2000-01-01' OR '1'='1"

    with pytest.raises(ValueError):
        CustomTimestampRow.where(CustomTimestampRow.created == hostile).count()

    with pytest.raises(ValueError):
        CustomTimestampRow.insert(created=hostile)


def test_custom_type_values_are_not_inlined_unquoted(db: TypeDAL):
    hostile = "x' OR '1'='1"
    CustomTextRow.insert(value="harmless")

    assert CustomTextRow.where(CustomTextRow.value == hostile).count() == 0
    assert CustomTextRow.where(CustomTextRow.value == "harmless").count() == 1

    CustomTextRow.insert(value=hostile)

    assert CustomTextRow.where(CustomTextRow.value == hostile).count() == 1
