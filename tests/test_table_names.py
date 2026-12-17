"""
Tests for defining tables with names that collide with TypeDAL's own DAL attributes.

pydal rejects table names where `hasattr(db, tablename)` is true; attributes added by TypeDAL (e.g. `session`)
must not prevent defining tables with those names.
"""

import contextlib
import typing as t

import pytest
from pydal import DAL, Field

from src.typedal import AsyncSession, TypeDAL, TypedTable

# exclude names inherited from pydal.DAL; those remain reserved by pydal
TYPEDAL_ONLY_NAMES = sorted(name for name in set(dir(TypeDAL)) - set(dir(DAL)) if not name.startswith("_"))


@pytest.fixture
def db() -> t.Iterator[TypeDAL]:
    with contextlib.closing(TypeDAL("sqlite:memory", enable_typedal_caching=False)) as database:
        yield database


@pytest.mark.parametrize("tablename", TYPEDAL_ONLY_NAMES)
def test_define_table_with_name_of_typedal_attribute(db: TypeDAL, tablename: str) -> None:
    table = db.define_table(tablename, Field("token"))

    row_id = table.insert(token="abc")

    assert db[tablename] is table
    assert db(db[tablename].id == row_id).select().first().token == "abc"


def test_table_shadows_typedal_method_on_that_instance_only(db: TypeDAL) -> None:
    table = db.define_table("session", Field("token"))

    assert db.session is table
    assert isinstance(TypeDAL.session(db), AsyncSession)

    with contextlib.closing(TypeDAL("sqlite:memory", enable_typedal_caching=False)) as other_db:
        assert isinstance(other_db.session(), AsyncSession)


def test_table_named_define_does_not_break_typedal(db: TypeDAL) -> None:
    db.define_table("define", Field("token"))

    # db.define is now the table; try_define must not resolve define on the instance
    db.try_define(Session)

    assert Session.insert(token="abc").token == "abc"


def test_lazy_table_with_typedal_attribute_name_is_defined_eagerly() -> None:
    with contextlib.closing(TypeDAL("sqlite:memory", lazy_tables=True, enable_typedal_caching=False)) as database:
        table = database.define_table("session", Field("token"))

        assert database.session is table


class Session(TypedTable):
    token: str


def test_define_typed_table_named_session(db: TypeDAL) -> None:
    db.define(Session)

    row = Session.insert(token="abc")

    assert Session(row.id).token == "abc"
    assert db["session"]._tablename == "session"


def test_typedal_attribute_name_rejects_invalid_table_arguments(db: TypeDAL) -> None:
    with pytest.raises(SyntaxError, match="bogus"):
        db.define_table("session", Field("token"), bogus=True)


def test_typedal_attribute_name_accepts_fields_keyword(db: TypeDAL) -> None:
    table = db.define_table("session", fields=[Field("token")])

    assert table.fields == ["id", "token"]


def test_typedal_attribute_name_is_checked_for_reserved_keywords() -> None:
    with contextlib.closing(TypeDAL("sqlite:memory", check_reserved=["all"], enable_typedal_caching=False)) as database:
        database.define_table("define", Field("token"))

        with pytest.raises(SyntaxError, match="reserved"):
            database.define_table("session", Field("token"))
