# 3. Building Queries

Insert, update and delete work basically the same as in pydal. Select can be done in the same way, but TypeDAL 2.0 also
introduces the Query Builder, which provides a more modern abstraction to query your data.

## Insert

```python
# pydal:
db.person.insert(name="Bob")

# typedal:
Person.insert(name="Bob")

# insert multiple rows at once (returns TypedRows[Person]):
Person.bulk_insert([{"name": "Bob"}, {"name": "Alice"}])
```

Where pydal returns the ID of the newly inserted row, TypeDAL will return a Person instance.

`bulk_insert()` inserts multiple rows and returns a `TypedRows` set of the new instances. On PostgreSQL and SQLite 3.35+, it batches plain inserts in `INSERT ... RETURNING *` statements instead of using PyDAL's row-by-row loop. See [Performance and fast paths](./10_advanced_apis.md#performance-and-fast-paths) for fallback rules.

## Select

A Query Builder can be initialized by calling one of these methods on a TypedTable class:

- where
- select
- join
- groupby
- having
- cache

e.g. `Person.where(...)` -> `QueryBuilder[Person]`

These may also be called without any arguments, which is useful to start a builder that is filled in conditionally:

```python
builder = Person.where()  # no conditions yet

if only_active:
    builder = builder.where(active=True)

builder.collect()
```

Once a builder does have settings, calling `where()`, `select()` or `permissions()` without arguments has no effect:
the same builder is returned unchanged, together with a `NoopQueryWarning`. So
`Person.where(active=True).select().collect()` should simply drop the `.select()`.

The query builder uses the builder pattern, so you can keep adding to it (in any order) until you're ready to get the
data:

```python
builder = Person
.where(Person.id > 0)
.where(Person.id < 99, Person.id == 101)  # id < 99 OR id == 101
.select(Reference.id, Reference.title)
.join('reference')
.select(Person.ALL)

# final step: actually runs the query:
builder.paginate(limit=5, page=2)

# to get the SQL (for debugging or subselects), you can use:
builder.to_sql()
```

```sql
SELECT "person".*
     , "reference"."id"
     , "reference"."title"
    FROM "person"
       , "reference"
    WHERE (("person"."id" IN (SELECT "person"."id"
                                  FROM "person"
                                  WHERE ((("person"."id" > 0)) AND
                                         (("person"."id" < 99) OR ("person"."id" = 101)))
                                  ORDER BY "person"."id"
                                  LIMIT 1 OFFSET 0))
        AND ("person"."reference" = "reference"."id"));
```

### where

In pydal, this is the part that would be in `db(...)`.
Can be used in multiple ways:

- `.where(query)` -> with a direct query such as `query = (Table.id == 5)`
- `.where(lambda table: table.id == 5)` -> Use a lambda to return a query condition. Return `None` to omit the
  condition.
- `.where(id=5)` -> via keyword arguments
- `.where({"id": 5})` -> via a dictionary (equivalent to keyword args)
- `.where(Table.field)` -> with a Field directly, checks if field is not null

> **BREAKING after 6.1.4:** `.where()` uses the lambda's return value unless it is `None`.
> - `False` matches no rows. It used to be ignored, so `lambda row: flag and row.x == 1` returned every row when `flag`
>   was `False`. Use `lambda row: row.x == 1 if flag else None` to apply the filter only when `flag` is set.
> - Any other value that isn't a condition raises a `ValueError`. An empty string, `0` or an empty list used to be
>   ignored, as in `lambda row: search and row.name == search`. A string with SQL used to work. Use
>   `db.sql_expression()` for that.

When using multiple `.where()` calls, they will be ANDed together:
`.where(lambda table: table.id == 5).where(active=True)` equals `(table.id == 5) & (table.active == True)`

When passing multiple arguments to a single `.where()`, they will be ORed:
`.where({"id": 5}, {"id": 6})` equals `(table.id == 5) | (table.id == 6)`

### select

Here you can enter any number of fields as arguments: database columns by name ('id'), by field reference (Table.id),
other (e.g. Table.ALL), or Expression objects.

