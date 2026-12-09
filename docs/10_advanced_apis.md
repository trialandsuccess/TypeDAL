# 10. Advanced APIs

This chapter documents a few public APIs that are useful in specific cases, but are not part of the default onboarding flow.

## QueryBuilder on old-style pyDAL tables

If you are migrating incrementally, you can still use TypeDAL's query builder on existing pyDAL tables:

```python
from typedal import QueryBuilder

rows = QueryBuilder(db.some_table).where(id=2).collect()
```

This gives you partial builder ergonomics while keeping your existing table definitions.

> **Important:** support is intentionally limited for old-style tables.
> Internally, `.collect()` is effectively a passthrough to `.execute()` and returns regular pyDAL `Rows`.
> `.first()`/`.first_or_fail()` return a regular pyDAL `Row` in this mode.

### Verified working methods

- Query composition: `.where(...)`, `.select(...)`, `.orderby(...)`, `.groupby(...)`, `.having(...)`
- Execution/introspection: `.execute()`, `.collect()`, `.to_sql()`
- Row access: `.first()`, `.first_or_fail()`
- Pagination helpers: `.paginate()`, `.chunk()`
- Basic set operations: `.count()`, `.exists()`, `.update(...)`, `.delete(...)`, `.collect_or_fail()`
- `.cache(...).collect()` runs (returns pyDAL `Rows`)

### Verified unsupported methods

- `.join(...)`: **not supported** for old-style tables (depends on TypeDAL model relationship internals)

### Behavioral caveat

Legacy mode does not perform typed model mapping. Expect pyDAL `Rows`/`Row` outputs rather than typed entities.

If you need full QueryBuilder behavior (typed entities, relationships, typed joins, cache integration), 
migrate that table to `TypedTable`.

## Upsert and validation helpers

### Unique-key upsert in v6

`upsert(key, **values)` inserts or updates by a unique key and returns the resulting
typed instance. It is a table-class operation; query builders and row instances do
not expose it. `upsert_async` has the same contract.

```python
user = User.upsert({"email": "a@example.com"}, name="Alice")
user = await User.upsert_async({"email": "a@example.com"}, name="Bob")
```

The key must be nonempty, contain known fields, exclude `id`, and have no `None`
values; its values must be plain scalars (`str`, `int`, `float`, `bool`, `bytes`, `Decimal`, `UUID`,
dates and times). Key fields cannot also occur in the values, and `id` can't be a value either
(it would re-key the row). All of these raise `UpsertKeyError` (a `ValueError`) before any SQL runs.
The upsert exceptions live in `typedal.exceptions` (all subclass `typedal.TypeDALError`),
`UpsertHooksWarning` in `typedal.warnings`, and the `UpsertKey` types in `typedal.types`.
To change a key field, use
`update_or_insert({"email": "old@example.com"}, email="new@example.com")`.
A call with only a key returns an existing row unchanged, without after-hooks,
or inserts a new row using defaults.

#### Native and fallback paths

Only PostgreSQL has a native path: an atomic `INSERT ... ON CONFLICT ... RETURNING`. A key without a
matching unique constraint or index raises `UpsertKeyError`. PostgreSQL checks the proposed insert's
constraints before resolving the conflict; provide required insertion values even when you expect to update
an existing row. The key-only existing-row path avoids attempting that insertion, and skips the
conflict-target validation because it executes no write.

SQLite and MySQL always use the fallback: a lookup by key followed by an insert or update. PostgreSQL uses it too
for tables with a common filter or a multi-tenant (`request_tenant`) field, because `ON CONFLICT` would bypass those
filters, and when the values replace an upload field with `autodelete=True`. The fallback respects the filters,
does not inspect indexes, and raises `UpsertAmbiguityError` if the key matches multiple visible rows. It is not
atomic under concurrent writes, so database unique constraints remain recommended. On SQLite 3.35+ the update
branch reads the row back with `UPDATE ... RETURNING`; MySQL and older SQLite need one extra `SELECT`.
Conflicts on a different unique column raise the database's normal integrity error on every backend.

#### Hooks

Before-hooks never run on either path because the branch is unknown beforehand.
After-hooks run for the branch that occurred: `after_insert(row, id)` or
`after_update(affected_set, row)`. The hook row is PyDAL's operation row, and the
update set is restricted to the affected ID, ignoring common filters so the hook
can still access a row moved outside its filter.

Register a before-hook's upsert policy explicitly (also accepted by `before_insert_once`/`before_update_once`):

```python
User.before_insert(validate_user, upsert="error")  # Require update_or_insert instead.
User.before_update(normalize_user, upsert="ignore")  # Skip silently during upsert.
```

An unmarked before-hook you registered emits `UpsertHooksWarning` (pointing at the `upsert()` call) and is skipped.
An `"error"` registration raises `UpsertHookError` before executing SQL. Policies belong to each model registration;
they do not change ordinary inserts, updates, or `update_or_insert`.
PyDAL's own upload hooks, present on every table, don't warn: upsert stores uploaded files itself and, on the update
branch, removes the replaced file for `autodelete` fields just like a normal update.

