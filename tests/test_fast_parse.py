"""The row parser TypeDAL installs (typedal.parsing) returns exactly the same results as pydal's own `adapter.parse`."""

import datetime as dt
import decimal
import typing as t
from pathlib import Path

import pytest
from pydal import Field
from pydal.helpers.classes import SQLCustomType
from pydal.objects import LazySet, Row, Rows

from src.typedal import TypeDAL, TypedTable, relationship
from src.typedal import parsing
from src.typedal.fields import TextField
from src.typedal.parsing import fast_parse, install_parse
from src.typedal.pydal_compat import BaseAdapter, SQLAdapter, SQLite, SQLiteParser

from .compat_support import adapters, compat_uri, drop_all, for_type, make_db, parsers

__all__ = ["compat_uri"]


@pytest.fixture
def db(compat_uri: str, tmp_path: Path) -> t.Iterator[TypeDAL]:
    db = make_db(compat_uri, tmp_path, enable_typedal_caching=False)
    try:
        yield db
    finally:
        drop_all(db)


def describe(value: t.Any) -> t.Any:
    """Return the parsed value's exact type and contents in a form that can be compared."""
    if isinstance(value, Row):
        return ("Row", [(key, describe(item)) for key, item in value.__dict__.items()])
    if isinstance(value, LazySet):
        return ("LazySet", value.tablename, value.fieldname, value.id)
    if isinstance(value, (list, tuple)):
        return (type(value).__name__, [describe(item) for item in value])
    if isinstance(value, dict):
        return (type(value).__name__, [(key, describe(item)) for key, item in value.items()])
    if callable(value):
        return ("callable", type(value).__name__)
    return (type(value).__name__, repr(value), getattr(value, "_table", None))


def describe_rows(rows: Rows) -> t.Any:
    return (type(rows), rows.colnames, rows.compact, rows.fields, [describe(r) for r in rows.records])


def assert_same_parse(db: TypeDAL, rows: Rows, **options: t.Any) -> None:
    """Compare pydal's parse and the fast_parse per-column path on the same raw select rows."""
    adapter = db._adapter
    assert adapter.parse.__func__ is fast_parse  # installed on this adapter
    raw, fields, colnames = rows.response, rows.fields, rows.colnames
    if 0 < len(raw) < parsing._PLAN_MIN_ROWS:
        # pydal's loop handles small results. Repeat the rows to test the per-column path.
        raw = list(raw) * parsing._PLAN_MIN_ROWS
    expected = SQLAdapter.parse(adapter, raw, fields, colnames, **options)
    actual = fast_parse(adapter, raw, fields, colnames, **options)
    assert describe_rows(actual) == describe_rows(expected)
    assert actual.response is raw


def filter_out(value: t.Any) -> t.Any:
    return ("out", value)


def define_everything(db: TypeDAL) -> None:
    doubled = SQLCustomType(
        type="integer", native="integer", encoder=lambda x: int(x) // 2, decoder=lambda x: ("decoded", x)
    )

    db.define_table("owner", Field("name"))
    db.define_table(
        "thing",
        Field("name", "string"),
        Field("body", "text"),
        Field("amount", "integer"),
        Field("big", "bigint"),
        Field("ratio", "double"),
        Field("share", "float"),
        Field("price", "decimal(10,2)"),
        Field("flag", "boolean"),
        Field("day", "date"),
        Field("moment", "datetime"),
        Field("clock", "time"),
        Field("data", "json"),
        Field("tags", "list:string"),
        Field("numbers", "list:integer"),
        Field("owner", "reference owner"),
        Field("owners", "list:reference owner"),
        Field("payload", "blob"),
        Field("upload", "upload"),
        Field("secret", "password"),
        Field("custom", doubled),
        # neon's failure cases: filter_out receives NULL as None and other values after the field type's parser runs
        Field("out_ratio", "double", filter_out=filter_out),
        Field("out_flag", "boolean", filter_out=filter_out),
        Field("out_amount", "integer", filter_out=filter_out),
        Field("out_day", "date", filter_out=filter_out),
        Field("out_name", "string", filter_out=filter_out),
        Field("out_custom", doubled, filter_out=filter_out),
        Field.Virtual("name_and_amount", lambda row: f"{row.thing.name}:{row.thing.amount}"),
        Field.Method("times", lambda row, factor=2: (row.thing.amount or 0) * factor),
    )
    db.define_table("note", Field("thing", "reference thing"), Field("text"))

    first = db.owner.insert(name="first")
    second = db.owner.insert(name="second")
    db.owner.insert(name="third")
    full = db.thing.insert(
        name="full",
        body="lorem ipsum",
        amount=3,
        big=2**40,
        ratio=1.5,
        share=0.25,
        price=decimal.Decimal("12.34"),
        flag=True,
        day=dt.date(2024, 1, 2),
        moment=dt.datetime(2024, 1, 2, 3, 4, 5),
        clock=dt.time(6, 7, 8),
        data={"a": [1, 2, {"b": None}]},
        tags=["x", "y"],
        numbers=[1, 2, 3],
        owner=first,
        owners=[first, second],
        payload=b"\x00\x01binary",
        upload="thing.upload.abc.txt",
        secret="hunter2",  # noqa: S106
        custom=10,
        out_ratio=2.5,
        out_flag=True,
        out_amount=4,
        out_day=dt.date(2024, 5, 6),
        out_name="quiet",
        out_custom=8,
    )
    db.thing.insert(
        name="falsy", body="", amount=0, ratio=0.0, flag=False, tags=[], numbers=[], owners=[], custom=0,
        out_ratio=0.0, out_flag=False, out_amount=0, out_name="",
    )  # fmt: skip
    db.thing.insert(name=None)  # everything NULL
    db.note.insert(thing=full, text="one")
    db.note.insert(thing=full, text="two")
    db.commit()


