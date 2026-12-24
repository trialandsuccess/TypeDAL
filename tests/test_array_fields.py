"""
ArrayField: native PostgreSQL arrays that behave like pydal's list:string / list:integer.
"""

import json
import re
import subprocess
import sys
import typing as t
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import TypeAdapter
from pydal.validators import ValidationError

from src.typedal import TypeDAL, TypedTable, relationship
from src.typedal.bulk_insert import _can_batch
from src.typedal.caching import cache_models
from src.typedal.fields import (
    IS_ARRAY_OF,
    ArrayField,
    ListIntegerField,
    ListStringField,
    NativeArrayField,
    NativeArrayType,
    TypedField,
)
from src.typedal.mixins import PydanticMixin

from .compat_support import drop_all

DOCS = Path(__file__).parent.parent / "docs"

GID = uuid.UUID("f3038ab6-9990-4c11-aff9-7066220bd1d9")
OTHER_GID = uuid.UUID("0c6b1c4e-6d2e-4bb0-9d0a-3b7f3d1f9a11")
# text that would break if it were not quoted and escaped:
TRICKY = ["a,b", 'q"uote', "it's", "back\\slash", "{brace}", " sp ", "NULL", "null", "50%", "x_y", "a|b", "ünï", "a\nb"]


class ArrayOwner(TypedTable, PydanticMixin):
    name: str
    codes = ArrayField(str)

    things = relationship(list["ArrayThing"], condition=lambda owner, thing: owner.id == thing.owner, join="left")


class ArrayThing(TypedTable, PydanticMixin):
    name = TypedField(str, notnull=False, unique=True)
    owner = TypedField(ArrayOwner, notnull=False)
    tags = ArrayField(str)
    nums = ArrayField(int)
    ids = ArrayField(uuid.UUID)
    maybe_tags = ArrayField(str, notnull=False)
    maybe_nums = ArrayField(int, notnull=False)
    maybe_ids = ArrayField(uuid.UUID, notnull=False)


class ArrayVersusList(TypedTable):
    """The same values in pydal's format and in a native array."""

    list_s = ListStringField(notnull=False)
    array_s = ArrayField(str, notnull=False)
    list_i = ListIntegerField(notnull=False)
    array_i = ArrayField(int, notnull=False)


TABLES = (ArrayOwner, ArrayThing, ArrayVersusList)


@pytest.fixture
def adb(dal_psql: TypeDAL) -> Iterator[TypeDAL]:
    for table in TABLES:
        dal_psql.define(table)
    dal_psql.commit()
    try:
        yield dal_psql
    finally:
        dal_psql.rollback()
        for name in reversed(list(dal_psql.tables)):
            dal_psql[name].drop("cascade")
        dal_psql.commit()


def names(query: t.Any) -> set[str]:
    return {row.name for row in ArrayThing.where(query).collect()}


# definition


def test_field_definition(adb: TypeDAL):
    sql = ArrayThing._sql()
    assert "\"tags\" text[] NOT NULL DEFAULT '{}'" in sql
    assert "\"nums\" bigint[] NOT NULL DEFAULT '{}'" in sql
    assert "\"ids\" uuid[] NOT NULL DEFAULT '{}'" in sql
    assert '"maybe_tags" text[],' in sql

    field = adb.array_thing.tags
    assert isinstance(field, NativeArrayField)
    # pydal and py4web look at these to treat it as a list field:
    assert field.type.startswith("list:")
    assert not field.type.startswith()
    assert field.type.split(":") == ["list", "string"]
    assert adb.array_thing.nums.type.split(":") == ["list", "integer"]


@pytest.mark.parametrize("element", [float, bool, bytes, list[str]])
def test_unsupported_element_type(element: t.Any):
    with pytest.raises(TypeError, match="choose one of: str, int, UUID"):
        ArrayField(element)


def test_other_databases_raise_when_defining(dal_sqlite: TypeDAL):
    class ArrayOnSqlite(TypedTable):
        tags = ArrayField(str)

    with pytest.raises(NotImplementedError, match="`tags` is an ArrayField, which only works on PostgreSQL .*sqlite"):
        dal_sqlite.define(ArrayOnSqlite)

    assert "array_on_sqlite" not in dal_sqlite.tables