The built-in `SlugMixin` and `TimestampsMixin` register their hooks with `upsert="error"`: skipping them would insert
rows without a slug or leave `updated_at` stale, so `upsert()` on those tables raises `UpsertHookError`.
Use `update_or_insert` there.

Inserts apply field defaults and computations. Upsert updates write only explicitly
supplied values: omitted `Field(update=...)` and `compute` fields stay unchanged.
Supply these values explicitly if they need to change. TypeDAL cache invalidation
runs through the normal after-hooks.

#### Decimal values

PyDAL writes decimal values into SQL unquoted. Since 6.0, TypeDAL converts every value for a `decimal` field to
`Decimal` first (for inserts, updates, queries and upserts alike) and raises `ValueError` for anything that isn't a
finite number, so a string from request data can't change the statement.

### Affected-ID update hooks since 6.0

Updates through TypeDAL's query builders, `db(query).update(...)`, and record updates
pass an `AffectedSet` (`typedal.types.AffectedSet`, matching the updated rows by primary key) to after-update hooks instead of the original
query, so hooks still find rows whose filtered columns the update changed. Its `affected_ids` lists the primary
keys already captured by the write; for keyed tables (`primarykey=[...]`) these are the key values, or tuples for
composite keys. Calling `.where(...)` or `rows(...)` on it returns a narrowed (plain) `UpdateSet`.

After-update hooks only run when at least one row was updated. That's unchanged from PyDAL, which only calls them
for a nonzero rowcount.