def test_all_field_types(db: TypeDAL) -> None:
    define_everything(db)
    thing = db.thing
    assert_same_parse(db, db(thing).select())
    assert_same_parse(db, db(thing).select(), cacheable=True)
    assert_same_parse(db, db(thing).select(), blob_decode=False)
    assert_same_parse(db, db(db.owner).select())  # selecting from the referenced table produces lazy sets
    assert_same_parse(db, db(thing.id < 0).select())  # no rows
    rows = db(thing).select(orderby=thing.id)
    assert [r.out_ratio for r in rows] == [("out", 2.5), ("out", 0.0), ("out", None)]
    assert [r.out_flag for r in rows] == [("out", True), ("out", False), ("out", None)]
    assert [r.out_custom for r in rows] == [
        ("out", ("decoded", 4)),
        ("out", ("decoded", None)),
        ("out", ("decoded", None)),
    ]


def test_partial_and_joined_selects(db: TypeDAL) -> None:
    define_everything(db)
    thing, owner, note = db.thing, db.owner, db.note
    assert_same_parse(db, db(thing).select(thing.id, thing.name))
    assert_same_parse(db, db(thing).select(thing.name, thing.flag))  # without an id, the row has no record operators
    assert_same_parse(db, db(thing).select(thing.name, thing.name))  # the same column twice
    assert_same_parse(db, db(thing).select(thing.ALL, owner.ALL, left=owner.on(thing.owner == owner.id)))
    assert_same_parse(db, db(owner).select(owner.ALL, thing.ALL, left=thing.on(thing.owner == owner.id)))
    assert_same_parse(db, db(thing.id == note.thing).select(thing.name, note.text, orderby=note.id))
    aliased = owner.with_alias("boss")
    assert_same_parse(db, db(thing).select(thing.id, aliased.ALL, left=aliased.on(thing.owner == aliased.id)))
    assert_same_parse(db, db(aliased).select(aliased.id, aliased.name))


def test_expressions_use_pydal(db: TypeDAL) -> None:
    define_everything(db)
    thing = db.thing
    count = thing.id.count()
    assert_same_parse(db, db(thing).select(count))
    assert_same_parse(db, db(thing).select(thing.flag, count, groupby=thing.flag))
    assert_same_parse(db, db(thing).select(thing.ALL, thing.amount.with_alias("how_many")))
    assert_same_parse(db, db(thing).select(thing.name, thing.amount + 1))
    assert_same_parse(db, db(thing).select("id"))


def test_nested_select(db: TypeDAL) -> None:
    define_everything(db)
    thing = db.thing
    sub = db(thing.id > 0).nested_select(thing.id, thing.name).with_alias("sub")
    assert_same_parse(db, db(sub.id > 0).select(sub.id, sub.name))  # a 'nested_select' table has no _referenced_by
    assert_same_parse(db, db(thing.id == sub.id).select(sub.id, thing.name))


