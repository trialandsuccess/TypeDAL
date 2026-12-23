"""
Values are escaped, cached results belong to one context, and permissions, tenants and common filters apply everywhere.
"""

import typing as t
from collections.abc import Iterator

import pytest
from testcontainers.community.mysql import MySqlContainer

from src.typedal import TypeDAL, TypedField, TypedTable, relationship
from src.typedal.fields import JSONField

# --- values in orderby() ---


@pytest.fixture
def blog(dal_sql: TypeDAL) -> Iterator[t.Any]:
    @dal_sql.define()
    class OrderAuthor(TypedTable):
        name: str
        posts = relationship(list["OrderPost"], lambda author, post: author.id == post.author, join="left")

    @dal_sql.define()
    class OrderPost(TypedTable):
        author: OrderAuthor
        title: str

    for name in ("ann", "bob", "it's"):
        author = OrderAuthor.insert(name=name)
        OrderPost.insert(author=author, title=f"{name} 1")
        OrderPost.insert(author=author, title=f"{name} 2")

    yield OrderAuthor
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
def test_orderby_values_are_not_sql(blog: t.Any, method: t.Any, value: str, first: str) -> None:
    def exact_match_first(table: t.Any) -> t.Any:
        return (table.name == value).case(0, 1)

    # filtering on the joined table makes the left join part of the id subquery too
    builder = blog.join("posts", method=method).where(lambda _, posts: posts.title != "")
    builder = builder.orderby(exact_match_first(blog), blog.name)
    expected = [row.name for row in builder.collect()]
    assert expected[0] == first

    assert [row.name for row in builder.paginate(limit=2)] == expected[:2]
    assert [row.name for row in builder.paginate(limit=2, page=2)] == expected[2:]
    assert builder.first().name == first
    assert [row.name for chunk in builder.chunk(1) for row in chunk] == expected


def test_orderby_values_stay_in_the_order_by(blog: t.Any) -> None:
    for ordering in (~(blog.name == "SOME VALUE"), blog.name.coalesce("SOME VALUE")):
        builder = blog.join("posts", method="inner").orderby(ordering)
        sql = builder._paginate(limit=1)

        assert sql.count("SOME VALUE") == sql.count("'SOME VALUE'") > 0
        assert len(builder.paginate(limit=1)) == 1


# --- tenants and common filters ---


@pytest.fixture
def tenants(dal_sqlite: TypeDAL) -> tuple[t.Any, t.Any]:
    db = dal_sqlite

    @db.define()
    class Owner(TypedTable):
        name: str
        docs = relationship(list["Doc"], lambda owner, doc: owner.id == doc.owner, join="left")
        raw_docs = relationship(
            list["Doc"],
            lambda owner, doc: db.sql_expression("0 = 1 OR %s = %s" % (doc.owner, owner.id), output_type="boolean"),
            join="left",
        )
        raw_on = relationship(
            list["Doc"], on=lambda owner, doc: [doc.on(db.sql_expression("0 = 1 OR doc.owner = owner.id"))]
        )

    @db.define()
    class Doc(TypedTable):
        title: str
        owner: Owner
        parent: int
        request_tenant = TypedField(int, default=1)
        children = relationship(list["Doc"], lambda doc, child: child.parent == doc.id, join="left")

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

    # a table that is defined again:
    db.define(type(doc)("Doc", (TypedTable,), {"__annotations__": {"title": str}}), redefine=True, migrate=False)
    redefined = db.find_model("doc")
    assert redefined.with_alias("same_name").fields == ["id", "title"]


def test_joins_apply_the_common_filter_of_an_alias(tenants: tuple[t.Any, t.Any]) -> None:
    owner, doc = tenants
    doc._table.request_tenant.default = None
    doc._table._common_filter = lambda _: doc.request_tenant == 1

    for name in ("docs", "raw_docs", "raw_on"):
        assert related(owner.join(name), name) == TENANT_TITLES[1]
    # a relationship to the same table: the filter applies to the parent and to the child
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
            # a normal condition that doesn't mention the table either:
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

    # an expression that has a table itself, and the dictionary form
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

        # Postgres has no `=` for json, so there it is the text of a key that is compared:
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
