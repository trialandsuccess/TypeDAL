"""
Values are escaped, cached results belong to one context, and permissions, tenants and common filters apply everywhere.
"""

import io
import typing as t
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydal import Field
from pydal.objects import Row
from pydantic import TypeAdapter
from testcontainers.community.mysql import MySqlContainer

from src.typedal import TypeDAL, TypedField, TypedTable, relationship
from src.typedal.caching import _memoize_key
from src.typedal.fields import JSONField
from src.typedal.mixins import Mixin, PydanticMixin

# --- values in orderby() ---


class OrderAuthor(TypedTable):
    name: str
    posts = relationship(list["OrderPost"], lambda author, post: author.id == post.author, join="left")


class OrderPost(TypedTable):
    author: OrderAuthor
    title: str


@pytest.fixture
def blog(dal_sql: TypeDAL) -> Iterator[None]:
    dal_sql.define(OrderAuthor)
    dal_sql.define(OrderPost)
    for name in ("ann", "bob", "it's"):
        author = OrderAuthor.insert(name=name)
        OrderPost.insert(author=author, title=f"{name} 1")
        OrderPost.insert(author=author, title=f"{name} 2")

    yield
    # the Postgres container is shared with other tests
    dal_sql.rollback()
    OrderPost.drop()
    OrderAuthor.drop()
    dal_sql.commit()


@pytest.mark.parametrize("method", ["inner", "left"])
@pytest.mark.parametrize(
    ("value", "first"),
    [("bob", "bob"), ("it's", "it's"), ("no_such_column", "ann"), ("a 'quoted' word", "ann")],
)
def test_orderby_values_are_not_sql(blog: None, method: t.Any, value: str, first: str) -> None:
    def exact_match_first(table: t.Any) -> t.Any:
        return (table.name == value).case(0, 1)

    # filtering on the joined table makes the left join part of the id subquery too
    builder = OrderAuthor.join("posts", method=method).where(lambda _, posts: posts.title != "")
    builder = builder.orderby(exact_match_first(OrderAuthor), OrderAuthor.name)
    expected = [row.name for row in builder.collect()]
    assert expected[0] == first

    assert [row.name for row in builder.paginate(limit=2)] == expected[:2]
    assert [row.name for row in builder.paginate(limit=2, page=2)] == expected[2:]
    assert builder.first().name == first
    assert [row.name for chunk in builder.chunk(1) for row in chunk] == expected


def test_orderby_values_stay_in_the_order_by(blog: None) -> None:
    for ordering in (~(OrderAuthor.name == "SOME VALUE"), OrderAuthor.name.coalesce("SOME VALUE")):
        builder = OrderAuthor.join("posts", method="inner").orderby(ordering)
        sql = builder._paginate(limit=1)

        assert sql.count("SOME VALUE") == sql.count("'SOME VALUE'") > 0
        assert len(builder.paginate(limit=1)) == 1


# --- cache keys ---
# module level, because the cache stores rows with `dill`:


CURRENT = {"tenant": 1}  # e.g. set per request


class CachedDoc(TypedTable):
    title: str
    tenant: int
    notes = relationship(list["CachedNote"], lambda doc, note: note.doc == doc.id, join="left")


class CachedNote(TypedTable):
    doc: CachedDoc
    text: str
    request_tenant = TypedField(int, default=lambda: CURRENT["tenant"])


@pytest.fixture
def cached_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TypeDAL]:
    monkeypatch.setitem(CURRENT, "tenant", 1)
    db = TypeDAL("sqlite:memory", folder=str(tmp_path))
    db.define(CachedDoc)
    db.define(CachedNote)
    for tenant in (1, 2):
        CachedDoc.insert(title=f"doc {tenant}", tenant=tenant)
    for tenant in (1, 2):
        for doc in (1, 2):
            CachedNote.insert(doc=doc, text=f"note {tenant} on {doc}", request_tenant=tenant)
    yield db
    db.close()


def assert_cached_apart(*variants: t.Callable[[bool], t.Any]) -> None:
    """Check that each variant gives the same result with a cache (stored, then loaded) as without one."""
    expected = [variant(False) for variant in variants]
    assert all(result != expected[0] for result in expected[1:])
    for _ in range(2):
        assert [variant(True) for variant in variants] == expected


def doc_titles(builder: t.Any, cached: bool) -> list[str]:
    return [doc.title for doc in (builder.cache() if cached else builder).collect()]


def note_texts(builder: t.Any, cached: bool) -> list[str]:
    docs = (builder.cache() if cached else builder).collect()
    return sorted(note.text for doc in docs for note in doc.notes)


def test_cache_respects_common_filters(cached_db: TypeDAL) -> None:
    def titles_for(tenant: int) -> t.Callable[[bool], list[str]]:
        def run(cached: bool) -> list[str]:
            cached_db.cached_doc._common_filter = lambda _: CachedDoc.tenant == tenant
            return doc_titles(CachedDoc.where(CachedDoc.id > 0), cached)

        return run

    assert titles_for(1)(False) == ["doc 1"]
    assert_cached_apart(titles_for(1), titles_for(2))
    assert CachedDoc.where(CachedDoc.id > 0).cache().collect().metadata["cache"]["status"] == "cached"


