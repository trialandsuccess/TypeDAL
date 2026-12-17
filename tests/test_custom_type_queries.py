"""
Filtering on SQLCustomType fields: pydal 20261107.0 inlined their values unquoted.
"""

import datetime as dt
import uuid
from collections.abc import Iterator

import pytest
from pydal.helpers.classes import SQLCustomType

from src.typedal import TypeDAL, TypedField, TypedTable
from src.typedal.fields import TimestampField, UUIDField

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


def test_custom_type_values_are_not_inlined_unquoted(db: TypeDAL):
    hostile = "x' OR '1'='1"
    CustomTextRow.insert(value="harmless")

    assert CustomTextRow.where(CustomTextRow.value == hostile).count() == 0
    assert CustomTextRow.where(CustomTextRow.value == "harmless").count() == 1

    CustomTextRow.insert(value=hostile)

    assert CustomTextRow.where(CustomTextRow.value == hostile).count() == 1
