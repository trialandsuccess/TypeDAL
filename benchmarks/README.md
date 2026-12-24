# TypeDAL benchmark suite

The benchmark suite compares TypeDAL with plain pydal on SQLite and PostgreSQL for reads, writes, joins, hydration and
the cold path. Every measured repetition is verified against expected results.

```bash
./venv/bin/python -m benchmarks pg start                     # postgres:16 container "typedal-bench-pg" on port 9640
./venv/bin/python -m benchmarks check                        # one verified repetition per cell, both backends
./venv/bin/python -m benchmarks run --profile full --out results.json   # 'large' adds 100k rows
./venv/bin/python -m benchmarks run --profile quick --backend sqlite --case select_full insert_loop
./venv/bin/python -m benchmarks summary results.json         # medians + cost relative to plain pydal
./venv/bin/python -m benchmarks compare base.json cand.json  # speedup matrix with noise classification
./venv/bin/python -m benchmarks pg stop
```

Use `--backend`, `--case`, `--variant`, `--sizes`, `--min-reps`, `--max-reps`, `--budget-s` and `--no-memory` to narrow
or adjust a run. Set `BENCH_PG_URI` (or `--pg-uri`) to use another server. The benchmark drops and recreates the
`bench_pydal` and `bench_typedal` databases there at the start of every run.

## Schema and data

The benchmark defines the same two tables in pydal (`schema.define_pydal`) and as TypeDAL models (`schema.BenchAuthor`, `schema.BenchPost`):

- `bench_author(name, email)`, with a `posts` one-to-many relationship in TypeDAL
- `bench_post(title, views:int, score:double, published:bool, created_at:datetime, author:reference, body:text)`

Data is generated deterministically (`random.Random(42)`) with ten posts per author and even-indexed posts published.
Seeding runs untimed outside both ORMs, emptying both tables and resetting IDs to `1..n`.

## Variants

| variant           | what runs                                                                                                                         |
|-------------------|-----------------------------------------------------------------------------------------------------------------------------------|
| `pydal`           | a separate plain `pydal.DAL` instance with its own database: the reference baseline                                               |
| `mixed`           | the TypeDAL instance used with pydal syntax (`db.bench_post`, `db(query).select()`), or a TypeDAL query builder fed a pydal query |
| `typedal`         | the TypeDAL model API (`Post.where(...).collect()`, `Post.insert(...)`, ...)                                                      |
| `typedal_execute` | TypeDAL's query builder returning raw pydal rows (`.execute()`): query building without hydration                                 |

## Cases

| case                 | op      | timed operation                                                                | sizes       |
|----------------------|---------|--------------------------------------------------------------------------------|-------------|
| `select_full`        | read    | all N rows, all columns                                                        | all         |
| `select_columns`     | read    | all N rows, 3 columns                                                          | all         |
| `select_filtered`    | read    | table of 2N rows, `published == True` returns N                                | all         |
| `select_by_id`       | read    | N primary-key lookups (`db.t(id)` / `Model(id)`)                               | per-row cap |
| `join_many_to_one`   | join    | N posts with their author (left join)                                          | all         |
| `join_one_to_many`   | join    | N/10 authors with their N posts (left join, grouped by TypeDAL)                | all         |
| `hydrate`            | hydrate | `TypedRows.from_rows` over N pre-fetched rows (no query)                       | all         |
| `insert_bulk`        | insert  | one `bulk_insert` of N rows + commit (pydal loops per row on these backends)   | per-row cap |
| `insert_loop`        | insert  | N × `insert()` + commit                                                        | per-row cap |
| `insert_validated`   | insert  | N × `validate_and_insert()` with default validators + commit                   | per-row cap |
| `update_query`       | update  | table of 2N, one `UPDATE views = views + 1 WHERE published` hitting N + commit | all         |
| `update_records`     | update  | `update_record()` on N fetched rows/instances + commit                         | per-row cap |
| `delete_query`       | delete  | table of 2N, one `DELETE WHERE published` removing N + commit                  | all         |
| `connect_and_define` | schema  | cold path: new DB instance on the existing database + define both tables       | 1           |

The `full` profile runs sizes 1, 10, 100, 1k, and 10k. The `large` profile adds 100k and needs several GB of free
memory. Cases marked `per-row cap` run one statement per row and stop at 10k on SQLite and 1k on PostgreSQL.

## Correctness

- Read benchmarks checksum every selected column of every row **inside the timed region** so deferred work is included,
  then check the sum against the generated data.
- Write benchmarks check SQL aggregates (row count, ID sum, view sum, published count) and the returned count or IDs.
- `validate_and_insert` must report no errors, and joins must return every post with its author (with each author once
  in `join_one_to_many`).
- Any mismatch or exception is recorded with `verified: false` and the error message.

## Measurement

- Each backend runs in a fresh process. Each cell runs untimed setup, `gc.collect()`, the timed call, and untimed
  verification. Read cases seed once per cell, while mutating cases reseed before every repetition.
- Warm-up runs 2 repetitions for n ≤ 100 and 1 otherwise, recording the first warm-up as `first_ms`.
- The `full` and `large` profiles run 5 to 30 repetitions, stopping after 5 once 1 s has elapsed (or 3 repetitions when
  warm-up exceeds 1 s).
- Each cell records wall time, process CPU time, median, mean, min, max, quartiles, stdev, p95, and rows/s, plus system
  and git metadata.
- At each case's largest size (≥ 1000), one extra untimed repetition runs under `tracemalloc` for peak Python memory.
  Pass `--no-memory` to skip this check.

`compare` divides the baseline median by the candidate median. A change counts as real when the difference is at least
3% and either Mann-Whitney U gives p < 0.01 or the samples don't overlap. Smaller or noisy changes are marked `~`.

## Configuration

- SQLite uses a file database in a fresh temporary directory with PyDAL defaults (`pool_size` 0 for PyDAL, 1 for
  TypeDAL).
- PostgreSQL uses `postgres:16` with default settings (`fsync` and `synchronous_commit` on) via `psycopg2`.
- TypeDAL runs with `use_pyproject=False, use_env=False` so local project config doesn't affect results.

## Known limitations

- The benchmarks run on a single machine without CPU pinning. Keep other heavy work off the machine, and use `compare`
  on two baseline runs (A/A) to measure the noise floor.
- Write timings include the commit, so they include disk sync on both backends.
- `hydrate` measures `TypedRows.from_rows` (used by plain `collect()`), while the join cases measure join hydration.
- Async APIs, caching (`.cache()`), pagination and `chunk` are not covered.
