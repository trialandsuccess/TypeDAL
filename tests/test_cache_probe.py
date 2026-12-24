"""
With the cache dependency probe, writes skip invalidation when no cached entry depends on the table they write to.
"""

import select
import subprocess
import sys
import time
import typing as t
from pathlib import Path

import pytest
from pydal.helpers.classes import TimingHandler
from pydal.objects import Set as PydalSet

from src.typedal import TypeDAL, TypedTable
from src.typedal.caching import (
    AfterInsertCacheHook,
    AfterUpdateCacheHook,
    BeforeDeleteCacheHook,
    cache_models,
    _dependency_probe_sql,
    _stock_query_building,
    has_cache_dependencies,
)

from .compat_support import compat_uri, drop_all, is_postgres, make_db

__all__ = ["compat_uri"]


class ProbePet(TypedTable):
    name: str


@pytest.fixture(autouse=True)
def recording(monkeypatch: pytest.MonkeyPatch) -> None:
    """Record statements in `db.statements` using TypeDAL's own timing handler (an extra handler stops batching)."""
    original = TimingHandler.before_execute

    def before_execute(self: t.Any, command: str) -> None:
        getattr(self.adapter.db, "statements", []).append(command)
        original(self, command)

    monkeypatch.setattr(TimingHandler, "before_execute", before_execute)


@pytest.fixture
def pdb(compat_uri: str, tmp_path: Path) -> t.Iterator[t.Any]:
    db = make_db(compat_uri, tmp_path, enable_typedal_caching=True)
    try:
        db.define(ProbePet)
        for name in ("a", "b", "c"):
            ProbePet.insert(name=name)
        db.commit()
        db.statements = []
        yield db
    finally:
        drop_all(db)


def cache_statements(db: t.Any) -> list[str]:
    """Return statements that read or change the cache tables, excluding the probe."""
    return [s for s in db.statements if "typedal_cache" in s and "LIMIT 1" not in s]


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


def test_writes_without_cache_entries_only_probe(pdb: t.Any) -> None:
    assert not has_cache_dependencies(pdb, "probe_pet")

    ProbePet.insert(name="d")
    ProbePet.bulk_insert([{"name": "e"}, {"name": "f"}])
    ProbePet.where(name="a").update(name="a2")
    ProbePet.where(name="b").delete()
    pdb(pdb.probe_pet.name == "c").delete()

    assert cache_statements(pdb) == []
    probes = [s for s in pdb.statements if "typedal_cache_dependency" in s]
    assert (
        len(probes) == 6
    )  # counts the check above, one probe per insert call (including one for the bulk insert), 1 update and 2 deletes
    assert sorted(r.name for r in pdb(pdb.probe_pet).select()) == ["a2", "d", "e", "f"]


def test_writes_with_cache_entries_invalidate(pdb: t.Any) -> None:
    assert names() == ["a", "b", "c"]
    assert has_cache_dependencies(pdb, "probe_pet")
    assert not has_cache_dependencies(pdb, "other_table")

    ProbePet.insert(name="d")
    assert cache_statements(pdb)
    assert not has_cache_dependencies(pdb, "probe_pet")
    assert names() == ["a", "b", "c", "d"]


