"""
With the cache dependency probe, writes skip invalidation when no cached entry depends on the table they write to.
"""

import select
import subprocess
import sys
import time
import typing as t
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.typedal import TypeDAL, TypedTable
from src.typedal.caching import (
    AfterInsertCacheHook,
    AfterUpdateCacheHook,
    BeforeDeleteCacheHook,
    cache_models,
    _dependency_probe_sql,
    has_cache_dependencies,
)
from src.typedal.pydal_compat import SQLite

from .compat_support import adapters, compat_uri, drop_all, is_postgres, make_db

__all__ = ["compat_uri"]


class ProbePet(TypedTable):
    name: str


@pytest.fixture
def pdb(compat_uri: str, tmp_path: Path, statements: list[str]) -> t.Iterator[t.Any]:
    db = make_db(compat_uri, tmp_path, enable_typedal_caching=True)
    try:
        db.define(ProbePet)
        for name in ("a", "b", "c"):
            ProbePet.insert(name=name)
        db.commit()
        statements.clear()
        yield db
    finally:
        drop_all(db)


def cache_statements(statements: list[str]) -> list[str]:
    """Return statements that read or change the cache tables, excluding the probe."""
    return [s for s in statements if "typedal_cache" in s and "LIMIT 1" not in s]


def names() -> list[str]:
    return sorted(p.name for p in ProbePet.where(ProbePet.id > 0).cache().collect())


def test_hooks_are_objects(pdb: t.Any) -> None:
    table = pdb.probe_pet
    assert [type(h) for h in table._after_insert] == [AfterInsertCacheHook]
    assert [type(h) for h in table._after_update] == [AfterUpdateCacheHook]
    assert [type(h) for h in table._before_delete if hasattr(h, "tablename")] == [BeforeDeleteCacheHook]
    assert table._after_delete == []
    assert table._after_insert[0].tablename == "probe_pet"
    assert table._after_insert[0].db is pdb


def test_writes_without_cache_entries_only_probe(pdb: t.Any, statements: list[str]) -> None:
    assert not has_cache_dependencies(pdb, "probe_pet")

    ProbePet.insert(name="d")
    ProbePet.bulk_insert([{"name": "e"}, {"name": "f"}])
    ProbePet.where(name="a").update(name="a2")
    ProbePet.where(name="b").delete()
    pdb(pdb.probe_pet.name == "c").delete()

    assert cache_statements(statements) == []
    probes = [s for s in statements if "typedal_cache_dependency" in s]
    assert (
        len(probes) == 6
    )  # counts the check above, one probe per insert call (including one for the bulk insert), 1 update and 2 deletes
    assert sorted(r.name for r in pdb(pdb.probe_pet).select()) == ["a2", "d", "e", "f"]


def test_writes_with_cache_entries_invalidate(pdb: t.Any, statements: list[str]) -> None:
    assert names() == ["a", "b", "c"]
    assert has_cache_dependencies(pdb, "probe_pet")
    assert not has_cache_dependencies(pdb, "other_table")

    ProbePet.insert(name="d")
    assert cache_statements(statements)
    assert not has_cache_dependencies(pdb, "probe_pet")
    assert names() == ["a", "b", "c", "d"]


def test_every_table_has_its_own_probe(pdb: t.Any) -> None:
    first = _dependency_probe_sql(pdb, "probe_pet")
    assert _dependency_probe_sql(pdb, "probe_pet") == first
    assert _dependency_probe_sql(pdb, "other_table") != first

    # once the query is cached, the probe finds the dependency
    assert not has_cache_dependencies(pdb, "probe_pet")
    names()
    assert has_cache_dependencies(pdb, "probe_pet")


def test_probe_sql_is_rebuilt_for_other_cache_tables(pdb: t.Any) -> None:
    first = _dependency_probe_sql(pdb, "probe_pet")
    known = vars(pdb)["_typedal_dependency_probes"]
    _, dep_table, _ = known["probe_pet"]
    known["probe_pet"] = (object(), dep_table, "stale")  # as if the cache table was defined again
    assert _dependency_probe_sql(pdb, "probe_pet") == first
    assert known["probe_pet"][2] == first


