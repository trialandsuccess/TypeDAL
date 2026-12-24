import typing as t
from pathlib import Path

from pydal.objects import Row, Rows

from src.typedal import TypeDAL
from src.typedal.pydal_compat import PYDAL_BACKENDS_LAYOUT

if PYDAL_BACKENDS_LAYOUT:
    from pydal.backend_base import adapters, dialects, for_type, parsers, representers
    from pydal.backends.sqlite import SQLiteRepresenter
else:
    from pydal.adapters import adapters
    from pydal.dialects import dialects
    from pydal.parsers import for_type, parsers
    from pydal.representers import representers
    from pydal.representers.sqlite import SQLiteRepresenter

__all__ = ["SQLiteRepresenter", "adapters", "dialects", "for_type", "parsers", "representers"]


def is_postgres(db: t.Any) -> bool:
    return db._dbname == "postgres"


def make_db(uri: str, folder: Path, cls: type[TypeDAL] = TypeDAL, **kwargs: t.Any) -> t.Any:
    kwargs.setdefault("migrate", True)
    return cls(uri, folder=str(folder), use_pyproject=False, use_env=False, attempts=1, **kwargs)


def drop_all(db: t.Any) -> None:
    try:
        db._shutdown_async_workers()
        db.rollback()
        if is_postgres(db):
            # limit how long teardown waits to drop tables if a test leaves a connection open
            db.executesql("SET lock_timeout = '5s';")
            for name in reversed(list(db.tables)):
                db[name].drop("cascade")
            db.commit()
    finally:
        db.close()


def norm(value: t.Any) -> t.Any:
    if isinstance(value, Rows):
        return {
            "type": type(value).__name__,
            "colnames": list(value.colnames),
            "compact": value.compact,
            "records": [norm(r) for r in value.records],
            "iterated": [norm(r) for r in value],
        }
    if isinstance(value, Row):
        return [type(value).__name__, [(k, norm(v)) for k, v in value.__dict__.items()]]
    if isinstance(value, dict):
        return [type(value).__name__, [(k, norm(v)) for k, v in value.items()]]
    if isinstance(value, (list, tuple)):
        return [type(value).__name__, [norm(v) for v in value]]
    if callable(value) or hasattr(value, "query"):
        return ("<callable>", type(value).__name__)
    return (type(value).__name__, repr(value))
