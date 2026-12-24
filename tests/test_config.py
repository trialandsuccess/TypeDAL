import datetime as dt
import os
import shutil
import sqlite3
import tempfile
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from textwrap import dedent

import pytest
from contextlib_chdir import chdir
from edwh_migrate import Config as MigrateConfig

from src.typedal import TypeDAL, TypedField, TypedTable
from src.typedal.config import (
    TypeDALConfig,
    _load_dotenv,
    _load_toml,
    expand_env_vars_into_toml_values,
    load_config,
)
from src.typedal.fields import PointField, TimestampField, UUIDField


@pytest.fixture
def at_temp_dir():
    with tempfile.TemporaryDirectory() as d:
        with chdir(d):
            yield d


def _load_db_after_setup(dialect: str):
    config = load_config()
    db = TypeDAL(attempts=1)
    assert db._uri == config.database

    assert f"'dialect': '{dialect}'" in repr(config)

    return True


def test_load_toml(at_temp_dir):
    base = Path("pyproject.toml")
    base.write_text("# empty")

    with pytest.warns(UserWarning):
        # it should warn because the toml is empty
        assert _load_toml(False) == ("", {})
        assert _load_toml(None) == (str(base.resolve().absolute()), {})
        assert _load_toml(str(base)) == ("pyproject.toml", {})
        assert _load_toml(".") == (str(base.resolve().absolute()), {})


def test_load_dotenv(at_temp_dir):
    base = Path(".env")
    base.write_text("# empty")

    assert _load_dotenv(False)[0] == ""
    assert _load_dotenv(None)[0] == str(base.resolve().absolute())
    assert _load_dotenv(str(base))[0] == ".env"
    assert _load_dotenv(".")[0] == ".env"


def test_load_empty_config(at_temp_dir):
    assert _load_db_after_setup("sqlite")


def test_load_toml_config(at_temp_dir):
    examples = Path(__file__).parent / "configs"
    shutil.copy(examples / "valid.toml", "./pyproject.toml")

    assert _load_db_after_setup("sqlite")


def test_load_env_config(at_temp_dir):
    examples = Path(__file__).parent / "configs"
    shutil.copy(examples / "valid.env", "./.env")

    assert _load_db_after_setup("postgres")


def test_load_simple_config(at_temp_dir):
    examples = Path(__file__).parent / "configs"
    shutil.copy(examples / "valid.env", "./.env")
    shutil.copy(examples / "simple.toml", "./pyproject.toml")

    assert _load_db_after_setup("postgres")


def test_load_both_config(at_temp_dir):
    examples = Path(__file__).parent / "configs"
    shutil.copy(examples / "valid.env", "./.env")
    shutil.copy(examples / "valid.toml", "./pyproject.toml")

    assert _load_db_after_setup("postgres")


def test_converting(at_temp_dir):
    from edwh_migrate import Config as MigrateConfig
    from pydal2sql_core.state import Config as P2SConfig

    config = load_config()

    assert isinstance(config.to_migrate(), MigrateConfig)
    assert isinstance(config.to_pydal2sql(), P2SConfig)


def test_typescript_output_from_toml(at_temp_dir):
    Path("pyproject.toml").write_text(
        dedent("""
    [tool.typedal]
    typescript_output = "types/models.ts"
    """)
    )

    config = load_config()
    assert config.typescript_output == "types/models.ts"


def test_environ(at_temp_dir):
    os.environ["DB_URI"] = "sqlite:///tmp/db.sqlite"
    config = load_config(False, True)

    assert config.database == "sqlite:///tmp/db.sqlite"


def test_async_workers_has_a_config_default_matching_the_constructor(at_temp_dir):
    """Unset, the config carries the same `max(4, pool_size)` the constructor has always used."""
    config = load_config()

    assert config.pool_size == 1  # sqlite
    assert config.async_workers == 4  # the floor, not the pool size

    db = TypeDAL("sqlite:memory", attempts=1)
    assert db._async_workers._max_workers == config.async_workers == 4

    # above the floor it follows `pool_size`:
    Path("pyproject.toml").write_text(
        dedent("""
    [tool.typedal]
    database = "postgres://user:pass@localhost:9631/postgres"
    pool_size = 10
    """)
    )

    assert load_config().async_workers == 10


