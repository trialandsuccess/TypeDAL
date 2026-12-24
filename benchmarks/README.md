# TypeDAL benchmark suite

The benchmark suite compares TypeDAL with plain pydal on SQLite and PostgreSQL for reads, writes, joins, hydration and
the cold path. It verifies the result of every measured repetition.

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

The benchmark uses `random.Random(42)` to generate data deterministically, with ten posts per author. Posts with even
indexes are published. Seeding runs untimed, outside both ORMs. It runs multi-row `INSERT` statements with values
encoded by pydal's adapter. Before each seed, the benchmark empties both tables and restarts their id sequences, so ids
are always `1..n`.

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

The `full` profile uses sizes of 1, 10, 100, 1k and 10k. The `large` profile adds 100k and requires several GB of free
memory. Only cases with per-row caps skip 100k. Per-row cases run one statement per row and stop at 10k on SQLite and 1k
on PostgreSQL. They scale linearly, and on PostgreSQL each row takes a network round trip.

## Correctness

- Read benchmarks compute a checksum over every selected column of every row **inside the timed region** to include the
  cost of deferred work. They compare it with the checksum of the generated data.
- After each write, the benchmark checks SQL aggregates (row count, sum of ids, sum of views, and published post count)
  and the operation's return value (number of ids or rows).
- `validate_and_insert` must report no errors. Joins must return every post with its author's name, and the one-to-many
  case must yield every author exactly once.
- The benchmark records every cell with a mismatch or exception as `verified: false` and includes the error.

## Measurement

- Each backend runs in a fresh process. For each cell, the sequence is untimed preparation → `gc.collect()` → timed call
  → untimed verification. Read cases seed once per cell. Cases that modify data reseed before every repetition.
- The benchmark warms up with 2 repetitions for n ≤ 100 and 1 otherwise. It records the first warm-up time as `first_ms`
  to approximate cold-path timing.
- The `full` and `large` profiles run 5 to 30 measured repetitions. After the first 5, they stop once 1 s has been
  measured. Cells whose warm-up takes over 1 s run 3 measured repetitions.
- The benchmark measures wall time (`perf_counter_ns`) and process CPU time (`process_time_ns`) per repetition. It
  reports the median, mean, minimum, maximum, quartiles (≥ 4 repetitions), standard deviation, p95 (≥ 20 repetitions)
  and rows/s.
- At each case's largest size, when that size is ≥ 1000, the benchmark runs one extra untimed repetition under
  `tracemalloc` to measure peak memory for Python allocations only, excluding driver and C memory. Use `--no-memory` to
  skip this measurement.
- Each result file records the git SHA and dirty state, Python, pydal/TypeDAL versions and paths, SQLite version,
  PostgreSQL version and settings, CPU, memory, load average and the run settings.

`compare` reports the speedup for each cell by dividing the baseline median by the candidate median. It treats a change
as real if it is at least 3% and either a Mann-Whitney U test gives p < 0.01 or the samples do not overlap. It marks all
other changes as `~` (noise). The geometric mean gives only a rough indication.

## Configuration

- For SQLite, each run uses a file database in a fresh temporary directory and pydal defaults (pool size 0 for pydal, 1
  for TypeDAL).
- For PostgreSQL, the benchmark runs `postgres:16` with the image defaults (fsync and synchronous commit on) and
  connects with psycopg2 through the Docker port mapping.
- The benchmark creates TypeDAL with `use_pyproject=False, use_env=False` so the checkout's config cannot change its
  behaviour.

## Known limitations

- The benchmarks run on a single machine without CPU pinning. Run nothing else heavy during a measurement, and compare
  against a baseline measured in the same session where possible. Use `compare` on two baseline runs (A/A) to see the
  noise floor.
- Write timings include the commit, so they include disk sync on both backends.
- `hydrate` measures `TypedRows.from_rows`, which `collect()` uses for plain selects. Joins hydrate rows separately, and
  the join cases measure that work.
- Async APIs, caching (`.cache()`), pagination and `chunk` are not covered.
