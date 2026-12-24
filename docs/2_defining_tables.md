# 2. Defining Tables

The syntax for creating a table is very different, but built on the same principles:

```python
from pydal import Field

# pydal:
db.define_table("my_table", Field("my_field"))
```

```python
from typedal import TypedTable, TypedField


# typedal:
@db.define()
class MyTable(TypedTable):
    my_field: TypedField[str]  # or just `my_field: str`
```

In this example, pydal's `Field('my_field')` implicitly sets the type to 'string'.
The TypeDAL variant uses Python type annotations and maps these to the right database types.  
The `TypedField[]` annotation is not necessary (at runtime), but improves type hinting and IDE support.

Any keyword arguments you would pass to `db.define_table`, you can also pass to `db.define()`.

### All Types

| pydal                                                | typedal (native python type)                | typedal (using TypedField annotations)                              | typedal (using TypedField)                                            | typedal (using specific Field)                  |
|------------------------------------------------------|---------------------------------------------|---------------------------------------------------------------------|-----------------------------------------------------------------------|-------------------------------------------------|
| `Field('name', 'string')`                            | `name: str`                                 | `name: TypedField[str]`                                             | `name = TypedField(str)`                                              | `name = StringField()`                          |
| `Field('name', 'string', requires=IS_IN_SET([...]))` | `name: Literal["a", "b"]` or `name: MyEnum` | `name: TypedField[Literal["a", "b"]]` or `name: TypedField[MyEnum]` | `name = TypedField(Literal["a", "b"])` or `name = TypedField(MyEnum)` | `name = StringField(requires=IS_IN_SET([...]))` |
| `Field('name', 'text')`                              | ×                                           | ×                                                                   | `name = TypedField(str, type="text")`                                 | `name = TextField()`                            |
| `Field('name', 'blob')`                              | `name: bytes`                               | `name: TypedField[bytes]`                                           | `name = TypedField(bytes)`                                            | `name = BlobField()`                            |
| `Field('name', 'boolean')`                           | `name: bool`                                | `name: TypedField[bool]`                                            | `name = TypedField(bool)`                                             | `name = BooleanField()`                         |
| `Field('name', 'integer')`                           | `name: int`                                 | `name: TypedField[int]`                                             | `name = TypedField(int)`                                              | `name = IntegerField()`                         |
| `Field('name', 'double')`                            | `name: float`                               | `name: TypedField[float]`                                           | `name = TypedField(float)`                                            | `name = DoubleField()`                          |
| `Field('name', 'decimal(n,m)')`                      | `name: decimal.Decimal`                     | `name: TypedField[decimal.Decimal]`                                 | `name = TypedField(decimal.Decimal)`                                  | `name = DecimalField(n=n, m=m)`                 |
| `Field('name', 'date')`                              | `name: datetime.date`                       | `name: TypedField[datetime.date]`                                   | `name = TypedField(datetime.date)`                                    | `name = DateField()`                            |
| `Field('name', 'time')`                              | `name: datetime.time`                       | `name: TypedField[datetime.time]`                                   | `name = TypedField(datetime.time)`                                    | `name = TimeField()`                            |
| `Field('name', 'datetime')`                          | `name: datetime.datetime`                   | `name: TypedField[datetime.datetime]`                               | `name = TypedField(datetime.datetime)`                                | `name = DatetimeField()`                        |
| `Field('name', 'password')`                          | ×                                           | ×                                                                   | `name = TypedField(str, type="password")`                             | `name = PasswordField()`                        |
| `Field('name', 'upload')`                            | ×                                           | ×                                                                   | `name = TypedField(str, type="upload")`                               | `name = UploadField()`                          |
| `Field('name', 'reference <table>')`                 | `name: Table`                               | `name: TypedField[Table]`                                           | `name = TypedField(Table)`                                            | `name = ReferenceField('table')`                |
| `Field('name', 'list:string')`                       | `name: list[str]`                           | `name: TypedField[list[str]]`                                       | `name = TypedField(list[str])`                                        | `name = ListStringField()`                      |
| `Field('name', 'list:integer')`                      | `name: list[int]`                           | `name: TypedField[list[int]]`                                       | `name = TypedField()`                                                 | `name = ListIntegerField()`                     |
| `Field('name', 'list:reference <table>')`            | `name: list[Table]`                         | `name: TypedField[list[Table]]`                                     | `name = TypedField()`                                                 | `name = ListReferenceField('table')`            |
| `Field('name', 'json')`                              | ×                                           | ×                                                                   | `name = TypedField()`                                                 | `name = JSONField()`                            |
| `Field('name', 'bigint')`                            | ×                                           | ×                                                                   | `name = TypedField()`                                                 | `name = BigintField()`                          |
| `Field('name', 'big-id')`                            | ×                                           | ×                                                                   | ×                                                                     | ×                                               |
| `Field('name', 'big-reference')`                     | ×                                           | ×                                                                   | ×                                                                     | ×                                               |
| ×                                                    | ×                                           | ×                                                                   | ×                                                                     | `name = ArrayField(str)` (PostgreSQL only)      |