def test_async_workers_from_pyproject(at_temp_dir):
    """A value in `[tool.typedal]` reaches the pool, exactly like `pool_size` does."""
    Path("pyproject.toml").write_text(
        dedent("""
    [tool.typedal]
    database = "sqlite:memory"
    async_workers = 7
    """)
    )

    assert load_config().async_workers == 7

    db = TypeDAL(attempts=1)
    assert db._async_workers._max_workers == 7


def test_async_workers_from_env(at_temp_dir, monkeypatch):
    """`TYPEDAL_ASYNC_WORKERS` too, and as an int - env values arrive as strings."""
    monkeypatch.setenv("TYPEDAL_ASYNC_WORKERS", "9")

    config = load_config(_use_pyproject=False)

    assert config.async_workers == 9
    assert isinstance(config.async_workers, int)

    db = TypeDAL("sqlite:memory", attempts=1, use_pyproject=False)
    assert db._async_workers._max_workers == 9


def test_async_read_workers_is_off_unless_configured(at_temp_dir, monkeypatch):
    """Read-only workers are opt-in. The option defaults to 0 and works like any other configuration option."""
    assert load_config(_use_pyproject=False).async_read_workers == 0

    Path("pyproject.toml").write_text(
        dedent("""
    [tool.typedal]
    database = "sqlite:memory"
    async_read_workers = 3
    """)
    )
    assert load_config().async_read_workers == 3

    monkeypatch.setenv("TYPEDAL_ASYNC_READ_WORKERS", "5")
    config = load_config(_use_pyproject=False)
    assert config.async_read_workers == 5
    assert isinstance(config.async_read_workers, int)


def test_async_workers_kwarg_wins_from_the_config(at_temp_dir):
    """The keyword stays the last layer, as it is for every other setting."""
    Path("pyproject.toml").write_text(
        dedent("""
    [tool.typedal]
    database = "sqlite:memory"
    async_workers = 7
    """)
    )

    db = TypeDAL(attempts=1, async_workers=2)

    assert db._async_workers._max_workers == 2
    # via the config, like `pool_size` and `lazy_policy`, so the config is not left lying:
    assert db._config.async_workers == 2


@pytest.fixture
def clean_env(at_temp_dir, monkeypatch):
    """Clears TypeDAL settings from the environment, including any set by another test."""
    for name in list(os.environ):
        if name.lower().removeprefix("typedal_") in TypeDALConfig.__annotations__:
            monkeypatch.delenv(name)
    return monkeypatch


@pytest.mark.parametrize("value", ["${unclosed", "$", "a$b"])
def test_unrelated_environment_variables_are_ignored(clean_env, value):
    clean_env.setenv("UNRELATED", value)
    config = load_config()

    assert config.database == "sqlite:memory"
    assert "unrelated" not in vars(config)
    TypeDAL("sqlite:memory", attempts=1).close()


@pytest.mark.parametrize(
    ("toml", "env"),
    [
        ("", {"POOL_SIZE": "many"}),
        ("pool_size = 'many'", {}),
        ("database = 'sqlite://${unclosed'", {}),
        ("tables = 5", {"OTHER": "${unclosed"}),
    ],
)
def test_configuration_errors_do_not_show_the_environment(clean_env, toml, env):
    Path("pyproject.toml").write_text(f"[tool.typedal]\nfolder = 'x'\n{toml}")
    clean_env.setenv("UNRELATED", "unrelated-value")
    for name, value in env.items():
        clean_env.setenv(name, value)

    with pytest.raises(Exception) as caught:
        load_config()

    assert "unrelated-value" not in "".join(traceback.format_exception(caught.value))
    error: BaseException | None = caught.value
    while error:  # chained exceptions included
        assert "unrelated-value" not in f"{error!r} {error} {error.args} {vars(error)}"
        error = error.__cause__ or error.__context__


