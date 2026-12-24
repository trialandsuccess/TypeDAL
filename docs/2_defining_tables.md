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

Any permission you do not specify is treated as allowed by default.
A denied operation raises a `PermissionError`, whether it is done via the model, a query, a `TypedRows` or a model instance.
Without `read`, a table can't be used in another model's query either: not in a join (also when a relationship is loaded
lazily, or by `.join()` without arguments), a filter, a selected field or a subquery. Methods that write a row, such as
`insert()` and `update_or_insert()`, still return that row; `bulk_insert()` needs `read` as well.
`truncate()` needs `delete`. `import_from_csv_file()` needs `insert`, `delete` when `restore=True`, and `update` for lines
whose `unique` column (`uuid` by default) has a value that already exists, since those rows are updated.
Permissions are part of TypeDAL's model API: use that for tables that have them. pyDAL-style access (`db.article`,
`db(query)`, pyDAL rows), SQL from `.to_sql()` and schema changes such as `drop()` don't check them.
Use this when a table should exist in the schema but should not be writable, or when you want to prevent reads from a given model entirely.

### Inheritance

A model or mixin can redeclare a field that it inherits. As with any Python class, the declaration closest to the model
counts, and it replaces the inherited one completely, including options such as `readable=False`:

```python
class Base(TypedTable):
    name: str
    score = TypedField(int, default=1)


@db.define()
class Child(Base):
    name: str | None  # can be empty here
    score = TypedField(int, default=2)
```

> **BREAKING after 6.1.4:** the inherited declaration used to win, so redeclaring a field had no effect. If your models do
> this, their columns can change (type, `notnull`, `length`, ...): check what `typedal migrations.generate` makes of it before
> you deploy. A field that is hidden or protected in the parent needs its `readable=False` or `writable=False` again.

### Unknown names

`MyTable.no_such_field` raises an `AttributeError`, so `hasattr(MyTable, name)` and `getattr(MyTable, name, default)` work as
for any class.

> **BREAKING after 6.1.4:** an unknown name used to be `None`. Code that relies on that, such as `if MyTable.deleted_at:` in a
> shared mixin, has to use `getattr(MyTable, "deleted_at", None)`.

### One model on several databases

A model class belongs to the database that defined it last. Of an earlier database, the table (`db1.person`), queries
(`db1(...)`) and `update_record()` and `delete_record()` of rows keep working on that database. Other things a row does via
its model, such as loading a relationship or `render()`, use the last database.

> **BREAKING after 6.1.4:** `db1.person.insert()` and other writes through the table of an earlier database now go to `db1`.
> They used to go to the database that defined the model last.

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
