"""
Values are escaped, cached results belong to one context, and permissions, tenants and common filters apply everywhere.
"""

import typing as t
from collections.abc import Iterator

import pytest
from testcontainers.community.mysql import MySqlContainer

from src.typedal import TypeDAL, TypedTable, relationship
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