class OwnWhereDAL(TypeDAL):
    """Queries depend on something that changes, like the current user."""

    lowest_id = 0

    def where(self, query: t.Any = None, ignore_common_filters: bool | None = None) -> t.Any:
        found = super().where(query, ignore_common_filters)
        return super().where(found.query & (self.typedal_cache.id > self.lowest_id))


def test_a_probe_with_an_own_where_is_built_per_call(compat_uri: str, tmp_path: Path) -> None:
    db = make_db(compat_uri, tmp_path, cls=OwnWhereDAL, enable_typedal_caching=True)
    try:
        assert "> 0" in str(_dependency_probe_sql(db, "probe_pet"))
        db.lowest_id = 7
        assert "> 7" in str(_dependency_probe_sql(db, "probe_pet"))
    finally:
        drop_all(db)


@pytest.mark.parametrize("which", ["cache", "dependency"])
def test_common_filters_on_the_cache_tables_disable_the_probe(pdb: t.Any, which: str, statements: list[str]) -> None:
    cache, dependency = cache_models(pdb)
    table = (cache if which == "cache" else dependency)._table
    calls: list[str] = []
    table._common_filter = lambda query: calls.append("filter") or (table.id > 0)
    try:
        # the probe can't determine dependencies here. Regular invalidation passes its own query to the filter.
        assert has_cache_dependencies(pdb, "probe_pet")
        statements.clear()
        ProbePet.insert(name="d")
    finally:
        table._common_filter = None

    assert calls  # regular invalidation ran with the filter
    assert not any("LIMIT 1" in s and "typedal_cache_dependency" in s for s in statements)


def test_hooks_on_the_cache_table_disable_the_probe(pdb: t.Any) -> None:
    cache, _ = cache_models(pdb)
    seen: list[str] = []
    cache._table._before_delete.append(lambda s: seen.append("cache delete"))
    try:
        assert has_cache_dependencies(pdb, "probe_pet")  # invalidation must run because the regular path calls the hook
        ProbePet.insert(name="d")
    finally:
        cache._table._before_delete.pop()

    assert seen == ["cache delete"]


WRITER = """
import sys
from src.typedal import TypeDAL
from tests.test_cache_probe import ProbePet
db = TypeDAL(sys.argv[1], folder=sys.argv[2], migrate=False, use_pyproject=False, use_env=False, attempts=1)
db.define(ProbePet)
print("pid", db.executesql("SELECT pg_backend_pid();")[0][0], flush=True)
for line in sys.stdin:
    cmd, *args = line.split()
    if cmd == "insert":
        ProbePet.insert(name=args[0])
    elif cmd == "update":
        db(db.probe_pet.name == args[0]).update(name=args[1])
    elif cmd == "delete":
        db(db.probe_pet.name == args[0]).delete()
    elif cmd == "commit":
        db.commit()
    print("ok", flush=True)
db.close()
"""


class Writer:
    """Run a second connection in a subprocess and control it one line at a time."""

    def __init__(self, uri: str, folder: Path) -> None:
        folder.mkdir()
        self.proc = subprocess.Popen(
            [sys.executable, "-c", WRITER, uri, str(folder)],
            cwd=Path(__file__).parent.parent,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.pid = int(self.read_line(60).split()[1])

    def read_line(self, timeout: float) -> str:
        assert self.proc.stdout
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            self.proc.kill()
            pytest.fail("the writer stalled")
        return self.proc.stdout.readline().strip()

    def start(self, command: str) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(command + "\n")
        self.proc.stdin.flush()

    def send(self, command: str) -> None:
        self.start(command)
        assert self.read_line(60) == "ok"

    def wait_for_lock_on(self, db: t.Any, relation: str) -> None:
        """Wait until the writer is blocked on the lock that `db` holds on `relation`."""
        query = f"SELECT 1 FROM pg_locks WHERE pid = {self.pid} AND NOT granted AND relation = '{relation}'::regclass;"
        for _ in range(600):
            if db.executesql(query):
                return
            time.sleep(0.05)
        pytest.fail(f"the writer never waited for a lock on {relation}")  # pragma: no cover

    def close(self) -> None:
        assert self.proc.stdin
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=60)
        except subprocess.TimeoutExpired:  # pragma: no cover
            self.proc.kill()
            self.proc.wait()
        assert self.proc.returncode == 0