def test_cache_respects_ignore_common_filters(cached_db: TypeDAL) -> None:
    cached_db.cached_doc._common_filter = lambda _: CachedDoc.tenant == 1

    def run(ignore: bool, cached: bool) -> list[str]:
        builder = CachedDoc.where(CachedDoc.id > 0)
        builder.query.ignore_common_filters = ignore
        return doc_titles(builder, cached)

    assert_cached_apart(lambda cached: run(False, cached), lambda cached: run(True, cached))


@pytest.mark.parametrize("method", ["inner", "left"])
def test_cache_respects_the_tenant_of_a_joined_table(cached_db: TypeDAL, method: t.Any) -> None:
    def notes_for(tenant: int) -> t.Callable[[bool], list[str]]:
        def run(cached: bool) -> list[str]:
            CURRENT["tenant"] = tenant
            return note_texts(CachedDoc.join("notes", method=method), cached)

        return run

    assert notes_for(1)(False) == ["note 1 on 1", "note 1 on 2"]
    assert_cached_apart(notes_for(1), notes_for(2))


def test_cache_respects_join_conditions(cached_db: TypeDAL) -> None:
    def join(text: str, method: t.Any = "left") -> t.Callable[[bool], t.Any]:
        def run(cached: bool) -> t.Any:
            builder = CachedDoc.join("notes", condition_and=lambda _, note: note.text == text, method=method)
            return doc_titles(builder, cached), note_texts(builder, cached)

        return run

    assert_cached_apart(join("note 1 on 1"), join("note 2 on 2"), join("note 1 on 1", method="inner"))


def test_cache_respects_the_order_of_orderby(cached_db: TypeDAL) -> None:
    CachedDoc.insert(title="doc 0", tenant=2)
    tenant, title = CachedDoc.tenant, CachedDoc.title
    assert_cached_apart(
        lambda cached: doc_titles(CachedDoc.orderby(tenant, title), cached),
        lambda cached: doc_titles(CachedDoc.orderby(title, tenant), cached),
    )


def test_cache_respects_cross_joins(cached_db: TypeDAL) -> None:
    cached_db(CachedNote.id > 0).delete()  # so the cross join has no rows
    assert_cached_apart(
        lambda cached: doc_titles(CachedDoc.where(CachedDoc.id > 0), cached),
        lambda cached: doc_titles(CachedDoc.where(CachedDoc.id > 0).cross_join(CachedNote), cached),
    )


def test_cache_key_is_stable_for_a_random_alias(cached_db: TypeDAL) -> None:
    def on(doc: t.Any, _: t.Any) -> list[t.Any]:
        note = CachedNote.unique_alias()
        return [note.on(note.doc == doc.id)]

    def key() -> list[str]:
        return CachedDoc.join(CachedNote, on=on)._cache_key_joins()

    assert key() == key()


def test_cache_is_not_used_with_init(cached_db: TypeDAL) -> None:
    builder = CachedDoc.where(id=1).cache()

    def collect(title: str) -> t.Any:
        return builder.collect_into(CachedDoc, init=lambda doc, _: setattr(doc, "title", title)).first().title

    assert builder.collect_into(CachedDoc).first().title == "doc 1"
    assert [collect("a"), collect("b")] == ["a", "b"]
    rows = builder.collect_into(CachedDoc)
    assert (rows.first().title, rows.metadata["cache"]["status"]) == ("doc 1", "cached")


def _titles(rows: t.Any) -> list[str]:
    return [row.title for row in rows]


def test_memoize_ignores_methods_of_rows(cached_db: TypeDAL) -> None:
    cached_db.cached_doc.shout = Field.Method(lambda row: row.cached_doc.title.upper())
    expected = ["doc 1", "doc 2"]
    assert cached_db.memoize(_titles, CachedDoc.all()) == (expected, "fresh")
    assert cached_db.memoize(_titles, CachedDoc.all()) == (expected, "cached")


def _texts(*args: t.Any, **kwargs: t.Any) -> str:
    return repr([_memoize_key(arg) for arg in args]) + _memoize_key(kwargs)


def test_memoize_keeps_arguments_apart(cached_db: TypeDAL) -> None:
    doc1, doc2 = CachedDoc(1), CachedDoc(2)
    joined = CachedDoc.where(id=1).join("notes")
    notes1 = joined.collect()
    CURRENT["tenant"] = 2
    notes2 = joined.collect()

    calls: list[tuple[tuple[t.Any, ...], dict[str, t.Any]]] = [
        ((), {}),
        ((1,), {}),
        (("1",), {}),
        (("a", "b"), {}),
        (("b", "a"), {}),
        (("a|b",), {}),
        (({"a": 1},), {}),
        (({1, 2},), {}),
        ((doc1,), {}),
        ((doc2,), {}),
        ((CachedNote(1),), {}),
        ((CachedDoc.where(id=1).collect(),), {}),
        ((CachedDoc.where(id=2).collect(),), {}),
        ((CachedDoc.where(id=1).select(CachedDoc.id).collect(),), {}),
        ((CachedDoc.where(id=1).paginate(limit=1),), {}),
        ((CachedDoc.where(CachedDoc.id > 0).paginate(limit=1),), {}),
        # the same document, with the notes of another tenant:
        ((notes1,), {}),
        ((notes2,), {}),
        ((), {"rows": notes1}),
        ((), {"rows": notes2}),
    ]
    for expected in ("fresh", "cached"):
        for args, kwargs in calls:
            assert cached_db.memoize(_texts, *args, **kwargs) == (_texts(*args, **kwargs), expected)