def test_default_is_not_shared_between_rows(adb: TypeDAL):
    adb.array_thing._before_insert.append(lambda row: row["tags"].append("hook"))

    first, second = ArrayThing.insert(), ArrayThing.insert()

    assert first.tags == second.tags == ["hook"]
    assert adb.array_thing.tags.default == []


def test_callable_default(adb: TypeDAL):
    class ArrayCallableDefault(TypedTable):
        tags = ArrayField(str, default=lambda: ["x"])

    adb.define(ArrayCallableDefault)

    assert ArrayCallableDefault.insert().tags == ["x"]


# storing and reading


def test_store_and_read(adb: TypeDAL):
    row = ArrayThing.insert(tags=TRICKY, nums=[1, -2, 2**63 - 1], ids=[GID, str(OTHER_GID)])

    row = ArrayThing(row.id)
    assert row.tags == TRICKY
    assert row.nums == [1, -2, 2**63 - 1]
    assert row.ids == [GID, OTHER_GID]


def test_none_and_empty_stay_different(adb: TypeDAL):
    maybe = ("maybe_tags", "maybe_nums", "maybe_ids")

    empty = ArrayThing.insert(**dict.fromkeys(maybe, []))
    null = ArrayThing.insert(**dict.fromkeys(maybe))
    omitted = ArrayThing.insert()

    for name in maybe:
        field = adb.array_thing[name]
        assert ArrayThing(empty.id)[name] == []
        assert ArrayThing(null.id)[name] is None
        assert ArrayThing(omitted.id)[name] is None
        assert {row.id for row in ArrayThing.where(field == None).collect()} == {null.id, omitted.id}
        assert {row.id for row in ArrayThing.where(field == []).collect()} == {empty.id}

    # required fields default to []
    assert (omitted.tags, omitted.nums, omitted.ids) == ([], [], [])


def test_required_field_rejects_none(adb: TypeDAL):
    with pytest.raises(adb._adapter.driver.IntegrityError):
        ArrayThing.insert(tags=None)


def test_blank_and_none_items_are_dropped(adb: TypeDAL):
    row = ArrayThing.insert(
        tags=["a", "", "  ", None, " b "], nums=[1, "", " ", None, 2], ids=[None, "", GID], maybe_tags=["", None]
    )

    assert row.tags == ["a", " b "]
    assert row.nums == [1, 2]
    assert row.ids == [GID]
    assert row.maybe_tags == []


def test_single_value_becomes_a_list(adb: TypeDAL):
    row = ArrayThing.insert(tags="one", nums=0, ids=GID)
    assert (row.tags, row.nums, row.ids) == (["one"], [0], [GID])

    row = ArrayThing.insert(tags=("a", "b"), nums={3}, ids=str(GID), maybe_tags="")
    assert (row.tags, row.nums, row.ids, row.maybe_tags) == (["a", "b"], [3], [GID], [])


def test_invalid_items_raise(adb: TypeDAL):
    with pytest.raises(ValueError):
        ArrayThing.insert(nums=["x"])
    with pytest.raises(ValueError):
        ArrayThing.insert(ids=["not-a-uuid"])


def test_null_items_from_other_programs_are_dropped(adb: TypeDAL):
    adb.executesql(
        f"INSERT INTO array_thing(tags, nums, ids) VALUES ('{{a,NULL}}', '{{NULL,1}}', '{{NULL,{GID}}}'), "
        "('{}', '{}', '{NULL}')"
    )

    first, second = ArrayThing.collect()
    assert (first.tags, first.nums, first.ids) == (["a"], [1], [GID])
    assert second.ids == []


def test_uuid_arrays_with_a_registered_driver_type():
    # after psycopg2.extras.register_uuid() the driver returns lists instead of a string
    assert NativeArrayType(uuid.UUID).decode([GID, None]) == [GID]


@pytest.mark.parametrize(
    "value",
    [None, [], "x", " b ", 5, ["a", "", " ", " b "], ("t", "u"), [1, 2.5, True], "a|b", ["a|b"], TRICKY, ["x"] * 3],
)
def test_strings_are_stored_like_pydal(adb: TypeDAL, value: t.Any):
    row = ArrayVersusList.insert(list_s=value, array_s=value)

    row = ArrayVersusList(row.id)
    assert row.array_s == row.list_s