def test_dollar_signs_in_environment_values_are_kept(clean_env):
    uri = "postgres://app:pa$word${x:y}@localhost/app"
    clean_env.setenv("TYPEDAL_DATABASE", uri)
    config = load_config()
    assert config.database == uri
    MigrateConfig.clear()  # it is a singleton
    assert config.to_migrate().migrate_uri == uri
    MigrateConfig.clear()

    # pyproject.toml can still use variables, and their values are expanded only once
    clean_env.delenv("TYPEDAL_DATABASE")
    clean_env.setenv("DB_PASSWORD", "pa$word")
    Path("pyproject.toml").write_text(
        """[tool.typedal]\ndatabase = 'postgres://app:${DB_PASSWORD:none}@localhost/app'"""
    )
    assert load_config().database == "postgres://app:pa$word@localhost/app"
    assert load_config(_use_env=False).database == "postgres://app:none@localhost/app"


def test_expand_env_vars():
    # str
    input_str = "${MYVALUE:default}"
    data = {"myvar": input_str}
    expand_env_vars_into_toml_values(data, {})
    assert data["myvar"] == input_str

    expand_env_vars_into_toml_values(data, {"unrelated": "data"})
    assert data["myvar"] == "default"

    data = {"myvar": input_str}
    expand_env_vars_into_toml_values(data, {"myvalue": "123"})

    assert data["myvar"] == "123"

    # list
    data = {"myvar": [input_str, input_str]}
    expand_env_vars_into_toml_values(data, {"myvalue": "456"})

    assert data["myvar"] == ["456", "456"]

    # dict
    data = {"myvar": {"value": input_str}}
    expand_env_vars_into_toml_values(data, {"myvalue": "789"})
    assert data["myvar"]["value"] == "789"

    # other - non-str
    data = {"myvar": None, "mynumber": 123}
    expand_env_vars_into_toml_values(data, {"myvalue": "789"})
    assert data["myvar"] is None
    assert data["mynumber"] == 123


# note: these are not really 'config' specific but we already have access to postgres here so good enough:


def test_timestamp_fields_sqlite(at_temp_dir):
    db = TypeDAL("sqlite:memory")

    class Timestamp(TypedTable):
        ts = TimestampField(default=dt.datetime.now)
        dt = TypedField(dt.datetime, default=dt.datetime.now)

        ts_optional: TypedField[datetime | None] = TimestampField(default=None, notnull=False)

    db.define(Timestamp)

    row = Timestamp.insert(ts_optional=None)

    # old:
    assert isinstance(row.dt, dt.datetime), "not a datetime"
    assert "." not in str(row.dt)  # no ms precision

    # new:
    assert isinstance(row.ts, dt.datetime), "not a datetime"
    assert "." in str(row.ts)  # ms precision
    assert row.ts_optional is None

    assert '"ts" timestamp NOT NULL' in Timestamp._sql()


def test_timestamp_fields_psql(at_temp_dir):
    examples = Path(__file__).parent / "configs"
    shutil.copy(examples / "valid.env", "./.env")
    shutil.copy(examples / "simple.toml", "./pyproject.toml")

    assert _load_db_after_setup("postgres")
    db = TypeDAL(attempts=1)

    class Timestamp(TypedTable):
        ts = TimestampField(default=dt.datetime.now)
        dt = TypedField(dt.datetime, default=dt.datetime.now)

        ts_optional: TypedField[datetime | None] = TimestampField(default=None, notnull=False)

    db.define(Timestamp)

    row = Timestamp.insert(ts_optional=None)

    # old:
    assert isinstance(row.dt, dt.datetime), "not a datetime"
    assert "." not in str(row.dt)  # no ms precision

    # new:
    assert isinstance(row.ts, dt.datetime), "not a datetime"
    assert "." in str(row.ts)  # ms precision
    assert row.ts_optional is None

    assert '"ts" timestamp NOT NULL' in Timestamp._sql()