# --- permissions ---


def test_update_record_keeps_the_instance_methods(dal_sqlite: TypeDAL) -> None:
    @dal_sqlite.define(permissions={"delete": False})
    class KeepsRows(TypedTable):
        title: str

    row = KeepsRows.insert(title="v1")
    for title in ("v2", "v3"):
        assert row.update_record(title=title) is row
        assert row.title == row["title"] == KeepsRows(row.id).title == title

    row.title = "v4"
    assert row.update_record().title == KeepsRows(row.id).title == "v4"

    with pytest.raises(PermissionError, match="delete"):
        row.delete_record()
    with pytest.raises(PermissionError, match="delete"):
        KeepsRows.update(KeepsRows.id == row.id, title="v5").delete_record()
    assert KeepsRows.count() == 1


def test_delete_record_empties_an_updated_instance(dal_sqlite: TypeDAL) -> None:
    @dal_sqlite.define()
    class Emptied(TypedTable):
        title: str

    row = Emptied.insert(title="v1").update_record(title="v2")

    assert row.delete_record() == 1
    assert not row


def test_denied_permissions_hold_for_every_write(dal_sqlite: TypeDAL) -> None:
    @dal_sqlite.define(permissions={"update": False, "delete": False})
    class Ledger(TypedTable):
        amount: int

    class LedgerView(TypedTable):
        amount: int

    class LedgerInstance(TypedTable):
        amount: int

    row = Ledger.insert(amount=100)
    writes: dict[str, list[t.Callable[[], t.Any]]] = {
        "update": [
            lambda: Ledger.update_or_insert(Ledger.id == 1, amount=0),
            lambda: Ledger.update_or_insert({"id": 1}, amount=0),
            lambda: Ledger.where(id=1).collect().update(amount=0),
            lambda: Ledger.where(id=1).paginate(limit=1).update(amount=0),
            lambda: Ledger.where(id=1).collect_into(LedgerView).update(amount=0),
            lambda: Ledger.where(id=1).collect_into(LedgerInstance).first().update_record(amount=0),
            lambda: row.update_record(amount=0),
        ],
        "delete": [
            lambda: Ledger.where(id=1).collect().delete(),
            lambda: Ledger.where(id=1).collect_into(LedgerInstance).first().delete_record(),
            lambda: Ledger.truncate(),
            lambda: Ledger.import_from_csv_file(io.StringIO("amount\n1\n"), restore=True),
        ],
    }
    for permission, functions in writes.items():
        for write in functions:
            with pytest.raises(PermissionError, match=f"{permission} is not allowed"):
                write()

    assert dal_sqlite.executesql("SELECT amount FROM ledger") == [(100,)]

    # inserting is still allowed:
    Ledger.update_or_insert(Ledger.id == 2, amount=200)
    Ledger.import_from_csv_file(io.StringIO("amount\n300\n"))
    assert Ledger.orderby(Ledger.id).column(Ledger.amount) == [100, 200, 300]


def test_csv_import_permissions(dal_sqlite: TypeDAL) -> None:
    @dal_sqlite.define(permissions={"insert": False})
    class NoInsert(TypedTable):
        uuid: str

    @dal_sqlite.define(permissions={"update": False})
    class NoUpdate(TypedTable):
        name: str
        uuid: str

    NoUpdate.insert(name="original", uuid="a")
    data = "name,uuid\nchanged,a\n"

    with pytest.raises(PermissionError, match="insert"):
        NoInsert.import_from_csv_file(io.StringIO("uuid\na\n"))
    # a row with a matching `unique` value updates the existing row
    with pytest.raises(PermissionError, match="update"):
        NoUpdate.import_from_csv_file(io.StringIO(data))
    assert [row.name for row in NoUpdate.all()] == ["original"]

    # new rows are inserted
    NoUpdate.import_from_csv_file(io.StringIO("name,uuid\nnew,b\n"))
    NoUpdate.import_from_csv_file(io.StringIO("name,uuid\nnew,c\n"), transform=lambda line: line | {"name": "own"})
    NoUpdate.import_from_csv_file(io.StringIO(data), unique="")
    assert [row.name for row in NoUpdate.all()] == ["original", "new", "own", "changed"]


class Shared(TypedTable):
    amount: int


class Elsewhere:
    """A model with the same table name, for another database."""

    class Shared(TypedTable):
        amount: int


class SharedView(TypedTable):
    amount: int


