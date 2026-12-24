import contextlib
import gc
import threading
import typing as t

GC_PAUSE_MIN_ROWS = 500
_GC_PAUSE = threading.Lock()


@contextlib.contextmanager
def paused_gc(row_count: int) -> t.Generator[None, None, None]:
    """
    Pause Python's garbage collector while building `row_count` rows, if there are enough to make a difference.

    The pause affects all threads, so don't wait for the database or call application code inside the block. A pause
    that starts during another one doesn't extend it, so the collector still gets to run when threads keep building
    rows. If the application turned the collector off, it stays off.
    """
    if row_count < GC_PAUSE_MIN_ROWS or not _GC_PAUSE.acquire(blocking=False):
        yield
        return

    was_enabled = gc.isenabled()
    try:
        gc.disable()
        yield
    finally:
        if was_enabled:
            gc.enable()
        _GC_PAUSE.release()