@pytest.mark.parametrize("value", [None, [], 5, "7", [1, ""], ["3", 4.9, True], (1, 2)])
def test_integers_are_stored_like_pydal(adb: TypeDAL, value: t.Any):
    row = ArrayVersusList.insert(list_i=value, array_i=value)

    row = ArrayVersusList(row.id)
    assert row.array_i == row.list_i


# validating


@pytest.mark.parametrize(
    "value", [None, "", "x", "a, b", "a; b", '["a", "b,c", ""]', "[broken", '["a"', ["a", "", " b "], [1]]
)
def test_strings_are_validated_like_pydal(adb: TypeDAL, value: t.Any):
    row, errors = ArrayVersusList.validate_and_insert(list_s=value, array_s=value)

    assert not errors
    assert row.array_s == row.list_s


@pytest.mark.parametrize("value", [None, "", "1", "1, 2", "[1, 2]", [1, "2"], "x", ["x"], [1.5], "[1"])
def test_integers_are_validated_like_pydal(adb: TypeDAL, value: t.Any):
    row, errors = ArrayVersusList.validate_and_insert(list_i=value, array_i=value)

    if errors:
        assert errors["array_i"] == errors["list_i"]
    else:
        assert row.array_i == row.list_i


def test_validation_keeps_none_and_empty_apart(adb: TypeDAL):
    row, _ = ArrayThing.validate_and_insert(maybe_tags=[], maybe_nums=None, tags=None, nums=[0, None, " "])

    assert row.maybe_tags == []
    assert row.maybe_nums is None
    assert row.tags == []  # like pydal, a required list accepts an empty form value
    assert row.nums == [0]


def test_uuids_are_validated(adb: TypeDAL):
    row, errors = ArrayThing.validate_and_insert(ids=f"{GID}, {OTHER_GID}")
    assert not errors
    assert row.ids == [GID, OTHER_GID]

    row, errors = ArrayThing.validate_and_insert(ids=[GID, "nope"])
    assert row is None
    assert errors == {"ids": "Enter a list of UUIDs"}

    with pytest.raises(ValidationError, match="custom"):
        IS_ARRAY_OF(int, error_message="custom").validate("x")


# searching


@pytest.fixture
def rows(adb: TypeDAL) -> TypeDAL:
    ArrayThing.insert(name="ab", tags=["Apple", "b c"], nums=[1, 2], ids=[GID])
    ArrayThing.insert(name="tricky", tags=TRICKY, nums=[12], ids=[OTHER_GID])
    ArrayThing.insert(name="empty")
    return adb


def test_contains_text_ignores_case(rows: TypeDAL):
    tags = ArrayThing.tags

    assert names(tags.contains("APPLE")) == {"ab"}
    assert names(tags.contains(["APPLE", "nope"])) == {"ab"}
    assert names(tags.contains(["APPLE", "B C"], all=True)) == {"ab"}
    assert names(tags.contains(["APPLE", "nope"], all=True)) == set()

    assert names(tags.contains("APPLE", case_sensitive=True)) == set()
    assert names(tags.contains(["APPLE", "b c"], case_sensitive=True)) == {"ab"}
    assert names(tags.contains(["APPLE", "b c"], all=True, case_sensitive=True)) == set()
    assert names(tags.contains(["Apple", "b c"], all=True, case_sensitive=True)) == {"ab"}


