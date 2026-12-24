"""The performance work accidentally changed these behaviours. Each must match 6.1."""

import datetime as dt
import decimal
import json
import pickle
import typing as t
from collections import OrderedDict
from pathlib import Path

import pytest
from pydal import Field
from pydal.objects import Row, Rows

from src.typedal import TypedField, TypedTable, _hydration, parsing, relationship
from src.typedal.bulk_insert import _row_renderer
from src.typedal.caching import clear_cache
from src.typedal.mixins import PydanticMixin, dump_pydantic
from src.typedal.rows import TypedRows
from src.typedal.serializers import as_json
from src.typedal.set_types import ids_query
from src.typedal.tables import row_as_dict

from .compat_support import compat_uri, drop_all, make_db

__all__ = ["compat_uri"]


class RegAuthor(TypedTable):
    name: str
    posts = relationship(list["RegPost"], lambda author, post: post.author == author.id, join="left")


class RegPost(TypedTable):
    title: str
    author: RegAuthor


class RegOwnRows(TypedTable):
    """A model that handles `_rows` itself."""

    name: str

    @property
    def _rows(self) -> t.Any:
        return self.__dict__["own_rows"]

    @_rows.setter
    def _rows(self, value: t.Any) -> None:
        self.__dict__["own_rows"] = ("set", value)


class RegTenant(TypedTable):
    name: str
    request_tenant: int | None


class RegSecret(TypedTable, PydanticMixin):
    name: str
    secret = TypedField(str, readable=False)


@pytest.fixture
def db(compat_uri: str, tmp_path: Path) -> t.Iterator[t.Any]:
    db = make_db(compat_uri, tmp_path)
    for model in (RegAuthor, RegPost, RegOwnRows, RegSecret):
        db.define(model)
    for name in ("a", "b"):
        author = RegAuthor.insert(name=name)
        for index in range(3):
            RegPost.insert(title=f"{name}{index}", author=author)
    db.commit()
    yield db
    drop_all(db)