### PostgreSQL arrays

`ArrayField` stores a list in a native PostgreSQL array (`text[]`, `bigint[]` or `uuid[]`), where `list[str]` and
`list[int]` store one text value such as `|a|b|`:

```python
import uuid

from typedal.fields import ArrayField


@db.define()
class Article(TypedTable):
    tags = ArrayField(str)  # list[str], defaults to []
    scores = ArrayField(int)
    editors = ArrayField(uuid.UUID)
    keywords = ArrayField(str, notnull=False)  # list[str] | None, defaults to None
```

Use it on PostgreSQL when you search in lists on a large table, because those searches can use an index. It's also
easier to work with from SQL and from other programs. Stay with `list[str]` if your models also have to work on another
database: defining a table with an `ArrayField` raises a `NotImplementedError` anywhere else. Other element types than
`str`, `int` and `uuid.UUID` raise a `TypeError`.

Values are stored like PyDAL does for `list:string` and `list:integer`, so your code can stay the same:

- `None` is stored as `NULL` and `[]` as an empty array, and they're read back that way.
- Blank items (`""`, `"  "`) are dropped, but the spaces in `" b "` are kept.
- A single value becomes a list with one item: `tags="news"` stores `["news"]`.

There are a few differences:

- `None` items are dropped, where PyDAL stores the text `"None"`.
- A single `""` is stored as `[]` (PyDAL: `NULL`) and a single `0` as `[0]` (PyDAL: `[]`).
- `validate_and_insert()` and forms also keep `[]` for a nullable field, where PyDAL turns it into `None`.

`typedal migrations.generate` creates `text[]`, `bigint[]` and `uuid[]` columns. When you add a required field to an
existing table, it writes `NOT NULL` without a default, which PostgreSQL refuses if the table has rows. Change that line
to `NOT NULL DEFAULT '{}'`.