def test_collect_into_permissions_follow_the_source(tmp_path: Path) -> None:
    restricted = Elsewhere.Shared
    first = TypeDAL("sqlite:memory", folder=str(tmp_path / "a"), enable_typedal_caching=False)
    second = TypeDAL(f"sqlite://{tmp_path / 'b.db'}", folder=str(tmp_path / "b"), enable_typedal_caching=False)
    first.define(Shared)
    second.define(restricted, permissions={"update": False, "delete": False})
    for model in (Shared, restricted):
        model.insert(amount=1)

    assert Shared.where(id=1).collect_into(SharedView).first().update_record(amount=2).amount == 2
    # reuse the same target for a table with the same name in another database
    allowed = Shared.where(id=1).collect_into(SharedView).first()
    denied = restricted.where(id=1).collect_into(SharedView).first()
    seen = []

    def init(row: t.Any, _: t.Any) -> None:
        with pytest.raises(PermissionError):
            row.update_record(amount=3)
        seen.append(row.id)

    restricted.where(id=1).collect_into(SharedView, init=init)
    assert seen == [1]
    for _ in range(2):
        for write in (lambda: denied.update_record(amount=3), denied.delete_record):
            with pytest.raises(PermissionError):
                write()
        # the instances behave independently regardless of creation order
        assert allowed.update_record(amount=4).amount == Shared(1).amount == 4
        allowed = Shared.where(id=1).collect_into(SharedView).first()
    # use a model from the other database as the target
    with pytest.raises(ValueError):
        restricted.where(id=1).collect_into(Shared)
    assert Shared._db is first and restricted(1).amount == 1

    # a target can't move to another table
    class Unshared(TypedTable):
        amount: int

    first.define(Unshared)
    with pytest.raises(ValueError, match="must be bound to table"):
        Unshared.collect_into(SharedView)

    # redefine the table with different permissions
    first.define(Shared, redefine=True, migrate=False, permissions={"update": False})
    with pytest.raises(PermissionError):
        Shared.where(id=1).collect_into(SharedView).first().update_record(amount=5)
    with pytest.raises(PermissionError):
        SharedView.where(id=1).update(amount=5)
    assert allowed.update_record(amount=6).amount == 6  # made before that
    second.close()
    first.close()


class Salary(TypedTable):
    amount: int
    person: int


class Person(TypedTable):
    name: str
    salary = relationship(Salary, lambda person, salary: salary.person == person.id, join="left", lazy="allow")
    lazy_salary = relationship(Salary, lambda person, salary: salary.person == person.id, join="left", lazy="tolerate")
    salary_on = relationship(
        list[Salary], on=lambda person, salary: [salary.on(salary.person == person.id)], explicit=True
    )


@pytest.fixture
def salaries(dal_sqlite: TypeDAL) -> tuple[type[Person], type[Salary]]:
    dal_sqlite.define(Salary, permissions={"read": False})
    dal_sqlite.define(Person)
    Person.insert(name="ann")
    dal_sqlite.executesql("INSERT INTO salary(id, amount, person) VALUES (1, 5000, 1)")
    return Person, Salary


READS: dict[str, t.Callable[[t.Any, t.Any], t.Any]] = {
    "id": lambda person, salary: salary(1),
    "query": lambda person, salary: salary(salary.id == 1),
    "filters": lambda person, salary: salary(amount=5000),
    "item": lambda person, salary: salary[1],
    "key": lambda person, salary: salary[{"id": 1}],
    "collect": lambda person, salary: salary.collect(),
    "left join": lambda person, salary: person.join("salary").collect(),
    "inner join": lambda person, salary: person.join("salary", method="inner").first(),
    "on join": lambda person, salary: person.join("salary_on").paginate(limit=1),
    "join execute": lambda person, salary: person.join("salary").execute(),
    "join everything": lambda person, salary: person.join().collect(),
    "count joined": lambda person, salary: person.join("salary", method="inner").count(),
    "count filtered": lambda person, salary: person.join("salary").where(salary.amount == 5000).count(),
    "exists filtered": lambda person, salary: person.join("salary").where(salary.amount == 5000).exists(),
    "lazy allow": lambda person, salary: person(1).salary,
    "lazy tolerate": lambda person, salary: person(1).lazy_salary,
    "select": lambda person, salary: person.where(salary.person == person.id).select(salary.ALL).execute(),
    "select by name": lambda person, salary: person.where(salary.person == person.id).select("salary.amount").execute(),
    "orderby": lambda person, salary: person.where(salary.person == person.id).orderby(salary.amount).collect(),
    "select left": lambda person, salary: person.select(left=salary.on(salary.person == person.id)).execute(),
    "cross join": lambda person, salary: person.cross_join(salary).collect(),
    "subquery": lambda person, salary: person.where(person.id.belongs(salary.select(salary.person))).collect(),
    "rows join": lambda person, salary: person.collect().join(salary.person),
    "cached": lambda person, salary: person.join("salary").cache().collect(),
    "upsert": lambda person, salary: salary.upsert({"amount": 5000}),
}