@pytest.fixture
def statements(db: t.Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []
    execute = type(db._adapter).execute
    monkeypatch.setattr(type(db._adapter), "execute", lambda self, *a, **k: sent.append(a[0]) or execute(self, *a, **k))
    return sent


def test_a_reference_to_an_undefined_table_can_be_selected(db: t.Any) -> None:
    db.executesql("CREATE TABLE reg_orphan (id INTEGER PRIMARY KEY, name VARCHAR(50), other INTEGER)")
    try:
        db.define_table("reg_orphan", Field("name"), Field("other", "reference nothere"), migrate=False)
        for index in range(4):
            db.executesql(f"INSERT INTO reg_orphan (id, name) VALUES ({index + 1}, 'n{index}')")
        assert [row.other for row in db(db.reg_orphan.id > 0).select()] == [None] * 4
    finally:
        db.executesql("DROP TABLE reg_orphan")
        db.tables.remove("reg_orphan")


def test_typed_rows_with_their_own_init(db: t.Any) -> None:
    class OwnRows(TypedRows):  # type: ignore[type-arg]
        def __init__(self, rows, model, records=None, metadata=None, raw=None) -> None:  # noqa: ANN001
            super().__init__(rows, model, records, metadata, raw)

    for builder in (RegPost.where(RegPost.id > 0), RegAuthor.join("posts")):
        assert type(builder.collect(_to=OwnRows)) is OwnRows


def test_joined_relationships_stay_out_of_the_row(db: t.Any) -> None:
    author = RegAuthor.join("posts").first()
    assert len(author.posts) == 3
    assert list(author._row.as_dict()) == ["id", "name"]
    assert list(author.as_dict()) == ["id", "name", "posts"]


def test_a_model_with_its_own_rows_property(db: t.Any) -> None:
    RegOwnRows.insert(name="x")
    assert RegOwnRows.where(RegOwnRows.id > 0).collect().first()._rows == ("set", ())


def test_model_dump_follows_readable(db: t.Any) -> None:
    instance = RegSecret.insert(name="x", secret="s")
    field = RegSecret._table.secret
    assert "secret" not in instance.model_dump()
    field.readable = True
    try:
        assert instance.model_dump()["secret"] == "s"
    finally:
        field.readable = False
    assert "secret" not in instance.model_dump()


def test_a_customised_encoder_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    assert as_json.encode(decimal.Decimal("1.5")) == json.dumps("1.5")
    monkeypatch.setattr(as_json.SerializedJson, "_default", lambda self, value: "own")
    assert as_json.encode(decimal.Decimal("1.5")) == json.dumps("own")


def test_cached_joins_keep_their_conditions_apart(db: t.Any) -> None:
    def titles(condition: t.Any) -> list[str]:
        builder = RegAuthor.join("posts", condition_and=condition) if condition else RegAuthor.join("posts")
        return sorted(post.title for author in builder.cache().collect() for post in author.posts)

    everything = ["a0", "a1", "a2", "b0", "b1", "b2"]
    for _ in range(2):  # cache results, then read them back
        assert titles(None) == everything
        assert titles(lambda author, post: post.title == "a1") == ["a1"]
        assert titles(lambda author, post: post.title == "b2") == ["b2"]
    assert RegAuthor.join("posts").cache().collect().metadata["cache"]["status"] == "cached"


def test_the_cache_key_is_the_same_in_every_process(db: t.Any) -> None:
    builder = RegAuthor.join("posts")
    key = builder._cache_key_joins()
    assert len(key) == 1 and "<posts>" in key[0]
    assert not any(char.isdigit() for char in key[0])  # the alias ends in a hash that differs per process


def test_exists_stops_at_the_first_match(db: t.Any, statements: list[str]) -> None:
    assert RegPost.where(RegPost.title.startswith("a")).exists() is True
    assert RegPost.where(RegPost.title == "nope").exists() is False
    assert len(statements) == 2 and all("COUNT" not in sql and "LIMIT 1" in sql for sql in statements)

    # a filter on a left-joined table still needs a count
    assert RegAuthor.join("posts").where(lambda _, posts: posts.title == "a1").exists() is True
    assert RegAuthor.join("posts").where(lambda _, posts: posts.title == "x").exists() is False
    assert "COUNT" in statements[-1]
    assert RegAuthor.join("posts", method="inner").exists() is True


def test_column_gives_what_pydal_does(db: t.Any) -> None:
    for field in (RegPost.title, RegPost.author, RegPost.id, RegPost.id + 1, RegPost.id.count()):
        builder = RegPost.where(RegPost.id > 0)
        expected = builder.select(field).execute().column(field)
        assert builder.column(field) == expected
        assert list(map(type, builder.column(field))) == list(map(type, expected))


@pytest.mark.parametrize(
    "value",
    [None, "s", 1, 1.5, True, [1], {"a": 1}, decimal.Decimal("1.5"), dt.date(2026, 1, 1), dt.datetime(2026, 1, 1),
     dt.time(1), b"bytes", {1}, Row(a=1)],
    ids=repr,
)  # fmt: skip
def test_row_as_dict_is_pydals(value: t.Any) -> None:
    row = Row(id=1, value=value)
    assert row_as_dict(row) == row.as_dict()
    assert list(map(type, row_as_dict(row).values())) == list(map(type, row.as_dict().values()))


def test_row_as_dict_on_selected_rows(db: t.Any) -> None:
    rows: Rows = db(db.reg_post).select()
    for row in (*rows, Row(_extra={"a": 1})):
        assert row_as_dict(row) == row.as_dict()


@pytest.mark.parametrize("methods", [("left", "inner"), ("inner", "left")])
def test_cached_joins_keep_inner_and_left_apart(db: t.Any, methods: tuple[t.Any, t.Any]) -> None:
    RegAuthor.insert(name="without posts")
    expected = {"left": 3, "inner": 2}
    for method in (*methods, *methods):
        assert len(RegAuthor.join("posts", method=method).cache().collect()) == expected[method]


def assert_cached_apart(first: t.Callable[[], t.Any], second: t.Callable[[], t.Any]) -> None:
    """
    Check both call orders. Each call must match its uncached result when storing it and when loading it from the cache.
    """
    expected = [first(), second()]
    assert expected[0] != expected[1]
    db = RegPost._db
    for order in ((0, 1), (1, 0)):
        clear_cache(db)
        for index in order * 2:
            assert (first, second)[index](cached=True) == expected[index]


def with_filter(table: t.Any, condition: t.Any, get: t.Callable[[bool], t.Any]) -> t.Callable[..., t.Any]:
    def run(cached: bool = False) -> t.Any:
        table._common_filter = condition
        try:
            return get(cached)
        finally:
            table._common_filter = None

    return run


def titles(builder: t.Any, cached: bool) -> list[str]:
    return [post.title for post in (builder.cache() if cached else builder).collect()]


def test_cached_queries_keep_common_filters_apart(db: t.Any) -> None:
    table = db.reg_post

    def all_titles(cached: bool) -> list[str]:
        return titles(RegPost.where(RegPost.id > 0).orderby(RegPost.id), cached)

    assert_cached_apart(
        with_filter(table, lambda _: table.id <= 2, all_titles), with_filter(table, lambda _: table.id > 2, all_titles)
    )


def test_cached_queries_can_ignore_common_filters(db: t.Any) -> None:
    table = db.reg_post

    def get(ignore: bool) -> t.Callable[[bool], t.Any]:
        def run(cached: bool) -> t.Any:
            query = table.id > 0
            query.ignore_common_filters = ignore
            return titles(RegPost.where(query), cached)

        return run

    only_two = lambda _: table.id <= 2  # noqa: E731
    # where() combines the new query with the builder's existing query. Replace the existing query to drop its filters.
    assert_cached_apart(with_filter(table, only_two, get(False)), with_filter(table, None, get(False)))

    builder = RegPost.where(table.id > 0)
    filtered = with_filter(table, only_two, lambda _: builder._cache_key_query())
    before = filtered()
    builder.query.ignore_common_filters = True
    assert "<= 2" in before and "<= 2" not in filtered()


def test_cached_cross_joins_have_their_own_entry(db: t.Any) -> None:
    plain = RegPost.where(RegPost.id > 0)
    assert plain.cross_join(RegAuthor)._cache_key_query() != plain._cache_key_query()


def test_cached_queries_keep_tenants_apart(db: t.Any) -> None:
    db.define(RegTenant)
    for tenant in (1, 2):
        db.reg_tenant.request_tenant.default = tenant
        RegTenant.insert(name=f"of {tenant}", request_tenant=tenant)

    def names_for(tenant: int) -> t.Callable[..., t.Any]:
        def run(cached: bool = False) -> t.Any:
            db.reg_tenant.request_tenant.default = tenant
            builder = RegTenant.where(RegTenant.id > 0)
            return [row.name for row in (builder.cache() if cached else builder).collect()]

        return run

    assert names_for(1)() == ["of 1"]
    assert_cached_apart(names_for(1), names_for(2))


def test_cached_queries_keep_the_order_of_orderby(db: t.Any) -> None:
    def ordered(*fields: t.Any) -> t.Callable[..., t.Any]:
        return lambda cached=False: titles(RegPost.where(RegPost.id > 0).orderby(*fields), cached)

    def listed(*fields: t.Any) -> t.Callable[..., t.Any]:
        return lambda cached=False: titles(RegPost.select(orderby=list(fields)), cached)

    for by in (ordered, listed):
        assert_cached_apart(by(~RegPost.author, RegPost.id), by(RegPost.id, ~RegPost.author))


def test_cached_joins_through_a_random_alias(db: t.Any) -> None:
    def key(minimum: int) -> list[str]:
        other = relationship(
            list["RegPost"],
            on=lambda author, post: [
                (middle := RegPost.unique_alias()).on((middle.author == author.id) & (middle.id > minimum)),
                post.on(post.id == middle.id),
            ],
        )
        RegAuthor._relationships["others"] = other
        try:
            return RegAuthor.join("others")._cache_key_joins()
        finally:
            del RegAuthor._relationships["others"]

    assert key(1) == key(1)
    assert key(1) != key(2)


@pytest.mark.parametrize(
    "raw",
    ["2026-01-02 03:04:05", "2024-01-01 12:34:56.000511", "2026-01-02T03:04:05.5", "2026-01-02 03:04:05,5", "2026-01-02 03:04:05.1234567",
     "2026-W01-1 03:04:05", "20260102 03:04:05.12", "2026-13-02 03:04:05", "2026-01-02 03:04:05+02:00",
     "2026-01-02"],
)  # fmt: skip
def test_datetime_strings_parse_as_in_pydal(db: t.Any, raw: str) -> None:
    def outcome(parse: t.Callable[[], t.Any]) -> t.Any:
        try:
            return parse()
        except Exception as e:  # noqa: BLE001
            return type(e), str(e)

    adapter = db._adapter
    _, convert = parsing._conversion(adapter, "datetime", "datetime")
    if convert is None:
        pytest.skip("this driver gives datetimes, not strings")
    assert outcome(lambda: convert(raw)) == outcome(lambda: adapter.parse_value(raw, "datetime", "datetime"))


class RegNoisy(TypedTable):
    """The model's own __setattr__ requires the regular hydration path."""

    name: str
    author: RegAuthor

    def __setattr__(self, key: str, value: t.Any) -> None:
        super().__setattr__(key, value)


def test_joins_with_a_customised_model(db: t.Any) -> None:
    db.define(RegNoisy)
    RegNoisy.insert(name="n", author=1)
    joined = RegNoisy.join("author").first()
    assert joined.author.name == "a" and joined._with == ["author"]

    RegAuthor._relationships["noisy"] = relationship(
        list["RegNoisy"], lambda author, noisy: noisy.author == author.id, join="left"
    )
    try:
        assert [noisy.name for noisy in RegAuthor.where(name="a").join("noisy").first().noisy] == ["n"]
    finally:
        del RegAuthor._relationships["noisy"]
    # unpickling RegNoisy also restores its instance methods through its own __setattr__
    assert pickle.loads(pickle.dumps(RegNoisy(1))).as_dict()["name"] == "n"  # noqa: S301


def test_joined_rows_with_extra_columns(db: t.Any) -> None:
    rows = RegPost.join("author").select(RegPost.ALL, RegAuthor.ALL, RegPost.id + 1).collect()
    assert len(rows) == 6 and rows.first().author.name == "a"


def test_as_dict_options_reach_pydal(db: t.Any) -> None:
    post = RegPost(1)
    assert post.as_dict(datetime_to_str=True) == post.as_dict()


@pytest.mark.parametrize(
    "row", [{"id": 1}, Row(only={"id": 1}), Row(id=None), Row(id=1, keys="x")], ids=["dict", "nested", "no id", "keys"]
)
def test_rows_the_fast_path_leaves_alone(row: t.Any) -> None:
    assert _hydration.unwrap_plain_row(row) is None


class OddDict(dict):  # type: ignore[type-arg]
    pass


def test_row_storage_of_another_type_is_left_alone() -> None:
    odd = Row(id=1)
    odd.__dict__ = OddDict(id=1)
    assert _hydration.unwrap_plain_row(odd) is None
    assert _hydration.unwrap_plain_row(Row(table=odd)) is None


def test_a_dialect_whose_false_looks_true_uses_pydals_parser(db: t.Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(db._adapter.dialect), "false", property(lambda self: "T0"))
    fallback = object()
    assert parsing._boolean_converter(db._adapter, t.cast(t.Any, fallback)) is fallback


def test_a_replaced_integer_parser_is_used_for_bigint(db: t.Any) -> None:
    registry = db._adapter.parser.registered
    original = registry["integer"]
    registry["integer"] = lambda value, field_type=None: "own"
    try:
        unchanged, _ = parsing._conversion(db._adapter, "bigint", "bigint")
        assert int not in unchanged
    finally:
        registry["integer"] = original


def test_no_ids_match_nothing(db: t.Any) -> None:
    assert db(ids_query(db.reg_post, [])).count() == 0


def test_no_composite_keys_match_nothing(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'keyed.db'}", tmp_path, enable_typedal_caching=False)
    try:
        keyed = db.define_table("reg_keyed", Field("a", "integer"), Field("b", "integer"), primarykey=["a", "b"])
        keyed.insert(a=1, b=2)
        assert db(ids_query(keyed, [])).count() == 0
    finally:
        db.close()


def test_a_custom_expand_renders_every_value(db: t.Any, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, table = db._adapter, db.reg_post
    values = [(table.title, "x"), (table.author, 1)]
    stock = _row_renderer(adapter)(values)
    seen: list[t.Any] = []
    expand = adapter.expand
    monkeypatch.setattr(adapter, "expand", lambda value, field_type=None: seen.append(value) or expand(value, field_type))
    assert _row_renderer(adapter)(values) == stock == "('x',1)"
    assert seen == ["x", 1]


def test_encode_with_an_encoder_class() -> None:
    assert as_json.encode({1}, cls=as_json.SerializedJson) == "[1]"
    assert as_json.encode({1}, default=lambda _: "mine") == '"mine"'


def test_dump_pydantic_with_collection_subclasses() -> None:
    assert dump_pydantic(OrderedDict(a=OrderedDict(b=1))) == {"a": {"b": 1}}
    assert dump_pydantic(frozenset({1})) == frozenset({1})
    assert dump_pydantic(ListSubclass([1, OrderedDict(b=1)])) == [1, {"b": 1}]


class ListSubclass(list):  # type: ignore[type-arg]
    pass


def test_booleans_are_read_as_pydal_does(db: t.Any) -> None:
    adapter = db._adapter
    convert = parsing._boolean_converter(adapter, lambda value: adapter.parse_value(value, "boolean", "boolean"))
    for value in (adapter.dialect.true, adapter.dialect.false, "T", "f", "true", 1, 0):
        assert convert(value) == adapter.parse_value(value, "boolean", "boolean")


def test_a_reference_to_a_column_keeps_the_raw_value(db: t.Any) -> None:
    unchanged, _ = parsing._conversion(db._adapter, "reference reg_post.title", "reference")
    assert str in unchanged and int in unchanged


def test_joining_a_plain_pydal_table(db: t.Any) -> None:
    db.define_table("reg_plain", Field("note"), Field("post", "integer"))
    db.reg_plain.insert(note="hi", post=1)
    RegPost._relationships["plain"] = relationship("reg_plain", lambda post, plain: plain.post == post.id, join="left")
    try:
        posts = RegPost.where(RegPost.id <= 2).join("plain").collect()
        assert [post.plain and post.plain.note for post in posts] == ["hi", None]
    finally:
        del RegPost._relationships["plain"]


def test_a_joined_row_without_plain_storage(db: t.Any) -> None:
    odd = Row(id=1, _extra={})
    assert _hydration._hydrate_maybe_stock(RegPost, odd, is_stock=True).id == 1


def test_a_first_row_that_cannot_be_rendered_inserts_nothing(db: t.Any) -> None:
    before = RegPost.count()
    with pytest.raises(ValueError, match="invalid literal"):
        RegPost.bulk_insert([{"title": "x", "author": "not a number"}, {"title": "y", "author": 1}])
    db.rollback()
    assert RegPost.count() == before


# --- found by the second reviewer ------------------------------------------------------------------------------------


def test_bulk_insert_returns_rows_of_the_own_tenant_only(db: t.Any) -> None:
    db.define(RegTenant)
    db.reg_tenant.request_tenant.default = 1
    rows = [{"name": "a", "request_tenant": 2}, {"name": "b", "request_tenant": 1}]
    assert [row.name for row in RegTenant.bulk_insert(rows)] == ["b"]


@pytest.mark.parametrize("target", ["adapter", "representer"])
def test_bulk_insert_uses_a_custom_represent(db: t.Any, monkeypatch: pytest.MonkeyPatch, target: str) -> None:
    owner = db._adapter if target == "adapter" else db._adapter.representer
    represent = owner.represent
    monkeypatch.setattr(owner, "represent", lambda value, kind: represent(f"X_{value}" if value == "a" else value, kind))
    assert [post.title for post in RegPost.bulk_insert([{"title": "a", "author": 1}] * 2)] == ["X_a", "X_a"]


def test_a_field_made_readable_is_checked_for_pydantic(db: t.Any) -> None:
    @db.define()
    class RegUnfit(TypedTable, PydanticMixin):
        name: str
        author = TypedField(RegAuthor, readable=False)  # RegAuthor has no PydanticMixin

    author = RegUnfit._table.author
    assert list(RegUnfit._pydantic_fields()) == ["id", "name"]
    author.readable = True
    for _ in range(2):
        with pytest.raises(ValueError, match="not Pydantic-compatible"):
            RegUnfit._pydantic_fields()
    author.readable = False
    assert list(RegUnfit._pydantic_fields()) == ["id", "name"]


def test_pydantic_fields_are_collected_again_after_a_define(db: t.Any) -> None:
    before = RegSecret._pydantic_fields_cached()
    assert RegSecret._pydantic_fields_cached() is before

    @db.define()
    class RegLater(TypedTable):
        name: str

    assert RegSecret._pydantic_fields_cached() is not before


def test_a_model_with_its_own_setitem_sees_relationships(db: t.Any) -> None:
    seen: list[str] = []

    @db.define()
    class RegSetItem(TypedTable):
        author: RegAuthor

        def __setitem__(self, key: str, value: t.Any) -> None:
            seen.append(key)
            super().__setitem__(key, value)

    RegSetItem.insert(author=1)
    assert RegSetItem.join("author").first().author.name == "a"
    assert "author" in seen


@pytest.mark.parametrize("model", [TypedTable, RegPost])
def test_hooks_replaced_later_are_used(db: t.Any, monkeypatch: pytest.MonkeyPatch, model: t.Any) -> None:
    assert len(RegPost.collect()) == 6  # the first collection determines the model's hydration path
    seen: list[str] = []
    setup = TypedTable._setup_instance_methods
    monkeypatch.setattr(model, "_setup_instance_methods", lambda self: seen.append("setup") or setup(self))
    RegPost.where(RegPost.id <= 3).collect()
    assert len(seen) == 3
    monkeypatch.undo()

    monkeypatch.setattr(model, "from_row", lambda row: "replaced", raising=False)
    assert RegPost.first() == "replaced"
