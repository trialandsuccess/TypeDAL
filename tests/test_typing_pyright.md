# Basics

```python only=pyright
from typedal import TypeDAL, TypedTable, TypedField, relationship, Ref, Relationship

db = TypeDAL()

reveal_type(db)  # revealed: TypeDAL


@db.define()
class WithBraces(TypedTable):
    gid = TypedField(str)


with_braces = WithBraces.first_or_fail()

reveal_type(with_braces)  # revealed: WithBraces


@db.define
class WithoutBraces(TypedTable):
    with_braces = relationship(WithBraces, condition=lambda self, other: self.id == other.id, join="inner")
    deferred = relationship(Ref["DeferredDefine"], on=lambda self, other: [other.on(other.id == self.id)], join="left")
    multiple = relationship(list["WithoutBraces"], condition=lambda self, other: self.id != other.id)


without_braces = WithoutBraces.where().first()

reveal_type(without_braces)  # revealed: WithoutBraces | None


class DeferredDefine(TypedTable): ...


db.define(DeferredDefine)

for deferred_define in DeferredDefine.paginate(limit=1):
    reveal_type(deferred_define)  # revealed: DeferredDefine

new_row = WithBraces.insert()

reveal_type(new_row)  # revealed: WithBraces
reveal_type(WithBraces.id)  # revealed: TypedField[int]
reveal_type(new_row.id)  # revealed: int

reveal_type(WithBraces.gid)  # revealed: TypedField[str]
reveal_type(new_row.gid)  # revealed: str

db.commit()

joined = WithoutBraces.join().first_or_fail()

reveal_type(WithoutBraces.with_braces)  # revealed: Relationship[WithBraces]
reveal_type(WithoutBraces.deferred)  # revealed: Relationship[DeferredDefine | None]
reveal_type(WithoutBraces.multiple)  # revealed: Relationship[list[WithoutBraces]]

reveal_type(joined.with_braces)  # revealed: WithBraces
reveal_type(joined.deferred)  # revealed: DeferredDefine | None
reveal_type(joined.multiple)  # revealed: list[WithoutBraces]
```


# 1. Field Dual Behavior (Class vs Instance)

```python only=pyright
from typedal import TypeDAL, TypedTable, TypedField

db = TypeDAL()


@db.define
class MyTable(TypedTable):
    fancy = TypedField(str)


reveal_type(MyTable.fancy.lower())  # revealed: Expression
reveal_type(MyTable().fancy.lower())  # revealed: str
```

# 2. Alias Roundtrip Typing

```python only=pyright
from typedal import TypeDAL, TypedTable

db = TypeDAL()


@db.define
class MyTable(TypedTable): ...


aliased_cls = MyTable.with_alias("---")
reveal_type(aliased_cls)  # revealed: type[MyTable]

aliased_instance = aliased_cls()
reveal_type(aliased_instance)  # revealed: MyTable
```

# 3. Query Object Typing and Compatibility

```python only=pyright
from typedal import TypeDAL, TypedTable

db = TypeDAL()


@db.define
class MyTable(TypedTable): ...


my_query = MyTable.id > 3
reveal_type(my_query)  # revealed: Query

query = MyTable.id == 3

reveal_type(query)  # revealed: Query

new = MyTable.update(query)
reveal_type(new)  # revealed: MyTable | None

MyTable.update_or_insert(MyTable)
MyTable.update_or_insert(my_query)
# MyTable.update_or_insert(db.my_table.id > 3) # <- not supported
```

# 4. Alias Binding in On Queries

```python only=pyright
from typedal import TypeDAL, TypedField, TypedTable, relationship

db = TypeDAL()


@db.define
class Tagged(TypedTable):
    subject_gid = TypedField(str)
    object_gid = TypedField(str)


@db.define
class Asset(TypedTable):
    gid = TypedField(str)


@db.define
class Theme(TypedTable):
    gid = TypedField(str)
    documents = relationship(
        list["Asset"],
        on=lambda theme, asset: [
            tagged := Tagged.unique_alias(),
            tagged.on(tagged.object_gid == theme.gid),
            asset.on(asset.gid == tagged.subject_gid),
        ],
    )
```

# 5. Reusable Relationship Conditions

```python only=pyright
from typedal import TypedTable
from typedal.types import Condition, Query


def match_on_gid(table1: type[TypedTable], table2: type[TypedTable]) -> Query:
    return table1.gid == table2.gid


match_on_gid_condition: Condition = match_on_gid
```

# 6. TypedRows Inference Behavior

```python only=pyright
from typedal import TypeDAL, TypedField, TypedRows, TypedTable

db = TypeDAL()


@db.define
class MyTable(TypedTable):
    value = TypedField(str)


select1 = db(MyTable).select()
select2: TypedRows[MyTable] = db(MyTable).select()
select3 = MyTable.select().collect()

reveal_type(select1)  # revealed: TypedRows[Unknown]
reveal_type(select2)  # revealed: TypedRows[MyTable]
reveal_type(select3)  # revealed: TypedRows[MyTable]

reveal_type(select1.first())  # revealed: Unknown | None
reveal_type(select2.first())  # revealed: MyTable | None
reveal_type(select3.first())  # revealed: MyTable | None

for row in select2:
    reveal_type(row)  # revealed: MyTable

for row in MyTable.select():
    reveal_type(row)  # revealed: MyTable


reveal_type(select3.group_by_value(MyTable.value, one_result=True))  # revealed: dict[str, MyTable]
```

