"""
Values are escaped, cached results belong to one context, and permissions, tenants and common filters apply everywhere.
"""

import typing as t
from collections.abc import Iterator

import pytest

from src.typedal import TypeDAL, TypedTable, relationship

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
