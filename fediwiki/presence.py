"""Who on this server has a page open in the editor, so that two people don't write the same thing at once.

Kept in memory: fediwiki runs as one process, and after a restart it's soon known again.
"""

from __future__ import annotations

import threading
import time

STAYS = 10 * 60                     # seconds after someone opened the editor, or last typed in it

_lock = threading.Lock()
_editing: dict[int, dict[int, float]] = {}          # page: {user: when}


def touch(page_id: int, user_id: int) -> None:
    now = time.monotonic()
    with _lock:
        if len(_editing) > 1000:
            for key in [k for k, people in _editing.items() if max(people.values()) < now - STAYS]:
                del _editing[key]
        _editing.setdefault(page_id, {})[user_id] = now


def leave(page_id: int, user_id: int) -> None:
    with _lock:
        people = _editing.get(page_id, {})
        people.pop(user_id, None)
        if not people:
            _editing.pop(page_id, None)


def others(page_id: int, user_id: int) -> list[int]:
    """The ids of the other people who are editing the page."""
    now = time.monotonic()
    with _lock:
        return [who for who, when in _editing.get(page_id, {}).items() if who != user_id and when > now - STAYS]