```python
Person.select("id", Person.name, Person.ALL)  # defaults to Person.ALL if select is omitted.
```

You can also specify extra options as keyword arguments. Supported options are: `orderby`, `groupby`, `limitby`,
`distinct`, `having`, `orderby_on_limitby`, `join`, `left`, `cache`, see also
the [web2py docs](http://www.web2py.com/books/default/chapter/29/06/the-database-abstraction-layer#orderby-groupby-limitby-distinct-having-orderby_on_limitby-join-left-cache).

```python
Person.select(Person.name, distinct=True)
```

If you only want a list of name strings (in this example) instead of Person instances, you could use the column() method
instead:

```python
Person.column(Person.name, distinct=True)
```

You can use `.orderby(*fields)` as an alternative to `select(orderby=...)`:

```python
Person.where(...).orderby(~Person.name, "age")
```

`.orderby()` accepts field references (`Table.field` or `"field_name""`), reverse ordering (`~Table.field`), or the
literal `"<random>"`. Multiple field references can be passed (except when using `<random>`).

#### Raw SQL Expressions

For complex SQL that can't be expressed with field references, use `sql_expression()`:

```python
# Simple arithmetic
expr = db.sql_expression("age * 2")
Person.select(expr)

# Safe parameter injection with t-strings (Python 3.14+)
min_age = 21
expr = db.sql_expression(t"age >= {min_age}", output_type="boolean")
Person.where(expr).collect()

# Positional arguments
expr = db.sql_expression("age > %s AND status = %s", 18, "active", output_type="boolean")
Person.where(expr).collect()

# Named arguments
expr = db.sql_expression(
    "EXTRACT(year FROM %(date_col)s) = %(year)s", date_col="created_at", year=2023, output_type="boolean"
)
Person.where(expr).collect()
```

Expressions can be used in `where()`, `select()`, `orderby()`, and other query methods.

> **BREAKING after 6.1.4:** TypeDAL wraps a raw expression in parentheses when combining it with other conditions.
> `.where(owner=1).where(db.sql_expression("a OR b"))` now means `owner = 1 AND (a OR b)`. The same applies to
> `update()`, `delete()`, `condition_and=` and `db(query & expression)`. It used to mean `(owner = 1 AND a) OR b`. The
> generated SQL text changes too.

### join

Include relationship fields in the result.

`fields` can be names of Relationships on the current model.
If no fields are passed, all will be used.

By default, the `method` defined in the relationship is used.
This can be overwritten with the `method` keyword argument (left or inner)

```python
Person.join("articles", method="inner")  # will only yield persons that have related articles
```

Every relationship nested under a left join is a left join too, whatever its own method is. For example,
`Person.join("articles.main_tag")` keeps persons without articles.

`condition_and` adds a condition to a join. For a relationship path, it applies to the last relationship and receives
that relationship's two tables. `condition` replaces the relationship's condition. Either argument can also be a query.
In that case, a plain table reference refers to the joined table:

```python
Person.join("articles", condition_and=lambda person, article: article.published == True)
Person.join("articles", condition_and=Article.published == True)  # the same
Person.join("articles.comments", condition_and=lambda article, comment: comment.approved == True)
```

Joining a relationship again combines its nested relationships with those from the earlier join and keeps any options
you omit. A second `condition_and` replaces the first.

```python
published = Person.join("articles", method="inner", condition_and=Article.published == True)
published.join("articles.comments")  # still an inner join, with only published articles
```

You can combine `select(join=..., left=...)` with relationships. In the join conditions, a plain table reference refers
to the table joined through the relationship, as in `where()`. If several relationships join the same table, TypeDAL
raises `AliasedTableMismatchError`.

> **BREAKING after 6.1.4:** TypeDAL now applies all joins and join options that you ask for, so queries can return
> different rows. Before:
>
> - `join(method=..., condition_and=...)` ignored both arguments when you omitted the relationship names.
> - `condition_and` was ignored for relationships with `on=`. For `"articles.comments"`, it applied to the articles
>   instead of the comments.
> - A query as `condition` combined every row with every other row, and a query as `condition_and` was ignored.
> - Joining a relationship again dropped its earlier nested relationships and options.
> - An inner join nested under a left join combined every row with every other row or raised `ImplicitCrossJoinError`.
> - `select(left=...)` was ignored next to any joined relationship, and `select(join=...)` next to a relationship with
>   an inner join.
> - Selecting fields from an unrelated table next to a `join()` did not raise an `ImplicitCrossJoinError`.

For more details about relationships and joins, see [4. Relationships](./4_relationships.md).

### cross_join

Since 6.0, a query that mentions a table without relating it to the rest of the query raises
`ImplicitCrossJoinError` instead of silently producing a `CROSS JOIN` (every row combined with every other row).
This catches a common mistake: filtering on a table that isn't joined.

```python
from typedal.exceptions import ImplicitCrossJoinError

Person.where(Article.title == "Hello")  # raises ImplicitCrossJoinError when the query is built
Person.select(Person.ALL, Article.ALL)  # same: nothing relates article to person

# fine, the comparison links the two tables:
Person.where(Person.id == Article.author)
# also fine: any comparison mentioning both tables counts as a link
Person.where((Person.age + Article.word_count) > 1000)
```

If you really want a cross join, ask for it explicitly with `cross_join()`.
Tables reached through a cross-joined table are accepted too:

```python
Person.cross_join(Color)  # every person combined with every color
Person.cross_join(Article).where(Article.id == Comment.article)  # comment is linked via article
```

A relationship join puts the related table in the SQL under an alias. Filtering or ordering on that table
(`where()`, `orderby()`, `groupby()`, `having()`) is pointed at the alias when the query runs, so it doesn't matter
whether `where()` comes before or after `join()`, or whether the builder is returned and extended somewhere else:

```python
Person.join("articles", method="inner").where(Article.published == True)
Person.where(Article.published == True).join("articles", method="inner")  # the same query
```

Like `condition_and`, this filters the joined rows too: each person comes back with only their published articles.
On a left join it also drops the persons without a matching article, and `where(Article.id == None)` finds the persons
without any. Pagination and `count()` take the filter into account.

When the same table is joined more than once, `Article` alone is ambiguous and raises `AliasedTableMismatchError`
(a subclass of `ImplicitCrossJoinError`). Pick the join with extra lambda arguments, named after the relationship
(a nested one as `parent__child`, or just `child` when that name is unique). These are resolved when the query runs,
so they can also come before the `join()`:

```python
builder = Article.join("writer").join("reviewer")  # both relationships to Author
builder.where(Author.name == "ann")  # raises: author is joined as 'writer' and as 'reviewer'
builder.where(lambda article, reviewer: reviewer.name == "ann")
```

`delete()` and `update()` ignore joins, so they refuse a builder with such a lambda.

> **BREAKING after 6.1.4:** the query builder's `delete()` and `update()` affect only the rows selected by `limitby` in
> `orderby` order. These are the same rows `collect()` returns, so inner joins affect which rows fall within the limit.
> Previously, both methods ignored the limit and affected every matching row. A builder with `groupby` or `having`
> raises a `ValueError` because neither applies to writes. `_delete()` and `_update()` also select row IDs when a limit
> is set.

If you want a second, independent copy of a joined table, `cross_join(Article)` makes it explicit: the table name
then means that copy, not the joined one.

### groupby & having

Group query results by one or more fields, typically used with aggregate functions like `count()`, `sum()`, `avg()`,
etc.
Use `having` to filter the grouped results based on aggregate conditions.

```python
# Basic grouping: count articles per author
Article.select(Article.author, Article.id.count().with_alias("article_count"))
.groupby(Article.author)
.collect()

# Group by multiple fields
Sale.select(Sale.product, Sale.region, Sale.amount.sum().with_alias("total"))
.groupby(Sale.product, Sale.region)
.collect()

# Filter groups with having: only authors with more than 5 articles
Article.select(Article.author, Article.id.count().with_alias("article_count"))
.groupby(Article.author)
.having(Article.id.count() > 5)
.collect()

# Can be chained in any order
School.groupby(School.id)
.having(Team.id.count() > 0)
.select(School.id, Team.id.count())
.collect()
```

### cache

```python
# all dependencies:
Person.cache()
# specific dependencies:
Person.cache(Person.id).cache(Article.id).join()
# same as above:
Person.cache(Person.id, Article.id).join()
# add an expire datetime:
Person.cache(expires_at=...)
# add an expire date via ttl (in seconds or timedelta):
Person.cache(ttl=60)
```

Queries can be cached using the `.cache` operator. Cached rows are saved using `dill` in the `typedal_cache` table.
It keeps track of dependencies to other tables. By default, this is all selected `id` columns (including joins).
`collect_into(..., init=...)` always runs the query, since the effect of `init` can't be cached.

You can specify specific id columns if you only want to have the cache depend on those.
When some of the underlying data changes, the cache entry is invalidated and the data will be loaded fresh from the
database when the query is next executed. When an `expire_at` or `ttl` is provided, data is also invalidated after that
time.

```python
@db.define(cache_dependency=False)
class ...
```

To support cache invalidation, TypeDAL adds `after_insert`, `after_update`, and `before_delete` hooks to your tables.
When no cache entries depend on a table, writes to that table skip the delete that invalidates those entries. You can
disable these hooks by passing `cache_dependency=False` to `db.define`. Disabling the hooks may break some caching
features.

**Note:** For caching function results (instead of just query results),
see [9. Function Memoization](./9_memoization.md).

### permissions

TypeDAL lets you override permissions on a query builder without changing the underlying table definition.
This is useful when a query should be more restrictive or more permissive than the model defaults.

```python
# deny reads for this query
restricted = Article.permissions(read=False).where(id=1)

# allow a write operation only for this chain
Article.where(id=1).permissions(update=True, delete=False).update(title="New title")
```

The same method is available on `TypedTable` as a convenience wrapper:

```python
Article.permissions(read=False).where(id=1).collect()
```

Permissions merge across the table definition and the query chain, with the most restrictive value winning.
Supported flags are `read`, `insert`, `update`, and `delete`.

### Collecting

The Query Builder has a few operations that don't return a new builder instance:

- count: get the number of rows this query matches. With `groupby`, count the groups that pass `having`. With
  `select(..., distinct=True)`, count distinct rows. The count includes a left join only when the query uses it.
- collect: get a TypedRows result set of items matching your query, possibly with relationships loaded (if .join was
  used). TypedRows is almost the same as
  pydal [Rows](http://www.web2py.com/books/default/chapter/29/06/the-database-abstraction-layer#select), except they can
  be indexed by ID instead of a list index (e.g. `rows[15]` to get the row with ID 15)
- paginate: this works similarly to `collect`, but returns a PaginatedRows instead, which has a `.next()`
  and `.previous()` method to easily load more pages.
- chunk: iterate over the query results in `TypedRows` batches of a fixed size. Each batch is loaded separately, so this
  is useful when the complete result set should not be held in memory at once.
- collect_into: instantiate rows as another TypedTable model that is unbound or bound to the same table.
- collect_or_fail: where `collect` may return an empty result, this variant will raise an error if there are no results.
- execute: get the raw rows matching your query as returned by pydal, without entity mapping or relationship loading.
  Useful for subqueries or when you need lower-level control.
- first: get the first entity matching your query, possibly with relationships loaded (if .join was used)
- first_or_fail: where `first` may return an empty result, this variant will raise an error if there are no results.
- to_sql: get the SQL string that would run, useful for debugging, subqueries and other advanced SQL operations.
- update: instead of selecting rows, update those matching the current query (see [Update](#update))
- delete: instead of selecting rows, delete those matching the current query (see [Delete](#delete))

Additionally, you can directly call `.all()`, `.collect()`, `.count()`, `.first()` on a model (e.g. `User.all()`).

> **BREAKING after 6.1.4:** `count()`, `exists()` and the totals from `paginate()` take `groupby`, `having`, `distinct`
> and the joins in `select(join=..., left=...)` into account. They used to ignore these options.
> `count(distinct=<field>)` together with `groupby` or `having` raises a `ValueError`.
>
> `rows.find()` and `rows.exclude()` return no rows when nothing matches. They used to return all of them.

#### Chunking and windowed iteration

Use `chunk()` when you want to process a large result set in batches:

```python
from typedal import TypedRows


def send_article_batch(batch: TypedRows[Article]) -> None:
    print(len(batch))  # with 250 published articles, prints 100, 100, 50


for batch in Article.where(Article.published == True).chunk(100):
    send_article_batch(batch)
```

`chunk_size` is the maximum number of rows in each `TypedRows[Article]` batch. The query is paginated repeatedly until
an empty batch is returned. For example, with 250 matching articles and `chunk(100)`, the loop receives batches of 100,
100, and 50 rows.
These batching helpers cannot be combined with an existing `limitby`, because that sends mixed signals about whether
the query should return one fixed slice or paginate through the complete result. Use `paginate()` when you need an
explicitly bounded page or offset.
Keep an explicit ordering when the database must return rows in a stable order:

```python
for rows in Article.where(Article.published == True).orderby(Article.id).chunk(100):
    archive(rows)
```

`window()` configures the same batching behavior for normal iteration over a query builder. It yields individual rows
while fetching at most the configured number of rows per database round trip. As with the other query-builder methods,
it can be called directly on a typed table or chained after another query-builder method:

```python
for article in Article.where(Article.published == True).window(100):
    process(article)
```

Without `window()`, iterating a query builder collects the complete result set first.

```python
for article in Article.window(100):
    process(article)
```

Typed-table methods such as `where()`, `select()`, and `window()` are convenience delegates that create or extend a
`QueryBuilder`. A database field with the same name takes precedence over such a delegate on the typed table. For
example, if `Article` has a field called `window`, use the query-builder form explicitly:

```python
from typedal import QueryBuilder

for article in QueryBuilder(Article).window(100):
    process(article)
```

#### collect_into example

Use `collect_into` when you want a different model shape for the same table.
If no explicit `.select(...)` is provided, TypeDAL defaults to fields declared on the target model.

```python
@db.define()
class User(TypedTable):
    id: int
    email: str
    password_hash: str
    is_active: bool


class PublicUser(TypedTable):
    id: int
    email: str
    is_active: bool
    profile_url: str | None = None


def enrich_profile_url(row: PublicUser, _raw):
    row.profile_url = f"/users/{row.id}"


rows = User.where(is_active=True).collect_into(
    PublicUser,
    # note: `init` is optional:
    init=enrich_profile_url,
)
row = rows.first()

assert isinstance(row, PublicUser)
assert "password_hash" not in row
```

With `.cache()`, `init` runs only for rows fetched from the database. The cache stores the rows as `init` left them.

> **BREAKING after 6.1.4:** a target that isn't defined on a database itself uses the database it was last used with.
> You can use such a target for the same table on several databases. `View.where()` and `View.count()` use the most
> recent database. They used to keep using the first one. Using a model from another database as a target raises a
> `ValueError`. `update_record_async()` and `delete_record_async()` always use the database that the row came from.

## Update

```python
# pydal:
db(db.person.id == "Old Name").update(name="New Name")

row = db.person(4)
row.update_record(name="New Name")

# typedal:
Person.where(id="Old Name").update(name="New Name")  # via query builder

person = Person(4)
person.update_record(name="New Name")
```

## Delete

```python
# pydal:
db(db.person.name == "Old Name").delete()

row = db.person(4)
row.delete_record()

# typedal:
Person.where(id="Old Name").delete()  # via query builder

person = Person(4)
person.delete_record()
```

---

Need less-common query patterns (for example, using `QueryBuilder` on old-style pyDAL tables)?
See [10. Advanced APIs](./10_advanced_apis.md).

Calling these from async code? Every execution method has a non-blocking `*_async` twin -
see [11. Async](./11_async.md).