@pytest.mark.filterwarnings("ignore:Lazy loading")
@pytest.mark.parametrize("read", READS.values(), ids=READS.keys())
def test_denied_read_holds_for_every_read(salaries: tuple[t.Any, t.Any], read: t.Callable[..., t.Any]) -> None:
    with pytest.raises(PermissionError, match="read is not allowed"):
        read(*salaries)


def test_unreadable_tables_can_be_written(salaries: tuple[t.Any, t.Any]) -> None:
    person, salary = salaries

    # write methods that return the written row still do so
    row = salary.insert(amount=1, person=2)
    assert row.update_record(amount=2).amount == 2
    assert salary.update(salary.id == row.id, amount=3).amount == 3
    assert salary.update_or_insert({"id": row.id}, amount=4).amount == 4
    assert salary.validate_and_update(salary.id == row.id, amount=5)[0].amount == 5
    assert salary.validate_and_insert(amount=6, person=3)[0].amount == 6
    assert salary.upsert({"person": 2}, amount=7).amount == 7
    assert salary.update(salary.id == 100, amount=8) is None
    assert salary.update(row, amount=9).amount == 9  # an instance that is already loaded
    assert row.delete_record() == 1

    # other tables and queries that omit the unreadable table still work
    assert person(1).name == person[1].name == "ann"
    assert person.join("salary").count() == person.count() == 1


def test_a_cached_join_needs_permission_too(cached_db: TypeDAL) -> None:
    builder = CachedDoc.join("notes").cache()
    assert builder.collect().metadata["cache"]["status"] == "fresh"
    assert builder.collect().metadata["cache"]["status"] == "cached"

    CachedNote._permissions = {"read": False}
    with pytest.raises(PermissionError, match="read"):
        CachedDoc.join("notes").cache().collect()


# --- tenants and common filters ---


class Owner(TypedTable):
    name: str
    docs = relationship(list["Doc"], lambda owner, doc: owner.id == doc.owner, join="left")
    raw_docs = relationship(
        list["Doc"],
        lambda owner, doc: Owner._db.sql_expression("0 = 1 OR %s = %s" % (doc.owner, owner.id), output_type="boolean"),
        join="left",
    )
    raw_on = relationship(
        list["Doc"],
        on=lambda owner, doc: [doc.on(Owner._db.sql_expression("0 = 1 OR doc.owner = owner.id"))],
    )


class Doc(TypedTable):
    title: str
    owner: Owner
    parent: int
    request_tenant = TypedField(int, default=1)
    children = relationship(list["Doc"], lambda doc, child: child.parent == doc.id, join="left")


@pytest.fixture
def tenants(dal_sqlite: TypeDAL) -> tuple[type[Owner], type[Doc]]:
    dal_sqlite.define(Owner)
    dal_sqlite.define(Doc)
    Owner.insert(name="o")
    for title, parent, tenant in (("one", 0, 1), ("two", 0, 2), ("child of one", 1, 1), ("hidden child", 1, 2)):
        Doc.insert(title=title, owner=1, parent=parent, request_tenant=tenant)
    return Owner, Doc


def related(builder: t.Any, name: str) -> list[str]:
    return sorted(doc.title for row in builder.collect() for doc in row[name])


TENANT_TITLES = {1: ["child of one", "one"], 2: ["hidden child", "two"]}


@pytest.mark.parametrize("name", ["docs", "raw_docs", "raw_on"])
def test_joins_follow_a_changed_tenant(tenants: tuple[t.Any, t.Any], name: str) -> None:
    owner, doc = tenants
    reused = owner.join(name)
    for index in range(20):
        tenant = index % 2 + 1
        doc._table.request_tenant.default = tenant
        assert related(owner.join(name), name) == TENANT_TITLES[tenant]
        assert related(reused, name) == TENANT_TITLES[tenant]
        assert [row.title for row in reused.first()[name]]  # through the id subquery


def test_named_aliases_follow_a_changed_tenant(tenants: tuple[t.Any, t.Any]) -> None:
    owner, doc = tenants
    db = doc._db
    for tenant in (1, 2, 1):
        doc._table.request_tenant.default = tenant
        alias = doc.with_alias("same_name")
        assert sorted(row.title for row in db(alias.id > 0).select(alias.title)) == TENANT_TITLES[tenant]

        # an alias with the name of another table:
        alias = doc.with_alias("owner")
        assert sorted(row.title for row in db(alias.id > 0).select(alias.title)) == TENANT_TITLES[tenant]

    assert doc.with_alias("doc") is doc._table

    # redefine the table
    db.define(type(doc)("Doc", (TypedTable,), {"__annotations__": {"title": str}}), redefine=True, migrate=False)
    redefined = db.find_model("doc")
    assert redefined.with_alias("same_name").fields == ["id", "title"]