# 5. where().column(...) Overloads

```python only=pyright
import typing
from typedal import TypeDAL, TypedField, TypedTable

db = TypeDAL()


@db.define
class MyTable(TypedTable):
    normal: str
    fancy = TypedField(str)


SomeField: typing.Any = ...

reveal_type(MyTable.where().column(SomeField))  # revealed: list[Any]
reveal_type(MyTable.where().column(MyTable.normal))  # revealed: list[str]
reveal_type(MyTable.where().column(MyTable.fancy))  # revealed: list[str]
reveal_type(MyTable.column(MyTable.fancy))  # revealed: list[str]
```

# 6. column_async(...) Overloads

```python only=pyright
from typedal import TypeDAL, TypedField, TypedTable

db = TypeDAL()


@db.define
class MyTable(TypedTable):
    fancy = TypedField(str)


async def test_column_async() -> None:
    reveal_type(await MyTable.where().column_async(MyTable.fancy))  # revealed: list[str]
    reveal_type(await MyTable.column_async(MyTable.fancy))  # revealed: list[str]
```

# 6. rows.render() Overloads

```python only=pyright
from typedal import TypeDAL, TypedTable

db = TypeDAL()


@db.define
class MyTable(TypedTable): ...


rows = MyTable.where().collect()
reveal_type(rows.render())  # revealed: Generator[MyTable, None, None]
reveal_type(rows.render(1))  # revealed: MyTable
```

# 7. Mixin-as-Table Type Argument

```python only=pyright
from typedal import TypeDAL, TypedTable
from typedal.mixins import Mixin

db = TypeDAL()


class SearchMixin(Mixin): ...


@db.define
class SearchableTable(TypedTable, SearchMixin):
    title: str


def using_mixin(table: type[SearchMixin]) -> None:
    reveal_type(table.where())  # revealed: QueryBuilder[SearchMixin]


using_mixin(SearchableTable)
```

# 8. Cache Tuple Protocol Checks

```python only=pyright
import typing
from typedal.types import CacheFn, CacheTuple, Rows


def cache_model(key: str, fn: CacheFn, expire: int) -> Rows:
    return fn()


cache_valid: CacheTuple = (cache_model, 3000)


def invalid_cache_model(key: str, fn: typing.Callable[..., list[str]], _: typing.Optional[int] = None) -> list[str]:
    return fn()


cache_invalid: CacheTuple = (invalid_cache_model, 3000)  # error: [reportAssignmentType]
```

# 9. Field Representers Receive Their Owning Table

```python only=pyright
from typedal import TypeDAL, TypedField, TypedTable

db = TypeDAL()


class HtmlElement: ...


@db.define
class Theme(TypedTable):
    color = TypedField(str)


def represent_theme_color(color_value: str, _: Theme | None = None) -> HtmlElement:
    return HtmlElement()


Theme.color.represent = represent_theme_color
```

# 10. Table Label Metadata

```python only=pyright
from typedal import TypeDAL, TypedTable

db = TypeDAL()


@db.define(singular="Person", plural="People")
class Person(TypedTable): ...


reveal_type(Person._plural)  # revealed: str

Person._plural = "Persons"
```

# 11. Field Validators

```python only=pyright
from pydal.validators import IS_IN_SET
from typedal import TypeDAL, TypedField, TypedTable

db = TypeDAL()


@db.define
class Settings(TypedTable):
    enabled = TypedField(str)


Settings.enabled.requires = IS_IN_SET(("on", "off"))
```

# 12. Dynamic Table Field Access

```python only=pyright
from typedal import TypeDAL
from typedal.types import Field

db = TypeDAL()

reveal_type(db)  # revealed: TypeDAL
reveal_type(db.some_table)  # revealed: Table
reveal_type(db.some_table.some_field)  # revealed: Field
field: Field = db.some_table.some_field
```

# 13. TypeDAL Is a PyDAL DAL

```python only=pyright
from pydal import DAL
from typedal.core import TypeDAL


def accepts_pydal_dal(database: DAL) -> None: ...


typedal = TypeDAL()
accepts_pydal_dal(typedal)
```

# 14. Array Fields

```python only=pyright
import uuid

from typedal import TypeDAL, TypedTable
from typedal.fields import ArrayField

db = TypeDAL()


@db.define
class Arrays(TypedTable):
    tags = ArrayField(str)
    ids = ArrayField(uuid.UUID, default=[], notnull=True)
    maybe_nums = ArrayField(int, notnull=False)


reveal_type(Arrays.tags)  # revealed: TypedField[list[str]]
reveal_type(Arrays().tags)  # revealed: list[str]
reveal_type(Arrays().ids)  # revealed: list[UUID]
reveal_type(Arrays().maybe_nums)  # revealed: list[int] | None
```

# Parity with test_mypy.py

See test_typing_mypy.md
