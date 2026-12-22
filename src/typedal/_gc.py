"""Pausing Python's garbage collector while many rows are built."""

import contextlib
import gc
import threading
import typing as t

# building fewer rows than this creates too little garbage-collector work to be worth switching it off
GC_PAUSE_MIN_ROWS = 500
_GC_PAUSE = threading.Lock()


@contextlib.contextmanager
def paused_gc(row_count: int) -> t.Generator[None, None, None]:
    """
    Keep Python's cyclic garbage collector from running while `row_count` rows are built, if that's a lot of them.

    Building many rows allocates far more objects than it frees, which makes the collector walk the growing result
    over and over without finding anything. Reference counting goes on as usual, and cycles made in the block are
    found by the first collection after it.

    The collector is shared by all threads, so a pause has to end soon even when other threads keep starting new
    ones: only one block at a time can pause it, and blocks that start meanwhile don't extend that pause. For the same
    reason, don't wait for anything (such as the database) inside the block. A collector that was off stays off.
    """
    if row_count < GC_PAUSE_MIN_ROWS or not _GC_PAUSE.acquire(blocking=False):
        yield
        return

    was_enabled = gc.isenabled()  # nobody else pauses it now, so off means the application wants it off
    try:
        gc.disable()
        yield
    finally:
        if was_enabled:
            gc.enable()
        _GC_PAUSE.release()