def test_joins_apply_the_common_filter_of_an_alias(tenants: tuple[t.Any, t.Any]) -> None:
    owner, doc = tenants
    doc._table.request_tenant.default = None
    doc._table._common_filter = lambda _: doc.request_tenant == 1

    for name in ("docs", "raw_docs", "raw_on"):
        assert related(owner.join(name), name) == TENANT_TITLES[1]
    # for a self-referential relationship, the filter applies to both the parent and the child
    parents = doc.where(doc.parent == 0).join("children")
    assert [row.title for row in parents.collect()] == ["one"]
    assert related(parents, "children") == ["child of one"]
    assert parents.count() == 1

    doc._table._common_filter = None
    assert related(owner.join("docs"), "docs") == sorted(TENANT_TITLES[1] + TENANT_TITLES[2])


def test_raw_conditions_keep_the_filters(tenants: tuple[t.Any, t.Any]) -> None:
    owner, doc = tenants
    db = doc._db
    raw = db.sql_expression("doc.id > %s OR 1 = 1", 0, output_type="boolean")
    on = doc.on(db.sql_expression("doc.owner = owner.id OR 1 = 1"))

    def titles(rows: t.Any) -> list[str]:
        return sorted(row["title"] if "title" in row else row["doc"]["title"] for row in rows)

    for condition in (raw, "doc.id > 0 OR 1 = 1"):
        for selection in (
            db(condition).select(doc.ALL),
            db(condition).select("doc.title"),
            db(condition).iterselect(doc.title),
            db(condition)(condition).select(doc.title),
            db(condition)(doc.id > 0).select(doc.title),
            db(doc.id > 0)(condition).select(),
            db(condition).select(doc.title, orderby=doc.title),
            db(condition).select(owner.ALL, doc.ALL, left=on),
            db(owner.id > 0).select(owner.ALL, doc.ALL, left=[on]),
            db(condition).select(owner.ALL, doc.ALL, join=on),
            # a regular query condition that also omits the table
            db(condition)(owner.id > 0).select(owner.ALL, doc.ALL),
            db(owner.id > 0)(condition).select(owner.ALL, doc.ALL),
            db((owner.id > 0) & raw).select(owner.ALL, doc.ALL),
            db(owner.id > 0)(condition).select(owner.ALL, doc.ALL, left=doc._table),
        ):
            assert titles(selection) == TENANT_TITLES[1]
        subquery = db(condition)._select(doc.id)
        assert titles(db(doc.id.belongs(subquery), ignore_common_filters=True).select()) == TENANT_TITLES[1]
        nested = db(condition).nested_select(doc.title).with_alias("nested")
        assert len(db(nested.title != None).select(nested.title)) == 2
        cte = db(condition).cte("listed", doc.title)
        assert len(db(cte.title != None).select(cte.title)) == 2

        everything = db(condition, ignore_common_filters=True)
        assert len(everything.select(doc.title)) == 4
        with pytest.raises(RuntimeError):
            db(condition).update(title="changed")

    # an expression that references a table, and the dictionary form
    assert titles(db(doc.title.upper()).select()) == []
    assert db({"op": "1 = 1", "first": None}).select(doc.id.count()).first()[doc.id.count()] == 2


# --- json ---


@pytest.fixture(scope="module", params=["sqlite", "postgres", "mysql:8.4", "mariadb:11"])
def json_db(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TypeDAL]:
    container = None
    if request.param == "sqlite":
        uri = "sqlite:memory"
    elif request.param == "postgres":
        from tests.conftest import postgres

        uri = "postgres://" + postgres.get_connection_url().split("://")[-1]
    else:
        container = MySqlContainer(request.param).start()
        uri = "mysql://" + container.get_connection_url().split("://")[-1]

    db = TypeDAL(uri, folder=str(tmp_path_factory.mktemp("json")), enable_typedal_caching=False)
    try:
        yield db
    finally:
        db.close()
        if container:
            container.stop()


def test_json_comparisons_escape_strings(json_db: TypeDAL) -> None:
    db = json_db
    is_postgres = db._dbname == "postgres"

    @db.define()
    class JsonAccount(TypedTable):
        meta = JSONField()

    try:
        for name in ("it's", "back\\slash", "plain"):
            JsonAccount.insert(meta={"name": name})

        # compare the key's value as text on Postgres because it has no `=` operator for json
        meta = JsonAccount.meta
        values = [meta.json_key_value("name"), meta.json_path_value("{name}")] if is_postgres else [meta]
        quoted = "a 'quoted' word"
        for value in values:
            for compare in (value.__eq__, value.__lt__, value.__gt__, value.__le__, value.__ge__, value.__ne__):
                for text in (quoted, "\\" + quoted):
                    assert "a 'quoted' word" not in str(compare(text))
                    db(compare(text)).select(JsonAccount.id)  # is valid SQL
            assert JsonAccount.where(value == quoted).count() == 0

        if is_postgres:
            for name in ("it's", "back\\slash", "plain"):
                assert [row.meta["name"] for row in JsonAccount.where(values[0] == name)] == [name]
        else:
            assert JsonAccount(meta=quoted) is None
            assert JsonAccount.where({"meta": quoted}).count() == 0
            before = JsonAccount.count()
            assert JsonAccount.update_or_insert(meta=quoted).meta == quoted
            assert JsonAccount.count() == before + 1
            JsonAccount.where(meta != "x").count()
            # comparing with the stored text and with numbers still works
            JsonAccount.insert(meta=5)
            assert JsonAccount.where(meta == 5).count() == JsonAccount.where(meta == "5").count() >= 1
    finally:
        db.rollback()
        JsonAccount.drop()
        db.commit()