class StrCustomType(SQLCustomType, str):
    """An SQLCustomType that is also a str. Its decoder still runs, as in pydal."""

    def __new__(cls, **_kwargs: t.Any) -> "StrCustomType":
        return str.__new__(cls, "string")

    def __init__(self, **kwargs: t.Any) -> None:
        SQLCustomType.__init__(self, **kwargs)


def test_custom_type_that_is_a_str(db: TypeDAL) -> None:
    shouting = StrCustomType(type="string", native="TEXT", decoder=lambda value: value.upper() if value else "<null>")
    db.define_table("loud", Field("word", shouting))
    for word in ("abc", None, "xyz"):
        db.loud.insert(word=word)
    rows = db(db.loud).select(orderby=db.loud.id)
    assert [r.word for r in rows] == ["ABC", "<null>", "XYZ"]
    assert_same_parse(db, rows)


def test_renamed_primary_key(db: TypeDAL) -> None:
    db.define_table("keyed", Field("ident", "id"), Field("name"))
    for name in "abc":
        db.keyed.insert(name=name)
    rows = db(db.keyed).select()
    assert_same_parse(db, rows)
    assert [r.id for r in rows] == [r.ident for r in rows]  # pydal's backward-compatible alias


def test_old_style_virtualfields(db: TypeDAL) -> None:
    define_everything(db)

    class Extra:
        def shout(self) -> str:
            return (self.owner.name or "").upper()  # type: ignore[attr-defined]

    db.owner.virtualfields.append(Extra())
    rows = db(db.owner).select()
    assert rows.first().shout == "FIRST"
    assert_same_parse(db, rows)
    assert_same_parse(db, db(db.owner).select(db.owner.id))  # too few fields for the virtual field


def test_exception_groups_from_virtual_fields_propagate(db: TypeDAL) -> None:
    """
    Pydal skips a virtual field only for a plain AttributeError or KeyError.

    An exception group containing either error propagates.
    """

    def raise_group(_row: t.Any) -> t.Any:
        raise ExceptionGroup("virtual", [KeyError("x")])

    db.define_table("item", Field("name"), Field.Virtual("broken", raise_group))
    for name in "abc":
        db.item.insert(name=name)
    with pytest.raises(ExceptionGroup):
        db(db.item).select()

    class Extra:
        def broken(self) -> t.Any:
            raise ExceptionGroup("old style", [AttributeError("x")])

    def missing(_f: t.Any, _row: t.Any) -> t.Any:
        raise KeyError("missing")

    def grouped(_f: t.Any, _row: t.Any) -> t.Any:
        raise ExceptionGroup("method", [KeyError("x")])

    db.define_table("methods", Field("name"), Field.Method("skipped", lambda _row: 1, handler=missing))
    for name in "abc":
        db.methods.insert(name=name)
    assert_same_parse(db, db(db.methods).select())
    assert "skipped" not in db(db.methods).select().first()  # a plain KeyError skips the virtual method, as in pydal
    db.methods._virtual_methods[0].handler = grouped
    with pytest.raises(ExceptionGroup):
        db(db.methods).select()

    db.define_table("other", Field("name"))
    db.other.virtualfields.append(Extra())
    for name in "abc":
        db.other.insert(name=name)
    with pytest.raises(ExceptionGroup):
        db(db.other).select()


def test_lazy_tables(compat_uri: str, tmp_path: Path) -> None:
    db = make_db(compat_uri, tmp_path, enable_typedal_caching=False, lazy_tables=True)
    try:
        define_everything(db)
        assert_same_parse(db, db(db.thing).select())
    finally:
        drop_all(db)


def test_typed_tables_and_relationships(db: TypeDAL) -> None:
    @db.define
    class Writer(TypedTable):
        name: str
        books = relationship(list["Book"], condition=lambda writer, book: writer.id == book.writer, join="left")

    @db.define
    class Book(TypedTable):
        title: str
        body = TextField()
        pages: int
        rating: float
        published: bool
        released: dt.datetime
        writer: Writer

    writer = Writer.insert(name="w")
    for index in range(5):
        Book.insert(
            title=f"book {index}",
            body="text",
            pages=index,
            rating=index / 2,
            published=index % 2 == 0,
            released=dt.datetime(2024, 1, 1) + dt.timedelta(days=index),
            writer=writer,
        )

    assert_same_parse(db, Book.select().execute())
    assert_same_parse(db, Book.select(Book.id, Book.title).execute())
    assert_same_parse(db, Book.join("writer").execute())
    assert_same_parse(db, Writer.join("books").execute())
    assert [book.writer.name for book in Book.join("writer").collect()] == ["w"] * 5
    assert [len(w.books) for w in Writer.join("books").collect()] == [5]


