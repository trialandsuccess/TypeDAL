import contextlib
import gc
import threading
import typing as t

GC_PAUSE_MIN_ROWS = 500
_GC_PAUSE = threading.Lock()


@contextlib.contextmanager
def paused_gc(row_count: int) -> t.Generator[None, None, None]:
    """
    The garbage collector pauses in all threads.

    Don't wait for the database or call application code inside the block.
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