@pytest.fixture
def writer(compat_uri: str, tmp_path: Path, pdb: t.Any) -> t.Iterator[Writer]:
    if not is_postgres(pdb):
        pytest.skip("needs two PostgreSQL connections (READ COMMITTED, table locks)")
    w = Writer(compat_uri, tmp_path / "writer")
    try:
        yield w
    finally:
        pdb.rollback()  # release this connection's locks first, so a failed test doesn't leave the writer waiting
        w.close()


@pytest.mark.parametrize(("command", "after"), [("insert d", "abcd"), ("delete a", "bc")])
def test_read_committed_race_is_unchanged(pdb: t.Any, writer: Writer, command: str, after: str) -> None:
    writer.send(command)  # invalidation has already run, and the write is still uncommitted
    assert names() == ["a", "b", "c"]  # the reader caches the result it sees before the change is visible
    pdb.commit()
    writer.send("commit")
    pdb.commit()
    # a reader that caches a result before the writer commits keeps a stale entry, as before. The probe starts that
    # window one statement earlier (accepted)
    assert names() == ["a", "b", "c"]
    assert sorted(r.name for r in pdb(pdb.probe_pet).select()) == list(after)


def test_delete_waiting_on_a_lock_invalidates_afterwards(pdb: t.Any, writer: Writer) -> None:
    pdb.executesql("LOCK TABLE probe_pet IN ACCESS EXCLUSIVE MODE;")
    writer.start("delete a")
    writer.wait_for_lock_on(pdb, "probe_pet")
    assert names() == ["a", "b", "c"]  # this reader caches while the writer waits
    pdb.commit()  # releases the lock so the writer can look up the ids, probe and delete
    assert writer.read_line(60) == "ok"
    writer.send("commit")
    pdb.commit()
    assert names() == ["b", "c"]  # the delete invalidated the entry after waiting for the lock


@pytest.mark.parametrize(("command", "after"), [("insert d", "abcd"), ("update a z", "bcz"), ("delete a", "bc")])
def test_writes_wait_for_a_locked_cache_table(pdb: t.Any, writer: Writer, command: str, after: str) -> None:
    pdb.executesql("LOCK TABLE typedal_cache IN ACCESS EXCLUSIVE MODE;")  # as clear_cache's TRUNCATE does
    writer.start(command)
    writer.wait_for_lock_on(pdb, "typedal_cache")  # the probe waits for the lock just as regular invalidation did
    assert names() == ["a", "b", "c"]  # the lock holder caches the result before the writer commits
    pdb.commit()
    assert writer.read_line(60) == "ok"  # the probe now finds the entry, and the write invalidates it
    writer.send("commit")
    pdb.commit()
    assert names() == sorted(after)


def test_a_failing_probe_raises(pdb: t.Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> t.Any:
        raise RuntimeError("fetch failed")

    monkeypatch.setattr(pdb._adapter, "fetchall", broken)
    with pytest.raises(RuntimeError, match="fetch failed"):
        ProbePet.insert(name="d")


def test_an_after_delete_hook_on_the_cache_table_disables_the_probe(pdb: t.Any) -> None:
    cache_table = cache_models(pdb)[0]._table
    cache_table._after_delete.append(lambda s: None)
    try:
        assert _dependency_probe_sql(pdb, "probe_pet") is None  # every invalidation still runs its delete
    finally:
        cache_table._after_delete.pop()


class OwnDelete(SQLite):
    deleted: t.ClassVar[list[str]] = []

    def delete(self, table: t.Any, query: t.Any) -> t.Any:
        self.deleted.append(table._tablename)
        return super().delete(table, query)


def test_an_adapter_with_its_own_delete_sees_every_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(adapters._registry_, "sqlite", OwnDelete)
    db = make_db(f"sqlite://{tmp_path / 'delete.db'}", tmp_path, enable_typedal_caching=True)
    db.define(ProbePet)
    OwnDelete.deleted.clear()
    ProbePet.insert(name="d")
    assert OwnDelete.deleted == ["typedal_cache"]
    db.close()


def test_other_than_sql_databases_are_not_probed() -> None:
    db = t.cast(t.Any, SimpleNamespace(_adapter=object()))
    assert _dependency_probe_sql(db, "probe_pet") is None
    assert has_cache_dependencies(db, "probe_pet")