PostgreSQL and SQLite 3.35+ obtain the IDs with `UPDATE ... RETURNING`. MySQL and older SQLite select the IDs first
(MySQL with `FOR UPDATE`) and then update exactly those rows, so a row that starts matching in between is neither
updated nor reported; the returned count is the real rowcount. That costs one extra `SELECT` per update on those
backends whenever IDs are needed: with an after-update hook (including TypeDAL's own cache invalidation) or for a
QueryBuilder `update()`, which returns the IDs.
Raw updates with no after-hooks use ordinary rowcount without collecting IDs.
Large affected-ID lists currently stay in memory; there is no threshold or temporary-table strategy.

PyDAL's reverse-reference LazySets (`row.articles.update(...)`) and `db.smart_query(...)` construct plain Sets,
which keep PyDAL's original-query after-hook semantics: their hooks receive that plain `Set` without
`affected_ids`. Because the original query may no longer match the updated rows, TypeDAL's cache invalidation
drops every cached result that depends on the table in that case.

### Validation and general update-or-insert

`TypedTable` exposes convenience methods for common upsert/validation flows:

```python
# update if found, otherwise insert
user = User.update_or_insert(User.email == "a@example.com", email="a@example.com", name="Alice")

# validate before insert
created, errors = User.validate_and_insert(email="a@example.com")

# validate before update
updated, errors = User.validate_and_update(User.id == 1, name="Alice Updated")

# validate before update-or-insert
row, errors = User.validate_and_update_or_insert(User.email == "a@example.com", name="Alice")
```

Behavior notes:

- `update_or_insert(...)` returns the resulting instance.
- `validate_and_*` methods return `(instance_or_none, errors_or_none)`.

## Reordering table fields

You can reorder fields on a defined table with `reorder_fields`:

```python
# Keep listed fields first, keep all other fields after them
MyTable.reorder_fields(MyTable.id, MyTable.name)

# Keep only the listed fields
MyTable.reorder_fields(MyTable.id, MyTable.name, keep_others=False)
```

This is useful when you want deterministic field order for SQL generation, inspection, or exports.

## TypeScript schema generation

TypeDAL can generate TypeScript types from your models.

Install the optional dependency first:

```bash
uv pip install TypeDAL[typescript]  # or typedal[all]
```

### From Python APIs

Generate schema for one model:

```python
ts = User.as_typescript()
print(ts)
```

Generate schema for all currently defined models on a database instance:

```python
ts = db.as_typescript()
print(ts)
```

Generate schema for a subset of models:

```python
ts = db.as_typescript("User", "Post")
# or:
ts = db.as_typescript(User, Post)
```

### From the CLI

Generate TypeScript from your configured table definitions:

```bash
typedal typescript.generate
```

Useful variants:

```bash
typedal typescript.generate path/to/models.py
typedal typescript.generate --tables User --tables Post
typedal typescript.generate --output-file src/types/typedal.ts
```

Configuration details for `typescript.generate` (including `typescript_output`) are documented in
[7. Configuration](./7_configuration.md).

## Performance and fast paths

TypeDAL includes several automatic fast paths over PyDAL's default execution. Each one checks whether the table,
adapter, parser, or model is stock and falls back to PyDAL's standard path whenever custom behavior is present.

### Batched `bulk_insert`

On PostgreSQL and SQLite 3.35+ (backends supporting `RETURNING`), `Model.bulk_insert(items)` inserts rows using
multi-row `INSERT ... RETURNING` statements in batches of up to 500 rows (capped by statement size: 1 MiB, or
SQLite's `SQLITE_LIMIT_SQL_LENGTH`), then re-selects the inserted rows into a `TypedRows` result. When only TypeDAL's
own cache invalidation hook is attached, the cache is probed once per `bulk_insert` call rather than once per row.

TypeDAL falls back to PyDAL's row-by-row `bulk_insert` whenever batching cannot guarantee identical per-row behavior:

- Backends without `RETURNING` support (such as MySQL or older SQLite)
- Autocommit connections
- Custom adapters, execution handlers, table classes, or `SQLCustomType` fields
- Tables with `_on_insert_error`, keyed tables (`primarykey=[...]`), or user-registered `after_insert` hooks
- Rows containing callable values or SQL `Expression`/`Query` values
- Non-plain database tables: triggers, self-referencing foreign keys, database defaults on omitted columns, PostgreSQL
  rules / `CHECK` constraints / partitioned or inherited tables, or SQLite `ON CONFLICT` clauses

When batching is active, a failing row (for example a constraint violation) fails its entire batch rather than leaving
earlier rows from the same batch inserted; transaction handling remains with the caller.

### Cache invalidation probing

Tables defined with `cache_dependency=True` (the default) register `after_insert`, `after_update`, and `before_delete`
hooks to keep `typedal_cache` consistent. Before running an invalidation `DELETE`, TypeDAL probes
`typedal_cache_dependency` (`LIMIT 1`) to check whether any cache entry depends on the modified table and skips the
delete when nothing is cached for it.

- Because no-op invalidations no longer issue a `DELETE` on `typedal_cache`, database triggers attached to the internal
  `typedal_cache` table will not fire for them.
- If `typedal_cache` or `typedal_cache_dependency` has a `_common_filter`, a `request_tenant` field, or custom delete
  hooks, TypeDAL skips the probe and runs the regular invalidation path.

### Per-column row parsing (`fast_parse`)

TypeDAL installs a per-column row parser on stock PyDAL `SQLAdapter` instances. For selects of plain table fields
returning 3 or more rows, it resolves per-column parsing decisions once (registered parser, `filter_out`, `id` alias,
record operators, lazy reference sets) instead of repeating those lookups for every cell.

Smaller result sets, non-field expressions, and customized adapters, `Parser`s, or `Row` classes (checked per call, so
runtime overrides are respected too) fall back to PyDAL's `parse`. Mutating a field's `filter_out` or a parser's
registered converter *while a select is being parsed* is not supported.

### Lightweight delete IDs and model hydration

- **Delete ID lookup:** `QueryBuilder.delete()` and the `before_delete` cache hook fetch matching IDs directly with a
  lightweight `select("id", processor=first_column)` instead of building intermediate `Row` objects, falling back when
  the `Set`, adapter, `Row`, or `Rows` class is customized.
- **Model hydration:** `TypedTable(row)` and `TypedRows.from_rows()` bypass metaclass column lookups and copy plain
  `Row` storage directly into model instances when neither the model, metaclass, nor `Row` storage customizes lookup.
  The instance methods (`as_dict`, `update_record`, ...) are stored the same way, unless the model (or a mixin) has
  its own `__setattr__` or `_setup_instance_methods`, or a data descriptor under one of those names.

### `collect()`: one SQL build, no garbage collection pauses

- **One SQL build:** `collect()` keeps the SQL it ran in `metadata["sql"]`. PyDAL's `select` builds and executes its
  SQL in one step, so TypeDAL used to build it a second time for the metadata. On stock adapters it now takes those
  two steps itself and builds the SQL once. A custom `Set` or adapter `select`, PyDAL's own `cache=` option, and
  `for_update` on SQLite keep the old behavior.
- **Garbage collector:** while `collect()` and `execute()` select and hydrate rows, Python's cyclic garbage collector
  is switched off (`gc.disable()`) and switched back on afterwards. A large result allocates many objects and frees
  almost none, which made the collector scan the growing result repeatedly: about half the time of a 10,000-row
  `collect()`. Reference counting is unaffected, a collector you disabled yourself stays disabled, and cycles created
  during the call are picked up by the next collection. `gc.disable()` is process-wide, so other threads don't run
  cyclic collections during that window either.

### `first()` and `chunk()` without a count query

`first()`, `chunk()` and their async twins used to go through `paginate()`, which runs a `COUNT` over every matching
row to fill in the page numbers. They now only add the `LIMIT`/`OFFSET`. Use `paginate()` when you need the
pagination metadata: the rows returned by `chunk()` no longer carry `metadata["pagination"]`.

### Benchmarks

The repository includes a benchmark suite under `benchmarks/` comparing TypeDAL against plain PyDAL across reads,
writes, joins, hydration, and cold-start paths on SQLite and PostgreSQL. See `benchmarks/README.md` in the repository
for usage (`python -m benchmarks --help`).

---

Want the ORM without blocking the event loop?
Continue with [11. Async](./11_async.md).