def test_executesql_with_fields_and_colnames(db: TypeDAL) -> None:
    define_everything(db)
    thing = db.thing
    sql = 'SELECT "id", "name", "amount" FROM "thing" ORDER BY "id";'
    by_fields = db.executesql(sql, fields=[thing.id, thing.name, thing.amount])
    assert [row.name for row in by_fields] == ["full", "falsy", None]
    assert by_fields[0].amount == 3
    raw, fields, colnames = (
        db.executesql(sql),
        [thing.id, thing.name, thing.amount],
        ["thing.id", "thing.name", "thing.amount"],
    )
    expected = SQLAdapter.parse(db._adapter, raw, fields, colnames)
    assert describe_rows(fast_parse(db._adapter, raw, fields, colnames)) == describe_rows(expected)
    by_colnames = db.executesql('SELECT "id", "name" FROM "thing" ORDER BY "id";', colnames=["thing.id", "thing.name"])
    assert [row["thing.name"] for row in by_colnames] == ["full", "falsy", None]


def test_iterators_and_iterselect(db: TypeDAL) -> None:
    define_everything(db)
    thing = db.thing
    assert [row.name for row in db(thing).iterselect(thing.id, thing.name, orderby=thing.id)] == ["full", "falsy", None]
    rows = db(thing).select(thing.id, thing.name)
    fields, colnames = rows.fields, rows.colnames
    actual = fast_parse(db._adapter, iter(rows.response), fields, colnames)
    expected = SQLAdapter.parse(db._adapter, iter(rows.response), fields, colnames)
    assert [describe(r) for r in actual.records] == [describe(r) for r in expected.records]


def test_values_of_unusual_types(db: TypeDAL) -> None:
    """Values that aren't of the driver's usual types go through pydal's parse_value, as before."""
    define_everything(db)
    thing = db.thing

    class Text(str):
        def decode(self, _codec: str) -> str:
            return f"decoded:{self}"

    fields = [thing.id, thing.name, thing.amount]
    colnames = [str(f) for f in fields]
    raw = [(1, Text("x"), 1.5), (2, Text("y"), "7"), (3, "z", True)]
    assert describe_rows(fast_parse(db._adapter, raw, fields, colnames)) == (
        describe_rows(SQLAdapter.parse(db._adapter, raw, fields, colnames))
    )


def test_custom_parser_types(db: TypeDAL) -> None:
    """A field type without a registered parser, or with one added on this adapter's parser, parses as in pydal."""
    db.define_table("odd", Field("color", "string"), Field("mood", "string"))
    db.odd.color._itype = "unregistered"
    db.odd.mood._itype = "mood"
    db._adapter.parser.registered["mood"] = lambda value, field_type: f"{field_type}:{value}"
    try:
        for color in "rgb":
            db.odd.insert(color=color, mood="ok")
        rows = db(db.odd).select()
        assert_same_parse(db, rows)
        assert [r.mood for r in rows] == ["string:ok"] * 3
        assert "unregistered" in db._adapter.parser.registered  # pydal's defaultdict lookup still happened
    finally:
        db._adapter.parser.registered.pop("mood", None)
        db._adapter.parser.registered.pop("unregistered", None)


class CountingRow(Row):
    made = 0

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        CountingRow.made += 1
        super().__init__(*args, **kwargs)


class CountingRowDAL(TypeDAL):
    Row = CountingRow


def test_custom_row_class_keeps_pydals_loop(tmp_path: Path) -> None:
    db = make_db(f"sqlite://{tmp_path / 'rows.db'}", tmp_path, cls=CountingRowDAL, enable_typedal_caching=False)
    try:
        db.define_table("item", Field("name"))
        for name in "abc":
            db.item.insert(name=name)
        rows = db(db.item).select()
        CountingRow.made = 0
        SQLAdapter.parse(db._adapter, rows.response, rows.fields, rows.colnames)
        expected = CountingRow.made
        CountingRow.made = 0
        db._adapter.parse(rows.response, rows.fields, rows.colnames)
        assert CountingRow.made == expected
    finally:
        db.close()