def test_contains_all_and_overlaps_match_case(rows: TypeDAL):
    tags, nums, ids = ArrayThing.tags, ArrayThing.nums, ArrayThing.ids

    assert names(tags.contains_all(["Apple", "b c"])) == {"ab"}
    assert names(tags.contains_all(["apple"])) == set()
    assert names(tags.overlaps(["Apple", "50%"])) == {"ab", "tricky"}
    assert names(tags.overlaps(["apple"])) == set()
    assert names(nums.contains_all([1, 2])) == {"ab"}
    assert names(nums.overlaps([2, 12])) == {"ab", "tricky"}
    assert names(ids.contains_all([GID, OTHER_GID])) == set()
    assert names(ids.overlaps([GID, OTHER_GID])) == {"ab", "tricky"}


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_contains_matches_whole_items_without_wildcards(rows: TypeDAL, case_sensitive: bool):
    def found(value: t.Any) -> set[str]:
        return names(ArrayThing.tags.contains(value, case_sensitive=case_sensitive))

    for item in TRICKY:
        assert found(item) == {"tricky"}, item

    for value in ("Appl", "%", "Appl%", "_pple", "5_%", "xzy", "a", "b", "{", "sp"):
        assert found(value) == set(), value

    # the prefilter joins the items with chr(1); a match across two items must not count
    assert found("Apple\x01b c") == set()


def test_contains_integers_and_uuids(rows: TypeDAL):
    nums, ids = ArrayThing.nums, ArrayThing.ids

    assert names(nums.contains(1)) == names(nums.contains("1")) == {"ab"}
    assert names(nums.contains([2, 12])) == {"ab", "tricky"}
    assert names(nums.contains([1, 2], all=True)) == {"ab"}
    assert names(ids.contains(GID)) == names(ids.contains(str(GID).upper())) == {"ab"}
    assert names(ids.contains([GID, OTHER_GID])) == {"ab", "tricky"}
    assert names(ids.contains([GID, OTHER_GID], all=True)) == set()


@pytest.mark.parametrize("field", ["tags", "nums", "ids"])
@pytest.mark.parametrize("empty", [[], (), "", [""]])
def test_searching_for_nothing_matches_no_rows(rows: TypeDAL, field: str, empty: t.Any):
    column = rows.array_thing[field]

    for match_all in (True, False):
        for case_sensitive in (True, False):
            assert names(column.contains(empty, all=match_all, case_sensitive=case_sensitive)) == set()

    assert names(column.contains_all(empty)) == set()
    assert names(column.overlaps(empty)) == set()


def test_searching_for_impossible_items_matches_no_rows(rows: TypeDAL):
    for value in ("abc", 1.5, 2**63, None, " "):
        assert names(ArrayThing.nums.contains(value)) == set()
        assert names(ArrayThing.nums.contains([1, value])) == {"ab"}
        assert names(ArrayThing.nums.contains([1, value], all=True)) == set()

    assert names(ArrayThing.ids.contains(["nope", GID])) == {"ab"}


def _same_matches(field_name: str, value: t.Any, match_all: bool) -> None:
    def ids(query: t.Any) -> list[int]:
        return [row.id for row in ArrayVersusList.where(query).orderby(ArrayVersusList.id).collect()]

    native = getattr(ArrayVersusList, f"array_{field_name}").contains(value, all=match_all)
    pydal = getattr(ArrayVersusList, f"list_{field_name}").contains(value, all=match_all)
    assert ids(native) == ids(pydal)
    # rows with NULL are in neither result
    assert ids(~native) == ids(~pydal)


@pytest.mark.parametrize("match_all", [True, False])
def test_contains_text_matches_like_pydal(adb: TypeDAL, match_all: bool):
    # items with a | are left out: pydal matches 'a' in ['a|b'], which isn't a whole item
    for value in (["A", "b c"], ["a%", "x_y"], ["axy", "ÜNÏ"], ["it's", "back\\slash"], [], None):
        ArrayVersusList.insert(list_s=value, array_s=value)

    for value in ("a", "A", ["a"], ["A", "axy"], ["A", "b C"], ["A", ""], ["A", "  "], ["A", None], "  ", "%", "a%"):
        _same_matches("s", value, match_all)
    for value in ("x_y", "x%", ("a", "a%"), "IT'S", "back\\slash", "ünï", "b", "c"):
        _same_matches("s", value, match_all)


@pytest.mark.parametrize("match_all", [True, False])
def test_contains_integer_matches_like_pydal(adb: TypeDAL, match_all: bool):
    for value in ([1, 2], [12], [-1], [], None):
        ArrayVersusList.insert(list_i=value, array_i=value)

    for value in (1, "1", 1.0, 1.5, -1, "abc", 2**70, [1, "abc"], [1, 2], [1, 12], [1, None], [1, ""], "  "):
        _same_matches("i", value, match_all)


