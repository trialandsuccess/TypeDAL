"""Tests for joins, counts, rows, inheritance and hooks. The docs mark what existing code can notice as BREAKING."""

import copy
import functools
import typing as t
import warnings
from collections.abc import Iterator
from pathlib import Path

import dill
import pytest
import tomli
from pydal.objects import LazySet
from testcontainers.community.mysql import MySqlContainer
from typer.testing import CliRunner

from src.typedal import Relationship, TypeDAL, TypedField, TypedTable, cli, relationship
from src.typedal.bulk_insert import _only_cache_hooks
from src.typedal.exceptions import AliasedTableMismatchError, ImplicitCrossJoinError
from src.typedal.query_builder import _in_order
from src.typedal.rows import TypedRows


@pytest.fixture(scope="module")
def mysql_uri() -> Iterator[str]:
    with MySqlContainer("mysql:8.4", dialect="pymysql") as container:
        yield "mysql:pymysql://" + container.get_connection_url().split("://", 1)[1]


class Tag(TypedTable):
    name: str
    hidden = TypedField(bool, default=False)
    # the relationship condition joins through a link table
    articles = relationship(
        list["Article"], lambda tag, article: (Tagged.tag == tag.id) & (article.id == Tagged.article), join="left"
    )
    # no part of this condition can be applied to the link table alone
    either = relationship(
        list["Article"],
        lambda tag, article: (
            (tag.name != "") & (Tagged.tag == tag.id) & ((article.id == Tagged.article) | (tag.name == "nothing"))
        ),
        join="left",
        explicit=True,
    )


class Article(TypedTable):
    title: str
    score = TypedField(int, default=0)
    main: Tag | None
    tags = relationship(
        list[Tag],
        on=lambda article, tag: [
            link := Tagged.unique_alias(),
            link.on(link.article == article.id),
            tag.on(tag.id == link.tag),
        ],
    )
    plain_tags = relationship(
        list[Tag],
        on=lambda article, tag: [Tagged.on(Tagged.article == article.id), Tag.on(Tag.id == Tagged.tag)],
        explicit=True,
    )
    comments = relationship(list["Comment"], lambda article, comment: comment.article == article.id, join="left")


class Tagged(TypedTable):
    article: Article
    tag: Tag
    hidden = TypedField(bool, default=False)


class Comment(TypedTable):
    article: Article
    text: str


MODELS = (Tag, Article, Tagged, Comment)


