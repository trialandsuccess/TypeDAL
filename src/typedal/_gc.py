"""Pausing Python's garbage collector while many rows are built."""

import contextlib
import gc
import threading
import typing as t

# building fewer rows than this gives the garbage collector too little work to justify pausing it
GC_PAUSE_MIN_ROWS = 500
_GC_PAUSE = threading.Lock()


@contextlib.contextmanager
def paused_gc(row_count: int) -> t.Generator[None, None, None]:
    """
    Pause Python's cyclic garbage collector while building `row_count` rows if the count is high enough.

    Building many rows allocates far more objects than it frees. The collector repeatedly scans the growing result
    without finding anything to collect. Reference counting continues as usual. The first collection after the block
    finds any cycles created inside it.

    All threads share the collector, so each pause must end promptly even if other threads keep starting new blocks.
    Only one block can pause the collector at a time. Blocks that start during the pause don't extend it. For the same
    reason, don't wait for anything (such as the database) inside the block. A collector that was off stays off.
    """
    if row_count < GC_PAUSE_MIN_ROWS or not _GC_PAUSE.acquire(blocking=False):
        yield
        return

    was_enabled = gc.isenabled()  # no other block is pausing it, so if it is off, the application turned it off
    try:
        gc.disable()
        yield
    finally:
        if was_enabled:
            gc.enable()
        _GC_PAUSE.release()