def test_other_operators(rows: TypeDAL):
    tags, nums = ArrayThing.tags, ArrayThing.nums

    assert names(tags.like("%brace%")) == {"tricky"}
    assert names(tags.ilike("%APPLE%")) == {"ab"}
    assert names(nums.len() == 2) == {"ab"}
    assert names(nums.len() == 0) == {"empty"}
    # == compares the whole array, also for bigint and uuid
    assert names(tags == ["Apple", "b c"]) == {"ab"}
    assert names(nums == [1, 2]) == {"ab"}
    assert names(ArrayThing.ids == [GID]) == {"ab"}
    assert names(nums.belongs([[12], [1, 2]])) == {"ab", "tricky"}
    assert {row.name for row in ArrayThing.where(nums=[12]).collect()} == {"tricky"}


# joins


def test_relationship_joins_and_aliases(adb: TypeDAL):
    owner = ArrayOwner.insert(name="Apple", codes=["B C", "1"])
    empty_owner = ArrayOwner.insert(name="empty")
    ArrayThing.insert(name="one", owner=owner, tags=["apple", "x"], nums=[owner.id], maybe_ids=[GID])
    ArrayThing.insert(name="two", owner=owner, tags=["b c"], nums=[])

    first, second = ArrayOwner.join("things").orderby(ArrayOwner.id).collect()
    assert first.codes == ["B C", "1"]
    assert {thing.name: thing.tags for thing in first.things} == {"one": ["apple", "x"], "two": ["b c"]}
    assert {thing.name: thing.maybe_ids for thing in first.things} == {"one": [GID], "two": None}
    assert (second.id, second.codes, second.things) == (empty_owner.id, [], [])

    # filter on a column of the joined table
    row = ArrayOwner.join("things", condition_and=lambda _, thing: thing.tags.contains("APPLE")).first_or_fail()
    assert [thing.name for thing in row.things] == ["one"]

    other = adb.array_thing.with_alias("other")
    assert [row.name for row in adb(other.tags.contains(["X", "nope"])).select(other.name)] == ["one"]
    assert [row.name for row in adb(other.nums.contains(owner.id)).select(other.name)] == ["one"]


def test_contains_another_column(adb: TypeDAL):
    owner = ArrayOwner.insert(name="Apple", codes=["B C", "Apple"])
    ArrayThing.insert(name="one", tags=["apple", "x"], nums=[owner.id])
    ArrayThing.insert(name="two", tags=["Apple", "b c", "b"])

    def matches(query: t.Any) -> set[str]:
        return {row.name for row in adb(query).select(adb.array_thing.name)}

    things, owners = adb.array_thing, adb.array_owner
    assert matches(things.tags.contains(owners.name)) == {"one", "two"}
    assert matches(things.tags.contains(owners.name, case_sensitive=True)) == {"two"}
    assert matches(things.nums.contains(owners.id)) == {"one"}
    # another array works like a list
    assert matches(things.tags.contains(owners.codes)) == {"one", "two"}
    assert matches(things.tags.contains(owners.codes, all=True)) == {"two"}
    assert matches(things.tags.overlaps(owners.codes)) == {"two"}
    assert matches(things.tags.contains_all(owners.codes)) == set()


# writing and serializing


def test_update_and_upsert(adb: TypeDAL):
    row = ArrayThing.insert(name="x", tags=["old"], nums=[1], maybe_tags=["old"])

    ArrayThing.where(id=row.id).update(tags=["new", ""], nums=5, maybe_tags=None)
    row = ArrayThing(row.id)
    assert (row.tags, row.nums, row.maybe_tags) == (["new"], [5], None)

    row.update_record(tags=TRICKY, ids=[GID], maybe_tags=[])
    assert (row.tags, row.ids, row.maybe_tags) == (TRICKY, [GID], [])
    fresh = ArrayThing(row.id)
    assert (fresh.tags, fresh.ids, fresh.maybe_tags) == (TRICKY, [GID], [])

    updated = ArrayThing.upsert({"name": "x"}, tags="single", ids=[OTHER_GID, None], maybe_nums=[])
    assert updated.id == row.id
    assert (updated.tags, updated.ids, updated.maybe_nums) == (["single"], [OTHER_GID], [])

    inserted = ArrayThing.upsert({"name": "y"}, tags=TRICKY)
    assert inserted.id != row.id
    assert (inserted.tags, inserted.nums, inserted.maybe_tags) == (TRICKY, [], None)