def test_probe_is_built_per_call_through_db_where(pdb: t.Any, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    original = TypeDAL.where

    def where(self: t.Any, *args: t.Any, **kwargs: t.Any) -> t.Any:
        calls.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(TypeDAL, "where", where)
    has_cache_dependencies(pdb, "probe_pet")
    first = len(calls)
    has_cache_dependencies(pdb, "probe_pet")
    assert first and len(calls) == 2 * first  # a `where` override sees every probe, as on the regular path


def count_selects_built(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    built: list[int] = []
    original = PydalSet._select
    monkeypatch.setattr(PydalSet, "_select", lambda self, *a, **k: built.append(1) or original(self, *a, **k))
    return built


def test_probe_sql_is_built_once_with_stock_query_building(pdb: t.Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _stock_query_building(pdb)
    built = count_selects_built(monkeypatch)
    vars(pdb)["_typedal_dependency_probes"].clear()  # the fixture's inserts already built the probe SQL
    first = _dependency_probe_sql(pdb, "probe_pet")
    assert built
    built.clear()
    assert _dependency_probe_sql(pdb, "probe_pet") == first
    assert not built  # remembered
    assert _dependency_probe_sql(pdb, "other_table") != first  # per table
    assert built

    # once the query is cached, the probe finds the dependency
    assert not has_cache_dependencies(pdb, "probe_pet")
    names()
    assert has_cache_dependencies(pdb, "probe_pet")


def test_probe_sql_is_rebuilt_for_other_cache_tables(pdb: t.Any, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _dependency_probe_sql(pdb, "probe_pet")
    known = vars(pdb)["_typedal_dependency_probes"]
    _, dep_table, _ = known["probe_pet"]
    known["probe_pet"] = (object(), dep_table, "stale")  # as if the cache table was defined again
    assert _dependency_probe_sql(pdb, "probe_pet") == first
    assert known["probe_pet"][2] == first


@pytest.mark.parametrize("custom", ["subclass", "instance", "adapter"])
def test_custom_query_building_builds_the_probe_per_call(
    compat_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, custom: str
) -> None:
    class OwnWhere(TypeDAL):
        def where(self, *args: t.Any, **kwargs: t.Any) -> t.Any:
            return super().where(*args, **kwargs)

    db = make_db(compat_uri, tmp_path, cls=OwnWhere if custom == "subclass" else TypeDAL, enable_typedal_caching=True)
    try:
        db.define(ProbePet)
        if custom == "instance":
            vars(db)["where"] = db.where
        elif custom == "adapter":
            db._adapter._select = db._adapter._select
        assert not _stock_query_building(db)
        built = count_selects_built(monkeypatch)
        first = _dependency_probe_sql(db, "probe_pet")
        built.clear()
        assert _dependency_probe_sql(db, "probe_pet") == first
        assert built  # built again
        assert "probe_pet" not in vars(db)["_typedal_dependency_probes"]
    finally:
        drop_all(db)


@pytest.mark.parametrize("which", ["cache", "dependency"])
def test_common_filters_on_the_cache_tables_disable_the_probe(pdb: t.Any, which: str) -> None:
    cache, dependency = cache_models(pdb)
    table = (cache if which == "cache" else dependency)._table
    calls: list[str] = []
    table._common_filter = lambda query: calls.append("filter") or (table.id > 0)
    try:
        # the probe can't determine dependencies here. Regular invalidation passes its own query to the filter.
        assert has_cache_dependencies(pdb, "probe_pet")
        pdb.statements.clear()
        ProbePet.insert(name="d")
    finally:
        table._common_filter = None

    assert calls  # regular invalidation ran with the filter
    assert not any("LIMIT 1" in s and "typedal_cache_dependency" in s for s in pdb.statements)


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


def test_shadowed_db_where_table_still_builds_probe_sql(pdb: t.Any) -> None:
    vars(pdb)["where"] = pdb.probe_pet
    try:
        sql = _dependency_probe_sql(pdb, "probe_pet")
        assert sql is not None and "typedal_cache_dependency" in sql
        assert not has_cache_dependencies(pdb, "probe_pet")
    finally:
        del vars(pdb)["where"]


@pytest.mark.parametrize("kind", ["non_sql", "instance_delete", "class_delete"])
def test_non_sql_or_custom_delete_adapter_disables_the_probe(
    pdb: t.Any, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    adapter = pdb._adapter
    if kind == "non_sql":

        class FakeNoSQLAdapter:
            pass

        pdb._adapter = FakeNoSQLAdapter()
        try:
            assert _dependency_probe_sql(pdb, "probe_pet") is None
            assert has_cache_dependencies(pdb, "probe_pet")
        finally:
            pdb._adapter = adapter
        return
    if kind == "instance_delete":
        original = adapter.delete
        monkeypatch.setattr(adapter, "delete", lambda *a, **k: original(*a, **k))
    else:
        original = type(adapter).delete
        monkeypatch.setattr(type(adapter), "delete", lambda self, *a, **k: original(self, *a, **k))

    assert _dependency_probe_sql(pdb, "probe_pet") is None
    assert has_cache_dependencies(pdb, "probe_pet")
