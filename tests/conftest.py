import os
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydal.helpers.classes import TimingHandler
from testcontainers.postgres import PostgresContainer

from src.typedal import TypeDAL

from .compat_support import drop_all, make_db

# pytest-typing runs pyright as a subprocess from a bare temporary directory, so
# pyright resolves its Python environment from PATH instead of from the
# interpreter running pytest. Whenever the active venv is not first on PATH, every
# project import comes back unresolved and all pyright checks fail. Putting this
# interpreter's directory first makes the checks depend on which venv runs pytest
# rather than on the shell's state.
os.environ["PATH"] = os.pathsep.join(filter(None, [str(Path(sys.executable).parent), os.environ.get("PATH")]))

postgres = PostgresContainer(
    dbname="postgres",
    username="someuser",
    password="somepass",
)


@pytest.fixture(scope="module", autouse=True)
def psql(request):
    postgres.ports = {
        5432: 9631,  # as set in valid.env
    }

    request.addfinalizer(postgres.stop)
    postgres.start()


@pytest.fixture
def dal_psql_uri(psql) -> str:
    conn_str = postgres.get_connection_url()
    return "postgres://" + conn_str.split("://")[-1]


@pytest.fixture
def dal_psql(dal_psql_uri: str):
    # function-scoped, so this runs once per test - which makes closing it mandatory rather
    # than tidy. Without the close each test leaves a Postgres connection open (idle in
    # transaction, since migrate=True runs DDL on it), and the container's default ceiling of
    # 100 is reached partway through the suite: everything from then on fails to connect with
    # `FATAL: sorry, too many clients already`.
    with tempfile.TemporaryDirectory() as d:
        db = TypeDAL(dal_psql_uri, attempts=1, migrate=True, enable_typedal_caching=False, folder=d)
        try:
            yield db
        finally:
            db.close()


@pytest.fixture
def dal_sqlite():
    with tempfile.TemporaryDirectory() as d:
        db = TypeDAL("sqlite:memory", enable_typedal_caching=False, folder=d)
        try:
            yield db
        finally:
            db.close()


@pytest.fixture(params=["dal_sqlite", "dal_psql"])
def dal_sql(request: pytest.FixtureRequest) -> TypeDAL:
    """Runs a test once per SQL backend."""
    return request.getfixturevalue(request.param)


def database_uri(request: pytest.FixtureRequest, folder: Path) -> str:
    if request.param == "postgres":
        return request.getfixturevalue("dal_psql_uri")
    return "sqlite:memory" if request.param == "sqlite:memory" else f"sqlite://{folder / 'test.db'}"


@pytest.fixture(params=["sqlite", "postgres"])
def db_uri(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    return database_uri(request, tmp_path)


@pytest.fixture
def async_workers() -> int | None:
    """
    The number of async workers of `db_concurrent` and `db_async`.

    Change it for one test with `@pytest.mark.parametrize("async_workers", [1])`, or for a file with its own fixture.
    """
    return None


@pytest.fixture
def db_concurrent(db_uri: str, tmp_path: Path, async_workers: int | None) -> Iterator[TypeDAL]:
    """A SQLite file or PostgreSQL, where one connection can read while another one writes."""
    db = make_db(db_uri, tmp_path, enable_typedal_caching=False, async_workers=async_workers)
    yield db
    drop_all(db)


@pytest.fixture
def db_cached(db_uri: str, tmp_path: Path) -> Iterator[TypeDAL]:
    """The same databases as `db_concurrent`, with caching."""
    db = make_db(db_uri, tmp_path, enable_typedal_caching=True)
    yield db
    drop_all(db)


@pytest.fixture(params=["sqlite:memory", "sqlite", "postgres"])
def db_async(request: pytest.FixtureRequest, tmp_path: Path, async_workers: int | None) -> Iterator[TypeDAL]:
    """The databases of `db_concurrent`, and SQLite in memory."""
    db = make_db(database_uri(request, tmp_path), tmp_path, enable_typedal_caching=False, async_workers=async_workers)
    yield db
    drop_all(db)


class Statement(str):
    thread: str


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> list[Statement]:
    """
    Record every SQL statement sent by any database after this fixture starts.

    Patch TypeDAL's existing handler to keep batching enabled. With an extra handler, TypeDAL inserts one row at a time
    so that handler sees each insert.
    """
    sent: list[Statement] = []
    before_execute = TimingHandler.before_execute

    def record(self: TimingHandler, command: str) -> None:
        statement = Statement(command)
        statement.thread = threading.current_thread().name
        sent.append(statement)
        before_execute(self, command)

    monkeypatch.setattr(TimingHandler, "before_execute", record)
    return sent