def test_serializing(adb: TypeDAL):
    row = ArrayThing.insert(name="x", tags=TRICKY, nums=[1], ids=[GID], maybe_tags=[])
    row = ArrayThing(row.id)

    expected = {"tags": TRICKY, "nums": [1], "ids": [GID], "maybe_tags": [], "maybe_nums": None}
    assert expected.items() <= row.as_dict().items()
    assert expected.items() <= row.model_dump().items()

    in_json = expected | {"ids": [str(GID)]}
    assert in_json.items() <= json.loads(row.as_json()).items()
    # UUIDs stay objects here, the same as in a UUIDField
    assert expected.items() <= row.model_dump(mode="json").items()
    assert str(GID) in repr(row)
    assert in_json.items() <= json.loads(ArrayThing.collect().as_json())[0].items()


def test_generated_types(adb: TypeDAL):
    fields = ArrayThing.as_typeddict().__annotations__
    assert fields["tags"] == list[str]
    assert fields["ids"] == list[uuid.UUID]
    assert fields["maybe_nums"] == list[int] | None

    schema = TypeAdapter(ArrayThing).json_schema()["properties"]
    assert schema["ids"]["anyOf"][0] == {"items": {"format": "uuid", "type": "string"}, "type": "array"}


def test_cache(dal_psql_uri: str, tmp_path: Path):
    db = TypeDAL(dal_psql_uri, folder=str(tmp_path), migrate=True, enable_typedal_caching=True)
    try:
        for table in TABLES:
            db.define(table)
        owner = ArrayOwner.insert(name="o", codes=["c"])
        thing = ArrayThing.insert(owner=owner, tags=TRICKY, ids=[GID], maybe_tags=[])
        db.commit()

        query = ArrayOwner.join("things").where(ArrayOwner.codes.contains("C")).cache()
        for status in ("fresh", "cached"):
            rows = query.collect()
            assert rows.metadata["cache"]["status"] == status
            cached = rows.first().things[0]
            assert (cached.tags, cached.ids, cached.maybe_tags, cached.maybe_ids) == (TRICKY, [GID], [], None)

        # another search is another cache entry
        assert not ArrayOwner.join("things").where(ArrayOwner.codes.contains("d")).cache().collect()

        thing.update_record(tags=["changed"])
        assert query.collect().first().things[0].tags == ["changed"]
        assert cache_models(db)
    finally:
        drop_all(db)


# bulk inserts


BULK = [
    {"tags": TRICKY, "nums": [1, "2", None], "ids": [GID, str(OTHER_GID)], "maybe_tags": []},
    {"tags": "single", "nums": 0, "ids": GID, "maybe_tags": None},
    {"tags": ["", " ", None], "nums": [], "ids": [], "maybe_tags": [" b "]},
    {"tags": {"set"}, "nums": (1, 2), "ids": [None], "maybe_tags": ""},
]


def test_bulk_insert_batches_and_stores_the_same_values(adb: TypeDAL, statements: list[str]):
    def values(rows: t.Iterable[t.Any]) -> list[t.Any]:
        ids = [str(row.id) for row in rows]
        return adb.executesql(
            "SELECT tags, nums, ids, maybe_tags, maybe_nums, maybe_ids "  # noqa: S608
            f"FROM array_thing WHERE id IN ({','.join(ids)}) ORDER BY id"
        )

    single = [ArrayThing.insert(**row) for row in BULK]
    statements.clear()
    batched = ArrayThing.bulk_insert(BULK)
    assert len([sql for sql in statements if sql.startswith("INSERT")]) == 1

    assert values(batched) == values(single)
    assert [row.tags for row in batched] == [row.tags for row in single]
    assert [row.ids for row in batched] == [row.ids for row in single]
    # omitted fields get their own default
    assert [(row.tags, row.maybe_tags) for row in ArrayThing.bulk_insert([{"name": "a"}, {"name": "b"}])] == [
        ([], None),
        ([], None),
    ]

    with pytest.raises(ValueError):
        ArrayThing.bulk_insert([{"nums": [1]}, {"nums": ["x"]}])


