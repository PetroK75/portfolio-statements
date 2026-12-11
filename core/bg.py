"""Run slow, independent lookups (prices, news) at the same time instead of one after another.
The work runs outside the page script, so it must not draw anything; results land in Streamlit's caches,
and a later call with the same arguments waits for the running one instead of fetching again."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor


class Background:
    """Starts fn(*args) now; result() waits for it and returns its value (or raises its error)."""

    def __init__(self, fn, *args, **kwargs):
        self._value = self._error = None
        self._thread = threading.Thread(target=self._run, args=(fn, args, kwargs), daemon=True)
        self._thread.start()

    def _run(self, fn, args, kwargs):
        try:
            self._value = fn(*args, **kwargs)
        except BaseException as e:  # noqa: BLE001 - handed to whoever asks for the result
            self._error = e

    def result(self, timeout=None):
        self._thread.join(timeout)
        if self._error is not None:
            raise self._error
        return self._value


def pmap(fn, items, workers: int = 8) -> list:
    """[fn(x) for x in items], up to `workers` at a time, in the same order."""
    items = list(items)
    if len(items) <= 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as ex:
        return list(ex.map(fn, items))