# --- hidden fields in dumps and schemas ---


class HiddenMixin(Mixin):
    secret = TypedField(str, readable=False)


class HidesFromMixin(TypedTable, PydanticMixin, HiddenMixin):
    name: str


class ShowsAll(TypedTable):
    name: str
    secret = TypedField(str)


class HidesInherited(ShowsAll, PydanticMixin):
    secret = TypedField(str, readable=False)


class HidesOwn(TypedTable, PydanticMixin):
    name: str
    secret = TypedField(str, readable=False)


class HidesPlain(TypedTable):  # without PydanticMixin
    name: str
    secret = TypedField(str, readable=False)
    owner: HidesOwn | None


HIDDEN_VALUE = "not for output"


@pytest.fixture
def hidden_db(dal_sqlite: TypeDAL) -> Iterator[TypeDAL]:
    models = (HidesFromMixin, ShowsAll, HidesInherited, HidesOwn, HidesPlain)
    for model in models:
        dal_sqlite.define(model)
        model.insert(name="a", secret=HIDDEN_VALUE)
    HidesPlain(1).update_record(owner=1)
    yield dal_sqlite


@pytest.mark.parametrize("model", [HidesFromMixin, HidesInherited, HidesOwn])
def test_hidden_fields_of_any_origin_are_left_out(hidden_db: TypeDAL, model: t.Any) -> None:
    adapter = TypeAdapter(model)
    for _ in range(2):
        row = model(1)
        assert row.secret == HIDDEN_VALUE
        assert row.model_dump() == row.model_dump(mode="json") == {"id": 1, "name": "a"}
        assert adapter.validate_python(row) == {"id": 1, "name": "a"}
        assert set(adapter.json_schema()["properties"]) == {"id", "name"}
        assert set(model.as_typeddict().__annotations__) == {"id", "name"}
        hidden_db.define(model, redefine=True, migrate=False)

    # the setting can be changed later on
    model.secret.readable = True
    assert model(1).model_dump()["secret"] == HIDDEN_VALUE


def test_a_collect_into_target_can_hide_fields(hidden_db: TypeDAL) -> None:
    class View(TypedTable, PydanticMixin):
        name: str
        secret = TypedField(str, readable=False)

    assert ShowsAll.where(id=1).collect_into(View).first().model_dump() == {"id": 1, "name": "a"}
    ShowsAll.name.readable = False
    assert ShowsAll.where(id=1).collect_into(View).first().model_dump() == {"id": 1}


def _alias_row(db: TypeDAL) -> t.Any:
    alias = db.hides_own.with_alias("hidden_alias")
    return db(alias.id > 0).select(alias.ALL)


SHOWN = {"id": 1, "name": "a"}
SHOWN_PLAIN = SHOWN | {"owner": 1}
PAGE = {"total_items": 1, "current_page": 1, "per_page": 1, "total_pages": 1}
PAGE |= {"has_next_page": False, "has_prev_page": False, "next_page": None, "prev_page": None}
DUMPED: dict[str, tuple[t.Callable[[TypeDAL], t.Any], t.Any]] = {
    "model": (lambda db: HidesPlain(1), SHOWN_PLAIN),
    "joined model": (lambda db: HidesPlain.join("owner").first(), SHOWN | {"owner": SHOWN}),
    "in containers": (lambda db: {"x": [HidesPlain(1), (HidesOwn(1),)]}, {"x": [SHOWN_PLAIN, [SHOWN]]}),
    "typed rows": (lambda db: HidesOwn.all(), {1: SHOWN}),
    "page": (lambda db: HidesOwn.paginate(limit=1), {"data": {1: SHOWN}, "pagination": PAGE}),
    "pydal row": (lambda db: db(db.hides_own).select().first(), SHOWN),
    "pydal rows": (lambda db: db(db.hides_own).select(), {1: SHOWN}),
    "joined pydal row": (
        lambda db: db(db.hides_own.id == db.hides_plain.owner).select().first(),
        {"hides_own": SHOWN, "hides_plain": SHOWN_PLAIN},
    ),
    "alias": (lambda db: _alias_row(db).first(), SHOWN),
    "alias after commit": (lambda db: (_alias_row(db), db.commit())[0], {1: SHOWN}),
    "row without a table": (lambda db: Row(name="a", items=[Row(b=1), 2]), {"name": "a", "items": [{"b": 1}, 2]}),
}


@pytest.mark.parametrize(("make", "expected"), DUMPED.values(), ids=DUMPED.keys())
def test_json_dumps_leave_out_hidden_fields(hidden_db: TypeDAL, make: t.Any, expected: t.Any) -> None:
    @hidden_db.define()
    class Report(TypedTable, PydanticMixin):
        name: str

        @property
        def content(self) -> t.Any:
            return make(hidden_db)

    assert Report.insert(name="r").model_dump(mode="json") == {"id": 1, "name": "r", "content": expected}