def test_bulk_insert_does_not_batch_customized_array_types(adb: TypeDAL):
    class CustomArrayType(NativeArrayType):
        """May have an encoder with side effects."""

    assert _can_batch(adb.array_thing)
    adb.array_thing.tags.type = CustomArrayType(str)
    assert not _can_batch(adb.array_thing)


# indexes


def test_searches_use_a_gin_index(adb: TypeDAL):
    adb.executesql(
        """
        INSERT INTO array_thing(name, tags, nums, ids)
        SELECT 'n' || i, ARRAY['tag ' || i, 'common'], ARRAY[i, i + 1], ARRAY[md5(i::text)::uuid]
        FROM generate_series(1, 20000) AS i;
        CREATE INDEX array_tags_idx ON array_thing USING gin (tags);
        CREATE INDEX array_nums_idx ON array_thing USING gin (nums);
        CREATE INDEX array_ids_idx ON array_thing USING gin (ids);
        ANALYZE array_thing;
        """
    )
    tags, nums, ids = ArrayThing.tags, ArrayThing.nums, ArrayThing.ids
    gid = adb.executesql("SELECT ids[1]::text FROM array_thing WHERE name = 'n5'")[0][0]

    def plan(query: t.Any) -> str:
        return "\n".join(line for (line,) in adb.executesql("EXPLAIN " + adb(query)._select(adb.array_thing.name)))

    for index, query, found in [
        ("array_tags_idx", tags.contains("tag 5", case_sensitive=True), 1),
        ("array_tags_idx", tags.contains(["tag 5", "tag 6"], case_sensitive=True), 2),
        ("array_tags_idx", tags.contains(["tag 5", "common"], all=True, case_sensitive=True), 1),
        ("array_tags_idx", tags.contains_all(["tag 5"]), 1),
        ("array_tags_idx", tags.overlaps(["tag 5", "tag 6"]), 2),
        ("array_nums_idx", nums.contains(5), 2),
        ("array_nums_idx", nums.contains([5, 6], all=True), 1),
        ("array_nums_idx", nums.contains([5, 6]), 3),
        ("array_ids_idx", ids.contains(gid), 1),
        ("array_ids_idx", ids.contains([gid, GID]), 1),
        ("array_ids_idx", ids.contains([gid], all=True), 1),
    ]:
        assert f"Bitmap Index Scan on {index}" in plan(query), query
        assert adb(query).count() == found, query

    # documented: ignoring case can't use the index
    assert "Seq Scan" in plan(tags.contains("tag 5"))

    # joins on contains() use it too
    ArrayOwner.insert(name="tag 5")
    assert "array_nums_idx" in plan(nums.contains(adb.array_owner.id))


# migrations

MODEL = """
import uuid
from typedal import TypeDAL, TypedTable
from typedal.fields import ArrayField

db = TypeDAL("postgres://...")

@db.define()
class ArrayMigrated(TypedTable):
    name: str
"""
ARRAY_COLUMNS = """
    tags = ArrayField(str)
    nums = ArrayField(int)
    ids = ArrayField(uuid.UUID)
    maybe_tags = ArrayField(str, notnull=False)
"""