class UpperParser(SQLiteParser):
    """Converts every value itself."""

    def parse(self, value: t.Any, field_itype: t.Any, field_type: t.Any) -> t.Any:
        if field_type == "integer":
            return -value
        return value.upper() if field_type == "string" else super().parse(value, field_itype, field_type)


class UpperStringParser(SQLiteParser):
    """Adds a parser for one type."""

    @for_type("string")
    def _string(self, value: str) -> str:
        return value.upper()


class UpperValueAdapter(SQLite):
    def parse_value(self, value: t.Any, field_itype: t.Any, field_type: t.Any, blob_decode: bool = True) -> t.Any:
        value = super().parse_value(value, field_itype, field_type, blob_decode)
        return value.upper() if field_type == "string" else value


class UpperRowAdapter(SQLite):
    def _parse(self, row: t.Any, *args: t.Any) -> t.Any:
        return super()._parse([value.upper() if isinstance(value, str) else value for value in row], *args)


class UpperRowsAdapter(SQLite):
    def parse(self, rows: t.Any, *args: t.Any, **kwargs: t.Any) -> t.Any:
        upper = [[value.upper() if isinstance(value, str) else value for value in row] for row in rows]
        return super().parse(upper, *args, **kwargs)


def test_a_parser_that_converts_every_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(parsers._registry_, SQLite, UpperParser)
    db = make_db(f"sqlite://{tmp_path / 'parser.db'}", tmp_path, enable_typedal_caching=False)
    db.define_table("item", Field("name"), Field("amount", "integer"))
    for amount, name in enumerate("abcd"):
        db.item.insert(name=name, amount=amount)
    assert [(row.name, row.amount) for row in db(db.item).select()] == [("A", 0), ("B", -1), ("C", -2), ("D", -3)]
    db.close()


@pytest.mark.parametrize(
    ("registry", "key", "custom"),
    [
        (parsers, SQLite, UpperStringParser),
        (adapters, "sqlite", UpperValueAdapter),
        (adapters, "sqlite", UpperRowAdapter),
        (adapters, "sqlite", UpperRowsAdapter),
    ],
)
def test_custom_parsers_and_adapters_are_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry: t.Any, key: t.Any, custom: t.Any
) -> None:
    monkeypatch.setitem(registry._registry_, key, custom)
    db = make_db(f"sqlite://{tmp_path / 'custom.db'}", tmp_path, enable_typedal_caching=False)
    db.define_table("item", Field("name"))
    for name in "abcd":
        db.item.insert(name=name)
    assert [row.name for row in db(db.item).select()] == ["A", "B", "C", "D"]
    assert [row.name for row in db(db.item.id == 1).select()] == ["A"]
    db.close()


class OwnSetup(SQLite):
    """Prepares its own methods when it is made."""

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        super().__init__(*args, **kwargs)
        parse_value = self.parse_value
        self.parse_value = lambda value, itype, *a: -value if itype == "integer" else parse_value(value, itype, *a)


class DelegatingParser:
    """Not a pydal Parser, but forwards to one."""

    def __init__(self, adapter: t.Any) -> None:
        self.inner = SQLiteParser(adapter)

    def parse(self, value: t.Any, field_itype: t.Any, field_type: t.Any) -> t.Any:
        value = self.inner.parse(value, field_itype, field_type)
        return -value if field_type == "integer" else value


@pytest.mark.parametrize(
    ("registry", "key", "custom"), [(adapters, "sqlite", OwnSetup), (parsers, SQLite, DelegatingParser)]
)
def test_customisations_without_overridden_methods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry: t.Any, key: t.Any, custom: t.Any
) -> None:
    monkeypatch.setitem(registry._registry_, key, custom)
    db = make_db(f"sqlite://{tmp_path / 'setup.db'}", tmp_path, enable_typedal_caching=False)
    db.define_table("item", Field("amount", "integer"))
    for amount in range(4):
        db.item.insert(amount=amount)
    assert [row.amount for row in db(db.item).select()] == [0, -1, -2, -3]
    db.close()


def test_only_sql_adapters_get_the_parser() -> None:
    adapter = object.__new__(BaseAdapter)
    install_parse(adapter)
    assert adapter.parse.__func__ is BaseAdapter.parse