def test_an_unjoined_reference_is_dumped_as_its_id(hidden_db: TypeDAL) -> None:
    @hidden_db.define()
    class Note(TypedTable, PydanticMixin):
        owner: HidesOwn

        @property
        def title(self) -> str:
            return f"by {self.owner.name}"

    Note.insert(owner=1)
    note = Note(1)
    for _ in range(2):
        assert note.model_dump(mode="json") == {"id": 1, "owner": 1, "title": "by a"}
    assert Note.join("owner").first().model_dump(mode="json")["owner"] == SHOWN


# --- saving joined records ---


class OwnAssignment(TypedTable):
    """A model that handles assignments itself."""

    def __setattr__(self, key: str, value: t.Any) -> None:
        super().__setattr__(key, value)


class SaveTag(TypedTable):
    name: str
    active: bool


class SavePost(TypedTable):
    title: str
    author: SaveTag | None
    tags: list[SaveTag]
    comments = relationship(list["SaveComment"], lambda post, comment: comment.post == post.id, join="left")


class SaveComment(TypedTable):
    post: SavePost


class SaveOwnPost(OwnAssignment):
    title: str
    author: SaveTag | None
    tags: list[SaveTag]
    comments = relationship(list["SaveOwnComment"], lambda post, comment: comment.post == post.id, join="left")


class SaveOwnComment(TypedTable):
    post: SaveOwnPost


@pytest.fixture(params=[(SavePost, SaveComment), (SaveOwnPost, SaveOwnComment)], ids=["plain", "own __setattr__"])
def saving(dal_sql: TypeDAL, request: pytest.FixtureRequest) -> Iterator[tuple[t.Any, ...]]:
    post, comment = request.param
    for model in (SaveTag, post, comment):
        dal_sql.define(model)

    for name, active in (("a", True), ("b", False), ("c", True)):
        SaveTag.insert(name=name, active=active)
    post.insert(title="old", author=2, tags=[1, 2])
    comment.insert(post=1)

    yield post, SaveTag, comment
    dal_sql.rollback()
    for model in (comment, post, SaveTag):
        model.drop()
    dal_sql.commit()


def active_only(post: t.Any) -> t.Any:
    """Returns the post with its active author and tags. Author 2 and tag 2 are left out."""
    return post.join("author", "tags", method="left", condition_and=lambda _, tag: tag.active == True).first()


def stored(post: t.Any) -> tuple[t.Any, ...]:
    row = post(1)
    return row.title, row.author, row.tags


def test_saving_keeps_references_that_the_join_left_out(saving: tuple[t.Any, ...]) -> None:
    post, tag, _ = saving
    row = active_only(post)
    assert row.author is None and [_.name for _ in row.tags] == ["a"]

    row.update_record()
    row.title = "new"
    assert row.update_record() is row
    assert stored(post) == ("new", 2, [1, 2])
    assert row.author is None and [_.name for _ in row.tags] == ["a"]  # the joined author and tags stay as loaded

    # a matching joined reference also stays loaded after the update
    row = post.join("author", "tags", method="left").first()
    row.update_record(title="newer")
    assert stored(post) == ("newer", 2, [1, 2])
    assert row.author.name == "b" and [_.name for _ in row.tags] == ["a", "b"]


def test_saving_changes_to_joined_references(saving: tuple[t.Any, ...]) -> None:
    post, tag, _ = saving

    def save(change: t.Callable[[t.Any], t.Any]) -> tuple[t.Any, t.Any]:
        post(1).update_record(author=2, tags=[1, 2])
        row = active_only(post)
        change(row)
        row.update_record()
        row.update_record()
        return stored(post)[1:]

    assert save(lambda row: setattr(row, "author", tag(3))) == (3, [1, 2])
    assert save(lambda row: setattr(row, "author", None)) == (None, [1, 2])
    assert save(lambda row: setattr(row, "tags", [tag(3)])) == (2, [3])
    # edit the list in place, keeping tag 2 because it was absent from the loaded list
    assert save(lambda row: row.tags.append(tag(3))) == (2, [1, 2, 3])
    assert save(lambda row: row.tags.clear()) == (2, [2])

    post(1).update_record(tags=[1, 2])
    row = post.join("tags", method="left").first()
    row.tags.reverse()
    row.update_record()
    assert stored(post)[2] == [2, 1]

    row = active_only(post)
    assert row.update_record(author=3).author == 3
    assert stored(post)[1] == 3


def test_saving_a_nested_joined_record(saving: tuple[t.Any, ...]) -> None:
    post, _, comment = saving
    assert [_.id for _ in post.join("comments").first().comments] == [1]
    row = comment.join("post.author").first().post
    assert row.author.name == "b"
    assert row._row.author == 2  # what saving writes
    if post._db._dbname == "postgres":  # SQLite can't update through the alias of a join
        row.title = "nested"
        row.update_record()
        assert stored(post) == ("nested", 2, [1, 2])
        assert row.author.name == "b"