See [Searching in lists](./3_building_queries.md#searching-in-lists) for the queries and the index.

#### Migrating from `list:string`

Changing `ListStringField()` to `ArrayField(str)` doesn't convert the column. PyDAL's automatic migrations and
`typedal migrations.generate` both skip it, so write that migration yourself:

```sql
-- list:string to text[]
ALTER TABLE article ALTER COLUMN tags DROP DEFAULT;
ALTER TABLE article ALTER COLUMN tags TYPE text[] USING array_remove(
    regexp_replace(
        regexp_split_to_array(
            substr(tags, 2, greatest(length(tags) - 2, 0)), -- without the outer pipes
            '(?<![|])[|](?![|])' -- a single pipe separates items, a double one is part of an item
        )::text,
        '\u001F?[|][|]\u001F?', '|', 'g' -- PyDAL marks a pipe at the start or end of an item with U+001F
    )::text[],
    '' -- an empty list is stored as ||, which leaves one empty item
);
ALTER TABLE article ALTER COLUMN tags SET DEFAULT '{}';

-- list:integer to bigint[]
ALTER TABLE article ALTER COLUMN scores DROP DEFAULT;
ALTER TABLE article ALTER COLUMN scores TYPE bigint[] USING string_to_array(trim(BOTH '|' FROM scores), '|')::bigint[];
ALTER TABLE article ALTER COLUMN scores SET DEFAULT '{}';

-- optional, see 'Searching in lists'
CREATE INDEX article_tags_idx ON article USING gin (tags);
```

`NULL` stays `NULL`. `ALTER COLUMN ... TYPE` rewrites the table and locks it meanwhile. In the model, change the field to
`ArrayField` in the same release, because the old field can't read the new column.

### Enum fields

TypeDAL supports `enum.Enum` subclasses directly (including `enum.StrEnum` and `enum.IntEnum`):

```python
import enum


class Status(enum.StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"


class Priority(enum.IntEnum):
    LOW = 1
    HIGH = 2


@db.define()
class Article(TypedTable):
    status: Status
    priority: Priority
```

Important constraints and behavior:

- All enum member values in one enum must share the same underlying Python type for DB fields.
  Mixed enums (for example `str` + `int` in one enum class) raise `TypeError` when defining the table.
- Reading rows with invalid enum values in the database does not crash. Those values are returned as
  `typedal.enum_helpers.InvalidEnumValue`, where `.value` is `None`.

### Making a field required/optional

| pydal                                    | typedal (native python type)                                              | typedal (using TypedField annotation)                                                             | typedal (using TypedField)                            | typedal (using specific Field)       |
|------------------------------------------|---------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------|-------------------------------------------------------|--------------------------------------|
| `Field('name', 'string', required=True)` | `name: str`                                                               | `name: TypedField[str]`                                                                           | `name = TypedField(str, required=True)`               | `name = StringField(required=True)`  |
| `Field('name', 'text', required=False)`  | `name: typing.Optional[str]` or  <br/> <code>name: str &#124; None</code> | `name: TypedField[typing.Optional[str]]` or  <br/> <code>name: TypedField[str &#124; None]</code> | `name = TypedField(str, type="text", required=False)` | `name = StringField(required=False)` |

### Table permissions

You can restrict table-level operations when defining a model:

```python
@db.define(permissions={"read": True, "insert": False, "update": True, "delete": False})
class Article(TypedTable):
    title: str
    body: str
```

Permissions are currently available for:

- `read`
- `insert`
- `update`
- `delete`

TypeDAL allows operations by default. Calling a denied operation raises `PermissionError`.
Use permissions to make a table read-only or block reads entirely.

| Operation                                                           | Required permissions                                                   |
|---------------------------------------------------------------------|------------------------------------------------------------------------|
| Join the table from another model or use it in a filter or subquery | `read`                                                                 |
| `bulk_insert()`                                                     | `insert` and `read`                                                    |
| `truncate()`                                                        | `delete`                                                               |
| `import_from_csv_file()`                                            | `insert`, `update` for existing rows, and `delete` with `restore=True` |

PyDAL-style access such as `db.article` and `db(query)` skips permission checks.

### Inheritance

A model or mixin can redeclare an inherited field. The new declaration replaces the entire inherited field, including
options such as `readable=False` and `writable=False`:

```python
class Base(TypedTable):
    name: str
    score = TypedField(int, default=1)


@db.define()
class Child(Base):
    name: str | None  # can be empty here
    score = TypedField(int, default=2)
```

Since 7.0, redeclaring a field also updates its database column, including its type, `notnull`, and `length`.
Repeat `readable=False` or `writable=False` on the new field if you want to keep them.

### Unknown names

Since 7.0, accessing a missing field like `MyTable.no_such_field` raises `AttributeError`.
Use `hasattr(MyTable, name)` or `getattr(MyTable, name, None)` when a field is optional, such as in a shared mixin.

### One model on several databases

If you define `Person` on two databases, `Person.where(...)` uses the database where `Person` was defined last.
Use `db1.person` directly for the first database, or define a separate model class per database.

# Hooks

Some logic can be added when data is added/edited/deleted from the database.
This can be done just as web2py does (
see [their docs](http://www.web2py.com/books/default/chapter/29/06/the-database-abstraction-layer#callbacks-on-record-insert-delete-and-update))

```python
from typedal import TypedTable
from typedal.types import AffectedSet, OpRow, Reference, Set


class MyTable(TypedTable): ...


def my_before_insert(row: MyTable):
    """`row` to be inserted, can still be edited."""
    # return True to cancel


def my_after_insert(row: MyTable, idx: Reference):
    """`row` that was just inserted with the new row id(x)."""


MyTable.before_insert(my_before_insert)
MyTable.after_insert(my_after_insert)

row = MyTable.insert(...)  # to trigger


def my_before_update(query: Set, changes: OpRow):
    """`changes` to be applied to the row selection Set, can still be edited"""
    # return True to cancel


def my_after_update(rows: AffectedSet, changes: OpRow):
    """
    `changes` that were applied. `rows` selects exactly the updated rows (by id), even if the update
    changed the columns the original query filtered on. `rows.affected_ids` lists their ids.
    Only called when at least one row was updated.
    """


MyTable.before_update(my_before_update)
MyTable.after_update(my_after_update)

row.update_record(...)  # to trigger
MyTable.where(...).update(...)  # to trigger


def my_before_delete(query: Set):
    """rows matching `query` will be deleted"""
    # return True to cancel


def my_after_delete(query: Set):
    """Selecting `query` should now yield no results"""


row.delete_record()  # to trigger
MyTable.where(...).delete()  # to trigger
```

Since 6.0, `after_update` receives an `AffectedSet` instead of a Set with the original update query
(see [10. Advanced APIs](./10_advanced_apis.md#affected-id-update-hooks-since-60)).
Before-hooks also accept an `upsert=` policy, which decides what `upsert()` does with them,
since upsert can't run before-hooks (see [Unique-key upsert](./10_advanced_apis.md#unique-key-upsert-in-v6)).

Now that we have some tables, it's time to actually query them! Let's go
to [3. Building Queries](./3_building_queries.md) to learn how.
