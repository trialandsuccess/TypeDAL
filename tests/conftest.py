import os
import sys
import tempfile
import threading
from pathlib import Path

import pytest
from pydal.helpers.classes import TimingHandler
from testcontainers.postgres import PostgresContainer

from src.typedal import TypeDAL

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


class Statement(str):
    """An SQL statement and the name of the thread that sent it."""

    thread: str


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> list[Statement]:
    """
    Every SQL statement that is sent from here on, by any database.

    This patches a handler that TypeDAL always has. Adding another execution handler would turn off batching, because
    TypeDAL then inserts row by row, to show that handler every row.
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