@pytest.fixture(params=["sqlite", "postgres", "mysql"])
def db(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[TypeDAL]:
    uri = "sqlite:memory"
    if request.param != "sqlite":
        uri = request.getfixturevalue({"postgres": "dal_psql_uri", "mysql": "mysql_uri"}[request.param])
    db = TypeDAL(uri, folder=str(tmp_path), enable_typedal_caching=request.param == "sqlite", attempts=1)
    for model in MODELS:
        db.define(model)
    for name in ("red", "blue", "unused"):
        Tag.insert(name=name)
    for title, score, main in (("one", 1, 1), ("two", 2, None), ("three", 2, 2)):
        Article.insert(title=title, score=score, main=main)
    for article, tag in ((1, 1), (1, 2), (2, 2)):
        Tagged.insert(article=article, tag=tag)
    for article, text in ((1, "a"), (1, "b"), (3, "c")):
        Comment.insert(article=article, text=text)
    db.commit()
    yield db
    db.rollback()
    for model in reversed(MODELS):
        model._table._common_filter = None
        model.drop()
    db.commit()
    db.close()
    for model in MODELS:
        model.unbind()


def names(rows: t.Iterable[t.Any]) -> list[str]:
    return sorted(getattr(row, "name", None) or getattr(row, "title", None) or row.text for row in rows)


def related(builder: t.Any, relation: str) -> dict[str, list[str]]:
    return {names([row])[0]: names(getattr(row, relation)) for row in builder.collect()}


def total(builder: t.Any) -> int:
    """The `total_items` of `paginate()`, without running the select, because MySQL has no LIMIT in that subquery."""
    return builder._QueryBuilder__pagination_count()


TAGS = {"one": ["blue", "red"], "two": ["blue"], "three": []}
ARTICLES = {"red": ["one"], "blue": ["one", "two"], "unused": []}

# --- join() options ---


def test_join_everything_with_options(db: TypeDAL) -> None:
    """join() without names takes `method` and `condition_and` too, and doesn't change the model's relationships."""
    assert names(Tag.join(method="inner").collect()) == names(Tag.join("articles", method="inner").collect())
    assert names(Tag.join(method="inner").collect()) == ["blue", "red"]
    only_two = Tag.join(condition_and=lambda tag, article: article.title == "two")
    assert related(only_two, "articles") == {"red": [], "blue": ["two"], "unused": []}
    assert related(Tag.join(), "articles") == ARTICLES


def test_condition_and_with_on(db: TypeDAL) -> None:
    for relation in ("tags", "plain_tags"):
        for red in (lambda _, tag: tag.name == "red", Tag.name == "red"):
            found = related(Article.join(relation, condition_and=red), relation)
            assert found == {"one": ["red"], "two": [], "three": []}

    with pytest.raises(ValueError, match="doesn't join"):
        Article.join(Article.tags, on=Tagged.on(Tagged.article == Article.id), condition_and=Tag.id > 0).collect()


def test_condition_and_is_about_the_end_of_a_path(db: TypeDAL) -> None:
    seen = []

    def only_a(article: t.Any, comment: t.Any) -> t.Any:
        seen.append((article._dalname, comment._dalname))
        return comment.text == "a"

    rows = Tag.join("articles.comments", condition_and=only_a).orderby(Tag.id).collect()
    assert set(seen) == {("article", "comment")}
    assert [related_names(tag) for tag in rows] == [{"one": ["a"]}, {"one": ["a"], "two": []}, {}]


def related_names(tag: t.Any) -> dict[str, list[str]]:
    # read from __dict__ because attribute access loads an unloaded relationship
    return {article.title: names(article.__dict__["comments"]) for article in tag.articles}


def test_conditions_as_a_query(db: TypeDAL) -> None:
    """The condition's unaliased table references resolve to the joined tables, so the query adds no cross joins."""
    by_query = Article.join("comments", condition=Comment.article == Article.id)
    assert related(by_query, "comments") == {"one": ["a", "b"], "two": [], "three": ["c"]}
    assert related(Article.join("comments", condition_and=Comment.text != "a"), "comments")["one"] == ["b"]
    raw = Article.join("comments", condition_and=db.sql_expression("1 = 0 OR 1 = 0"))
    assert related(raw, "comments") == {"one": [], "two": [], "three": []}

    with pytest.raises(ValueError, match="self join"):
        Tag.join(Tag, condition=Tag.id == 1).collect()
    for option in ("condition", "condition_and"):
        with pytest.raises(ValueError, match="takes a function or a query"):
            Article.join("comments", **{option: "text = 'a'"})
    with pytest.raises(ValueError, match="takes a function or a query"):
        Article.join("comments", condition_and=Comment.text)


def test_a_relationship_without_a_condition(db: TypeDAL) -> None:
    builder = Article.where()._extend(relationships={"tag": Relationship(Tag, join="inner")})
    with pytest.raises(ValueError, match="has no condition"):
        builder.collect()


# --- joining again ---


def test_joining_again_keeps_what_was_joined(db: TypeDAL) -> None:
    both = Tag.join("articles.comments").join("articles.main").where(id=1).collect().first()
    assert (names(both.articles[0].comments), both.articles[0].main.name) == (["a", "b"], "red")

    def not_two(_: t.Any, article: t.Any) -> t.Any:
        return article.title != "two"

    chosen = Tag.join("articles", method="inner", condition_and=not_two)
    expected = {"red": ["one"], "blue": ["one"]}
    for again in (chosen, chosen.join("articles.comments"), chosen.join("articles"), chosen.join()):
        assert related(again, "articles") == expected
    # passing an option again replaces its previous value and preserves the other options
    assert related(chosen.join("articles", method="left"), "articles") == {**expected, "unused": []}
    only_two = chosen.join("articles", condition_and=lambda _, article: article.title == "two")
    assert related(only_two, "articles") == {"blue": ["two"]}
    linked = chosen.join("articles", condition=lambda tag, article: article.main == tag.id)
    assert related(linked, "articles") == {"red": ["one"], "blue": ["three"]}
    # the original builder still returns the same results
    assert related(chosen, "articles") == expected


def test_joining_again_below_a_relationship(db: TypeDAL) -> None:
    builder = Tag.join("articles.comments", condition_and=Comment.text == "a").join(
        "articles.comments", "articles.main"
    )
    tag = builder.where(id=1).collect().first()
    assert (names(tag.articles[0].comments), tag.articles[0].main.name) == (["a"], "red")


def test_a_relationship_and_a_path_in_one_join(db: TypeDAL) -> None:
    tag = Tag.join(Tag.articles, "articles.comments").where(id=1).collect().first()
    assert related_names(tag) == {"one": ["a", "b"]}


# --- methods ---


def test_inner_joins_below_a_left_join(db: TypeDAL) -> None:
    """
    The comment's `article` relationship uses an inner join on its own.

    The nested join must keep articles without comments.
    """
    rows = Article.join("comments.article").orderby(Article.id).collect()
    assert [sorted((c.text, c.article.title) for c in row.comments) for row in rows] == [
        [("a", "one"), ("b", "one")],
        [],
        [("c", "three")],
    ]
    link = Tagged.join("article.main", method=None).orderby(Tagged.id).collect()
    assert [row.article.main and row.article.main.name for row in link] == ["red", "red", None]


def test_inner_joins_with_on(db: TypeDAL) -> None:
    for relation in ("tags", "plain_tags"):
        builder = Article.join(relation, method="inner")
        assert related(builder, relation) == {"one": ["blue", "red"], "two": ["blue"]}
        assert total(builder) == 2 and builder.count() == 3
        # `on=` alone is a left join
        assert related(Article.join(relation), relation) == TAGS

    class Defined(TypedTable):
        article: Article
        comment = relationship(Comment, on=lambda row, c: c.on(c.article == row.article), join="inner")

    db.define(Defined)
    try:
        for article in (1, 2):
            Defined.insert(article=article)
        assert [row.id for row in Defined.join("comment").collect()] == [1]
        # a new `on` defaults to a left join unless `method` overrides it
        again = functools.partial(Defined.join, Defined.comment, on=lambda row, c: c.on(c.article == row.article))
        assert len(again().collect()) == 2 and len(again(method="inner").collect()) == 1
        # without the join, the relationship has no value
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            defined = Defined(2)
            defined_relation = Defined.comment
            defined_relation._lazy = "allow"
            assert defined.comment is None
    finally:
        Defined.drop()


def test_the_first_records_of_inner_joins(db: TypeDAL) -> None:
    """The limit applies to base records even when `where()` filters a joined table."""
    if db._adapter.dbengine == "mysql":
        return  # MySQL doesn't support LIMIT in this subquery
    red = Article.join("tags", method="inner").where(Tag.name == "red")
    commented = Article.select(Article.ALL, join=Comment.on(Comment.article == Article.id)).where(Comment.text != "a")
    for builder, expected in (
        (red, ["one"]),
        (Tag.join("articles.comments", method="inner").where(Comment.text == "b"), ["red", "blue"]),
        (Tagged.join("article").where(Article.title == "two").select(Tagged.ALL), [3]),
        (commented.join("tags"), ["one", "three"]),
        (Article.where(Comment.article == Article.id).join("tags", method="inner"), ["one"]),
    ):

        def shown(rows: t.Iterable[t.Any]) -> list[t.Any]:
            return [row.id if isinstance(row, Tagged) else names([row])[0] for row in rows]

        assert shown([builder.first()]) == expected[:1]
        assert [name for page in builder.chunk(1) for name in shown(page)] == expected
        page = builder.paginate(limit=1, page=len(expected))
        assert (shown(page), page.pagination["total_items"]) == (expected[-1:], len(expected))
        unordered = builder.select(limitby=(0, 5), orderby_on_limitby=False)
        assert sorted(shown(unordered.collect())) == sorted(expected)


# --- link tables ---


def test_a_link_table_in_a_condition(db: TypeDAL) -> None:
    assert related(Tag.join("articles"), "articles") == ARTICLES
    assert related(Tag.join("either"), "either") == ARTICLES
    # links belonging to other records don't produce rows with NULLs
    assert names(Tag.join("articles").where(Article.id == None).collect()) == ["unused"]  # noqa: E711
    assert len(Tag.join("articles").execute()) == 4
    # the first result is the earliest matching record in the sort order
    assert Tag.join("articles").orderby(~Article.title, Tag.id).where(Article.id > 0).collect().first().name == "blue"
    # each relationship has links of its own
    twice = Tag.join("articles", "either", method="inner")
    assert related(twice, "articles") == related(twice, "either") == {"red": ["one"], "blue": ["one", "two"]}
    back = Tag.join("articles.tags").where(id=1).collect().first()
    assert names(back.articles[0].tags) == ["blue", "red"]

    Tagged.where(Tagged.id > 0).delete()
    for builder in (Tag.join("articles"), Tag.join("either"), Tag.join("articles", "either")):
        assert names(builder.collect()) == ["blue", "red", "unused"]
        assert builder.count() == total(builder) == 3
    assert len(Tag.join("articles", method="inner").collect()) == 0


def test_a_link_table_that_is_asked_for_itself(db: TypeDAL) -> None:
    """References to the link table in where(), orderby() and select() use the table joined by the relationship."""
    builder = Tag.join("articles")
    for condition, expected in ((Tagged.article == 2, ["blue"]), (Tagged.id == None, ["unused"])):  # noqa: E711
        assert names(builder.where(condition).collect()) == expected
        assert builder.where(condition).count() == total(builder.where(condition)) == 1
    for link_id in (Tagged.id, "tagged.id"):
        rows = builder.select(Tag.id, link_id).where(Tagged.id > 0).orderby(Tagged.id).execute()
        assert rows.column(Tagged.id) == [1, 2, 3]
    kind = Comment.on(Comment.article == Tagged.article)
    assert names(Tag.select(Tag.ALL, left=kind).join("articles").where(Comment.text == "a").collect()) == [
        "blue",
        "red",
    ]
    # when where() ties a link row to the record, the relationship uses that link row
    assert related(Tag.where(Tagged.tag == Tag.id).join("articles"), "articles") == {
        name: articles for name, articles in ARTICLES.items() if articles
    }
    # a condition that can't be split stays in one join
    where_one = Tag.join(
        "either", condition=lambda tag, a: (Tagged.tag == tag.id) | (a.id == Tagged.article) & (tag.id < 0)
    )
    assert "red" in names(where_one.where(Tagged.tag == 1).collect())


def test_joins_that_start_at_a_link_table(db: TypeDAL) -> None:
    """Following a link to its tag returns all articles for the tag, including the article on that link."""
    for method in ("left", "inner"):
        for relation in ("articles", "either"):
            rows = Tagged.join(f"tag.{relation}", method=method).orderby(Tagged.id).collect()
            assert [names(getattr(row.tag, relation)) for row in rows] == [["one"], ["one", "two"], ["one", "two"]]


def test_common_filters_of_a_link_table(db: TypeDAL) -> None:
    Tagged.where(article=1, tag=2).update(hidden=True)
    Tagged._table._common_filter = lambda query: Tagged.hidden == False  # noqa: E712
    visible = {"red": ["one"], "blue": ["two"], "unused": []}
    assert related(Tag.join("articles"), "articles") == visible
    assert related(Tag.join("articles", method="inner"), "articles") == {"red": ["one"], "blue": ["two"]}
    assert related(Tag.join("either", "articles"), "articles") == visible

    def unfiltered(tag: t.Any, article: t.Any) -> t.Any:
        query = (Tagged.tag == tag.id) & (article.id == Tagged.article)
        query.ignore_common_filters = True
        return query

    everything = Tag.join("articles", condition=unfiltered)
    assert related(everything, "articles") == ARTICLES
    # the relationship returns the same results even if the rest of the query uses the link table
    assert related(everything.orderby(Tagged.id), "articles") == ARTICLES


def test_subselects_next_to_a_link_table(db: TypeDAL) -> None:
    ones = Article.where(title="one").select(Article.id)
    for one in (ones, db(Article.title == "one")._select(Article.id), [1], db.sql_expression("1 = 1")):

        def condition(tag: t.Any, article: t.Any) -> t.Any:
            linked = (Tagged.tag == tag.id) & (Tagged.article == article.id)
            return linked & (one if one is not ones and not isinstance(one, (str, list)) else article.id.belongs(one))  # noqa: B023

        found = related(Tag.join("articles", condition=condition), "articles")
        assert found["red"] == ["one"] and found["unused"] == []


# --- select(join=..., left=...) ---


def test_joins_of_select_next_to_relationships(db: TypeDAL) -> None:
    commented = Article.select(Article.ALL, join=Comment.on(Comment.article == Article.id))
    for method in ("left", "inner"):
        builder = commented.join("tags").join("main", method=method)
        assert names(builder.collect()) == ["one", "three"] if method == "left" else ["one"]
        assert [names(page) for page in commented.join("main", method=method).orderby(Article.id).chunk(1)] == [
            ["one"],
            ["three"],
        ]
    # the rest of the query can reference the table joined by `left`
    ordered = Article.select(Article.ALL, left=Comment.on(Comment.article == Article.id)).join("main")
    assert names(ordered.where(Comment.text == "c").collect()) == ["three"]
    assert [row.title for row in ordered.orderby(~Comment.text, Article.id).where(Comment.id > 0).collect()] == [
        "three",
        "one",
    ]


def test_joins_of_select_that_need_a_relationship(db: TypeDAL) -> None:
    on = Comment.on(Comment.article == Article.id)
    left = Tag.select(Tag.ALL, left=on).join("articles")
    assert related(left, "articles") == ARTICLES
    assert names(left.where(Comment.text == "a").collect()) == ["blue", "red"]
    assert left.where(Comment.text == "a").count() == 2
    for method in ("left", "inner"):
        # an inner join that depends on a left join drops rows with no match in the left join
        inner = Tag.select(Tag.ALL, join=on).join("articles", method=method)
        assert related(inner, "articles") == {"red": ["one"], "blue": ["one"]}
        assert inner.count(distinct=Tag.id) == total(inner) == 2 and inner.exists()


def test_a_table_in_select_and_in_a_relationship(db: TypeDAL) -> None:
    builder = Article.select(Article.ALL, join=Tag.on(Tag.id == Article.main))
    for relation in ("tags", "plain_tags"):
        assert related(builder.join(relation), relation) == {"one": ["blue", "red"], "three": []}
    linked = Article.select(Article.ALL, left=Tagged.on(Tagged.article == Article.id))
    assert related(linked.join("plain_tags"), "plain_tags") == TAGS


def test_joins_of_select_about_other_tables(db: TypeDAL) -> None:
    """Referencing the tag table without joining it would create a cross join."""
    about_tags = Article.select(Article.ALL, left=Tagged.on(Tagged.tag == Tag.id))
    with pytest.raises(AliasedTableMismatchError, match="multiple aliases"):
        Tag.select(Tag.ALL, left=Comment.on(Comment.article == Article.id)).join("articles", "either").collect()
    with pytest.raises(ImplicitCrossJoinError, match="tag"):
        about_tags.join("comments").collect()
    assert len(about_tags.join("comments").cross_join(Tag).collect()) == 3
    assert len(about_tags.join("comments").where(Tag.id == Article.main).collect()) == 2


def test_whole_tables_in_select(db: TypeDAL) -> None:
    for table in (Comment, db.comment, [Comment], [db.comment]):
        assert names(Article.select(Article.ALL, join=table).collect()) == ["one", "three", "two"]


def test_joins_are_in_the_order_they_need_each_other(db: TypeDAL) -> None:
    first, second = Tagged.on(Tagged.article == Article.id), Tag.on(Tag.id == Tagged.tag)
    assert _in_order([second, first]) == [first, second] and _in_order([first, second]) == [first, second]
    circle = Tagged.on(Tagged.tag == Tag.id)
    assert _in_order([circle, second]) == [circle, second]
    assert _in_order([second, db.tagged]) == [db.tagged, second]


# --- select() with a join ---


def test_unrelated_fields_next_to_a_join(db: TypeDAL) -> None:
    for builder in (Article.select(Article.id, Comment.text), Article.select(Article.ALL, Comment.ALL)):
        with pytest.raises(ImplicitCrossJoinError):
            builder.collect()
        with pytest.raises(ImplicitCrossJoinError):
            builder.join("main").collect()
        assert len(builder.join("main").cross_join(Comment).execute()) == 9
        assert len(builder.join("main", "comments").collect()) == 3  # the selected fields come from the relationship


# --- counts ---


def test_counts_of_joins_in_select(db: TypeDAL) -> None:
    on = Comment.on(Comment.article == Article.id)
    inner, left = Article.select(join=on), Article.select(left=on)
    assert (inner.count(), inner.count(distinct=Article.id), inner.count(distinct=Comment.text)) == (3, 2, 3)
    assert not inner.where(id=2).exists() and inner.where(id=1).exists()
    # count() includes the left join only when the query uses it, just as with a left-joined relationship
    assert (left.count(), left.where(Comment.text != None).count()) == (3, 3)  # noqa: E711
    assert left.where(Comment.id == None).count() == 1  # noqa: E711
    # pagination counts the rows returned by the select
    assert total(inner) == len(inner.execute()) == 3 and total(left) == len(left.execute()) == 4
    assert total(Article.where(id=1)) == 1


def test_counts_of_groups(db: TypeDAL) -> None:
    groups = Article.select(Article.score).groupby(Article.score)
    assert groups.count() == groups.count(distinct=True) == len(groups.execute()) == 2
    several = groups.having(Article.id.count() > 1)
    assert several.count() == len(several.execute()) == 1 and several.exists()
    nothing = groups.having(Article.id.count() > 5)
    assert nothing.count() == len(nothing.execute()) == 0 and not nothing.exists()
    with pytest.raises(ValueError, match="count"):
        groups.count(distinct=Article.title)

    by_id = Article.select(Article.id).groupby(Article.id)
    assert (total(by_id), total(by_id.having(Article.id > 1))) == (3, 2)
    assert by_id.paginate(limit=2, page=2).pagination["has_next_page"] is False
    assert Article.where(id=1).cross_join(Tag).groupby(Tag.id).count() == 3
    assert "HAVING" in several._count()


def test_counts_of_groups_with_relationships(db: TypeDAL) -> None:
    per_article = Article.join("comments").groupby(Article.id)
    many = per_article.having(Comment.id.count() > 1)
    assert (per_article.count(), many.count(), total(per_article), total(many)) == (3, 1, 3, 1)
    inner = Article.join("comments", method="inner").groupby(Article.id)
    assert (inner.count(), total(inner)) == (2, 2)
    # `having` accounts for every join, even joins the rest of the query doesn't reference
    if db._adapter.dbengine == "sqlite":  # the other databases don't accept relationship columns alongside `groupby`
        by_rows = Article.join("comments").groupby(Article.id).having(Article.id.count() > 1)
        assert [row.title for row in by_rows.paginate(limit=5)] == ["one"]


def test_counts_of_distinct_rows(db: TypeDAL) -> None:
    scores = Article.select(Article.score, distinct=True)
    assert scores.count() == len(scores.execute()) == 2
    assert scores.count(distinct=Article.title) == 3
    assert total(scores) == 3  # collect() always selects the id
    named = Article.select(Article.score, Article.score.with_alias("other"), distinct=True)
    assert named.count() == 2
    for text in ("UPPER(article.title) AS up", "UPPER(article.title)", "article.title"):
        assert Article.select(text, distinct=True).count() == 3
        assert total(Article.select(text, Article.id, join=Comment.on(Comment.article == Article.id))) == 3
    assert Article.select(distinct=True, limitby=(0, 1), orderby=Article.id).count() == 3
    assert Article.join("comments").select(distinct=True).count() == 3


# --- rows, records and models ---


def test_find_and_exclude_without_a_match(db: TypeDAL) -> None:
    rows = Article.collect()
    assert len(rows.find(lambda row: row.id > 5)) == len(rows.exclude(lambda row: row.id > 5)) == 0
    assert len(rows) == 3
    assert names(rows.find(lambda row: row.id == 1)) == ["one"]
    assert names(rows.exclude(lambda row: row.id == 1)) == ["one"] and len(rows) == 2
    assert names(TypedRows(db(Article.id < 3).select(), Article)) == ["one", "two"]
    nothing = Article.where(id=9).collect()
    assert len(nothing.find(lambda row: True)) == len(nothing.exclude(lambda row: True)) == 0


def test_nested_relationships_in_the_cache(db: TypeDAL) -> None:
    if db._adapter.dbengine != "sqlite":
        pytest.skip("one database is enough: this is about the stored records")
    builder = Tag.join("articles.comments").orderby(Tag.id).cache()
    fresh = builder.collect()
    assert fresh.metadata["cache"]["status"] == "fresh"
    cached = builder.collect()
    assert cached.metadata["cache"]["status"] == "cached"
    assert [related_names(tag) for tag in cached] == [related_names(tag) for tag in fresh]
    article = cached.first().articles[0]
    assert isinstance(article.comments[0], Comment)
    again = dill.loads(dill.dumps(article))  # the loaded record can be serialized again
    assert names(again.__dict__["comments"]) == names(article.comments)
    # as_dict() stays the same: it doesn't include nested relationships
    assert fresh.first().articles[0].as_dict().keys() == Article(1).as_dict().keys()


def test_relationship_with_the_name_of_a_table(dal_sql: TypeDAL) -> None:
    class Hero(TypedTable):
        name: str
        sidekick = relationship("Sidekick", lambda hero, sidekick: hero.id == sidekick.hero, lazy="allow")
        partner = relationship("Sidekick", lambda hero, sidekick: hero.id == sidekick.hero, lazy="allow")

    class Team(TypedTable):
        hero: Hero

    dal_sql.define(Hero)
    hero_without = Hero.insert(name="alone")
    assert hero_without.name == "alone"

    class Sidekick(TypedTable):
        name: str
        hero: Hero

    dal_sql.define(Sidekick)
    dal_sql.define(Team)
    try:
        hero = Hero.insert(name="hero")
        Sidekick.insert(name="helper", hero=hero.id)
        Team.insert(hero=hero.id)
        for found in (Hero(hero.id), Hero.where(id=hero.id).first(), Team.join("hero").first().hero):
            assert isinstance(found.sidekick, Sidekick) and found.sidekick.name == found.partner.name == "helper"
            # pydal still adds lazy sets for other tables, and the underlying row keeps the sidekick lazy set
            assert isinstance(found.team, LazySet) and isinstance(found._row.sidekick, LazySet)
        assert Hero(hero_without.id).sidekick is None
        assert Hero.select(Hero.name).where(id=hero.id).execute().first().name == "hero"
        named = dal_sql(Hero.id == hero.id).select().first()
        named["sidekick"] = "other"  # only the lazy set added by pydal is omitted
        assert Hero(named).sidekick == "other"
        assert Hero.join("sidekick").where(id=hero.id).first().sidekick.name == "helper"
    finally:
        dal_sql.rollback()
        for model in (Team, Sidekick, Hero):
            model.drop()
        dal_sql.commit()


def test_names_that_a_model_does_not_have(dal_sqlite: TypeDAL) -> None:
    class Typo(TypedTable):
        title: str

    for prepare in (lambda model: None, dal_sqlite.define):
        prepare(Typo)
        assert not hasattr(Typo, "titel") and getattr(Typo, "titel", 1) == 1
        with pytest.raises(AttributeError, match="titel"):
            Typo.titel

    assert Typo.title is dal_sqlite.typo.title and Typo._tablename == "typo"
    with pytest.raises(AttributeError):
        Typo.where(lambda row: row.titel != "a")


def test_redeclared_fields(dal_sqlite: TypeDAL) -> None:
    class Base(TypedTable):
        name: str
        score = TypedField(int, default=1)
        note: str
        internal = TypedField(str, readable=False, notnull=False)
        plain = TypedField(str, default="base")
        own = relationship(list["Base"], lambda a, b: a.id == b.id)

    class Middle(Base):
        name: str | None
        own = relationship(list["Base"], lambda a, b: a.id != b.id)

    class Child(Middle):
        extra: str | None
        score = TypedField(int, default=2)
        note: int
        plain: int | None

    dal_sqlite.define(Base)
    dal_sqlite.define(Middle)
    dal_sqlite.define(Child)
    child = dal_sqlite.child
    assert (child.name.notnull, child.score.default, child.note.type) == (False, 2, "integer")
    assert (child.plain.type, child.plain.default, child.internal.readable) == ("integer", None, False)
    assert Child.score.default == 2 and Base.score.default == 1
    assert Child._relationships["own"].condition is vars(Middle)["own"].condition
    row = Child.insert(note=3)
    assert (row.score, row.note, row.plain) == (2, 3, None)
    assert copy.copy(Child.score).default == 2


def test_redeclared_relationships(dal_sqlite: TypeDAL) -> None:
    class Owner(TypedTable):
        name: str

    class Shared:
        owner = relationship(Owner, lambda row, owner: owner.id == 1, join="left")
        label = relationship(Owner, lambda row, owner: owner.id == 1, join="left")
        main = relationship(Owner, lambda row, owner: owner.id == 1, join="left")

    class Owned(TypedTable, Shared):
        owner: Owner
        label: str

    dal_sqlite.define(Owner)
    dal_sqlite.define(Owned)
    Owner.bulk_insert([{"name": "first"}, {"name": "second"}])
    Owned.insert(owner=2, label="text")
    assert Owned._relationships.keys() == {"owner", "main"}
    row = Owned.join().first()
    assert (row.owner.name, row.main.name, row.label) == ("second", "first", "text")


def test_once_hooks(dal_sql: TypeDAL) -> None:
    class Hooked(TypedTable):
        name: str

    dal_sql.define(Hooked)
    try:
        calls: list[str] = []
        Hooked.before_insert_once(lambda row: calls.append("once before"))
        Hooked.before_insert(lambda row: calls.append("before"))
        Hooked.after_insert_once(lambda row, row_id: calls.append("once after"))
        Hooked.after_insert(lambda row, row_id: calls.append("after"))
        waiting = list(dal_sql.hooked._after_insert)

        Hooked.bulk_insert([{"name": "a"}, {"name": "b"}])
        assert sorted(calls) == ["after", "after", "before", "before", "once after", "once before"]
        # a hook that already ran does nothing if called from the old list and doesn't block the fast path
        assert waiting[0](None, None) is None
        del dal_sql.hooked._after_insert[:]
        Hooked.after_insert_once(lambda row, row_id: calls.append("last"))
        assert not _only_cache_hooks(dal_sql.hooked)
        Hooked.insert(name="c")
        assert calls[-1] == "last" and _only_cache_hooks(dal_sql.hooked)

        Hooked.before_update_once(lambda rows, row: calls.append("once update"))
        Hooked.before_update(lambda rows, row: calls.append("update"))
        for _ in range(2):
            Hooked.where(name="c").update(name="c")
        assert calls[-3:] == ["once update", "update", "update"]
    finally:
        dal_sql.rollback()
        Hooked.drop()
        dal_sql.commit()


def test_setup_leaves_settings_of_the_environment_alone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("TYPEDAL_DATABASE=postgres://user:from-env@host/name\n")
    toml = tmp_path / "pyproject.toml"
    toml.write_text(
        '[tool.typedal]\nfolder = "databases"\ninput = "models.py"\noutput = "migrations.py"\n'
        'typescript_output = "types.ts"\n'
    )
    result = CliRunner().invoke(cli.app, ["setup", "--minimal"])
    assert result.exit_code == 0, result.output
    written = tomli.loads(toml.read_text())["tool"]["typedal"]
    assert "from-env" not in toml.read_text() and "database" not in written and "dialect" not in written
    assert (written["folder"], written["input"]) == ("databases", "models.py")

    # setup preserves the database value already in the file
    toml.write_text(toml.read_text().replace("[tool.typedal]", '[tool.typedal]\ndatabase = "sqlite://own.db"'))
    assert CliRunner().invoke(cli.app, ["setup", "--minimal"]).exit_code == 0
    assert tomli.loads(toml.read_text())["tool"]["typedal"]["database"] == "sqlite://own.db"
