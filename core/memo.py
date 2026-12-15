"""Results kept between page runs (clicks, reloads) while nothing they depend on has changed.

The caller passes a key holding everything the result depends on (data version, prices, date, view);
a different key means recompute. Market data only and figures derived from the database: nothing
here leaves the app. A few entries per name are kept, so switching views back and forth stays fast."""
from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any, Callable, Hashable

_store: "OrderedDict[tuple, Any]" = OrderedDict()
_lock = threading.Lock()
MAX_ENTRIES = 40


def remember(name: str, key: Hashable, compute: Callable[[], Any]) -> Any:
    full = (name, key)
    with _lock:
        if full in _store:
            _store.move_to_end(full)
            return _store[full]
    value = compute()
    with _lock:
        _store[full] = value
        while len(_store) > MAX_ENTRIES:
            _store.popitem(last=False)
    return value


def clear() -> None:
    with _lock:
        _store.clear()