def test_point_fields_sqlite(at_temp_dir):
    db = TypeDAL("sqlite:memory")

    class Point(TypedTable):
        pt = PointField()

    class OptionalPoint(TypedTable):
        maybe_pt = PointField(notnull=False)

    db.define(Point)
    db.define(OptionalPoint)

    row1 = Point.insert(pt=(1, 0))
    row2 = Point.insert(pt="(1, 0)")

    assert row1.pt == row2.pt

    x, y = row1.pt
    assert x == 1
    assert y == 0

    with pytest.raises(Exception):
        Point.insert(pt=123)

    with pytest.raises(Exception):
        Point.insert(pt="123")

    with pytest.raises(Exception):
        Point.insert(pt=())

    db.rollback()

    row3 = OptionalPoint.insert(maybe_pt=())
    assert row3.maybe_pt == ()

    assert '"pt" point NOT NULL' in Point._sql()


def test_point_fields_psql(at_temp_dir):
    examples = Path(__file__).parent / "configs"
    shutil.copy(examples / "valid.env", "./.env")
    shutil.copy(examples / "simple.toml", "./pyproject.toml")

    assert _load_db_after_setup("postgres")
    db = TypeDAL(attempts=1)

    class Point(TypedTable):
        pt = PointField()

    class OptionalPoint(TypedTable):
        maybe_pt = PointField(notnull=False)

    db.define(Point)
    db.define(OptionalPoint)

    row1 = Point.insert(pt=(1, 0))
    row2 = Point.insert(pt="(1, 0)")

    assert row1.pt == row2.pt

    x, y = row1.pt
    assert x == 1
    assert y == 0

    with pytest.raises(Exception):
        Point.insert(pt=123)

    with pytest.raises(Exception):
        Point.insert(pt="123")

    with pytest.raises(Exception):
        Point.insert(pt=())

    db.rollback()

    row3 = OptionalPoint.insert(maybe_pt="()")
    assert row3.maybe_pt == ()

    assert '"pt" point NOT NULL' in Point._sql()
    assert "NOT NULL" not in OptionalPoint._sql()


def test_uuid_fields_psql(at_temp_dir):
    examples = Path(__file__).parent / "configs"
    shutil.copy(examples / "valid.env", "./.env")
    shutil.copy(examples / "simple.toml", "./pyproject.toml")

    assert _load_db_after_setup("postgres")
    db = TypeDAL(attempts=1)

    class UUIDTable(TypedTable):
        gid = UUIDField(default=uuid.uuid4)

    db.define(UUIDTable)

    row = UUIDTable.insert()

    assert isinstance(row.gid, uuid.UUID)

    with pytest.raises(Exception):
        UUIDTable.insert(gid="not-a-uuid")

    assert '"gid" uuid NOT NULL' in UUIDTable._sql()


def test_uuid_fields_sqlite(at_temp_dir):
    db = TypeDAL("sqlite:memory")

    class UUIDTable(TypedTable):
        gid = UUIDField(default=uuid.uuid4)

    db.define(UUIDTable)

    row = UUIDTable.insert()

    assert isinstance(row.gid, uuid.UUID)

    with pytest.raises(Exception):
        UUIDTable.insert(gid="not-a-uuid")

    assert '"gid" uuid NOT NULL' in UUIDTable._sql()


def test_null_uuidfield(at_temp_dir):
    db = TypeDAL("sqlite:memory")

    @db.define
    class MaybeUUIDTable(TypedTable):
        gid = UUIDField(notnull=False)

    with_nothing = MaybeUUIDTable.insert()
    with_str = MaybeUUIDTable.insert(gid="")
    with_none = MaybeUUIDTable.insert(gid=None)

    assert with_nothing.gid is None
    assert with_str.gid is None
    assert with_none.gid is None


def test_cache_migrate_disabled():
    try:
        os.environ["TYPEDAL_MIGRATE"] = "0"

        db = TypeDAL("sqlite:memory")

        assert db._migrate == False
        with pytest.raises(sqlite3.OperationalError):
            # should raise NotFound because migrate is disabled:
            assert db.executesql("""
            select * from typedal_cache;
            """)

    finally:
        del os.environ["TYPEDAL_MIGRATE"]