def test_generated_migrations(adb: TypeDAL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    before, after, migrations = tmp_path / "before.py", tmp_path / "after.py", tmp_path / "migrations.py"
    before.write_text(MODEL)
    after.write_text(MODEL + ARRAY_COLUMNS)
    monkeypatch.chdir(tmp_path)
    typedal = Path(sys.executable).parent / "typedal"

    def generate(*files: Path) -> str:
        arguments = ["--dialect", "postgres", "--magic", "--format", "edwh-migrate"]
        # in its own process, because pydal2sql keeps these options in a global that other tests would see
        result = subprocess.run(
            [typedal, "migrations.generate", *files, *arguments, "--output-file", migrations],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        sql = re.findall(r'executesql\("""(.*?)"""\)', migrations.read_text(), re.DOTALL)[-1]
        return t.cast(str, sql)

    def columns() -> dict[str, tuple[str, str]]:
        found = adb.executesql(
            "SELECT attname, format_type(atttypid, atttypmod), attnotnull FROM pg_attribute "
            "WHERE attrelid = 'array_migrated'::regclass AND attnum > 0 AND NOT attisdropped"
        )
        return {name: (sql_type, notnull) for name, sql_type, notnull in found}

    expected = {
        "tags": ("text[]", True),
        "nums": ("bigint[]", True),
        "ids": ("uuid[]", True),
        "maybe_tags": ("text[]", False),
    }

    create = generate(after)
    assert "CREATE TABLE" in create
    adb.executesql(create)
    assert expected.items() <= columns().items()
    adb.executesql("DROP TABLE array_migrated")

    migrations.unlink()
    adb.executesql(generate(before))
    adb.executesql("INSERT INTO array_migrated(name) VALUES ('existing')")
    alter = generate(before, after)
    assert "ADD" in alter
    # documented: pydal2sql leaves out the DEFAULT when it adds a column
    with pytest.raises(adb._adapter.driver.IntegrityError):
        adb.executesql("SAVEPOINT without_default;" + alter)
    adb.executesql("ROLLBACK TO SAVEPOINT without_default")
    adb.executesql(alter.replace("[] NOT NULL", "[] NOT NULL DEFAULT '{}'"))
    assert expected.items() <= columns().items()
    assert adb.executesql("SELECT tags, nums, ids, maybe_tags FROM array_migrated") == [([], [], "{}", None)]


def test_automatic_migration_adds_columns_to_a_table_with_rows(adb: TypeDAL):
    class ArrayAdded(TypedTable):
        name: str

    adb.define(ArrayAdded)
    ArrayAdded.insert(name="existing")
    adb.commit()

    class ArrayAdded(TypedTable):  # noqa: F811
        name: str
        tags = ArrayField(str)
        ids = ArrayField(uuid.UUID)
        maybe_tags = ArrayField(str, notnull=False)

    adb.define(ArrayAdded, redefine=True)

    row = ArrayAdded.first_or_fail()
    assert (row.tags, row.ids, row.maybe_tags) == ([], [], None)


def test_documented_migration_from_list_fields(adb: TypeDAL):
    text = (DOCS / "2_defining_tables.md").read_text(encoding="utf-8")
    section = text.split("#### Migrating from `list:string`", 1)[1]
    migration = re.search(r"```sql\n(.*?)```", section, re.DOTALL)[1]

    class Article(TypedTable):
        tags = ListStringField(default=[])
        scores = ListIntegerField(default=[])

    adb.define(Article)
    assert "DEFAULT '||'" in Article._sql()
    pipes = [["|"], ["|", "|"], ["|a", "b"], ["a|", "b"], ["a", "|b"], ["a", "||b"], ["|a|b|", "c||d"], ["a|b", "c"]]
    for value in ([], ["one"], TRICKY, [" b ", "x"], *pipes):
        Article.insert(tags=value, scores=[1])
    Article.insert(tags=["x"], scores=[])
    Article.insert(tags=["x"], scores=[1, -22, 333])
    # an empty string is not something pydal writes, but it does read it as []
    adb.executesql("INSERT INTO article(tags, scores) VALUES ('', '')")
    adb.executesql("ALTER TABLE article ALTER tags DROP NOT NULL")
    adb.executesql("INSERT INTO article(tags, scores) VALUES (NULL, '||')")
    before = [(row.id, row.tags, row.scores) for row in Article.orderby(Article.id).collect()]
    assert before[2][1] == TRICKY
    assert [tags for _, tags, _ in before[4:12]] == pipes

    adb.executesql(migration)

    class Article(TypedTable):  # noqa: F811
        tags = ArrayField(str)
        scores = ArrayField(int)

    adb.define(Article, redefine=True, migrate=False)
    assert [(row.id, row.tags, row.scores) for row in Article.orderby(Article.id).collect()] == before
    adb.executesql("INSERT INTO article DEFAULT VALUES")
    assert Article.orderby(~Article.id).first().tags == []
    assert "article_tags_idx" in str(adb.executesql("SELECT indexname FROM pg_indexes WHERE tablename = 'article'"))
