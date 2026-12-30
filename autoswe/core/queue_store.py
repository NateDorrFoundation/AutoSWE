import json

import portalocker

from autoswe.core.config import AUTOSWE_DIR, QUEUE_FILE
from autoswe.core.logging_utils import get_debug_logger, log

dbg = get_debug_logger()
_MISSING = object()


def _atomic_write(path, data) -> None:
    """Write JSON atomically via a temp file."""
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:
        dbg.error("_atomic_write: failed to write %s: %s", path, e, exc_info=True)
        raise


def _load_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError as e:
            dbg.warning("_load_json: corrupt JSON at %s (offset %d): %s", path, e.pos, e.msg)
            log(f"[WARN] corrupt JSON at {path}, resetting")
    return default


class LockedQueue:
    """Context manager that loads queue.json under a file lock (cross-platform)."""

    def __init__(self):
        self._lock_path = AUTOSWE_DIR / "data" / ".queue.lock"
        self._fh = None

    def __enter__(self):
        try:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            dbg.error("LockedQueue: cannot create lock dir %s: %s",
                      self._lock_path.parent, e, exc_info=True)
            raise
        self._fh = open(self._lock_path, "a+")
        try:
            portalocker.lock(self._fh, portalocker.LOCK_EX)
        except portalocker.LockException as e:
            dbg.error("LockedQueue: lock failed on %s: %s", self._lock_path, e, exc_info=True)
            self._fh.close()
            raise
        self.queue = _load_json(QUEUE_FILE, {})
        return self

    def __exit__(self, *_):
        _atomic_write(QUEUE_FILE, self.queue)
        portalocker.unlock(self._fh)
        self._fh.close()


def load_queue() -> dict:
    """Load queue.json under a brief exclusive lock, then release it.

    The lock is held only long enough to read the file (issue #173 F-12): the
    caller does its (potentially long) work *without* holding the lock and
    persists via :func:`save_queue`.
    """
    with LockedQueue() as lq:
        return lq.queue


def save_queue(
    queue: dict,
    *,
    baseline: dict | None = None,
    protected_slugs: set[str] | None = None,
) -> None:
    """Merge queue changes onto the latest on-disk state under the queue lock.

    ``baseline`` is the cycle-start snapshot.  When it is supplied, an entry
    equal to its baseline is left untouched, and a changed entry is merged by
    field: fields changed by the caller win, while unchanged fields retain a
    concurrent writer's value.  ``protected_slugs`` are deferred slugs and are
    never written, even if their in-memory snapshots changed.

    If a slug is absent from a supplied baseline but exists on disk now, its
    creation is concurrent.  With no baseline fields to compare safely, the
    fresh on-disk entry is preserved instead of overwritten wholesale.  If a
    baseline entry was concurrently deleted, a changed stale snapshot does not
    recreate it.

    A changed field is overwritten only while the fresh on-disk value still
    matches its baseline.  Fields absent from a legacy baseline are added only
    when absent on disk, preventing materialized defaults (for example
    ``autoswe_status=None``) from erasing a concurrent terminal state.

    Without ``baseline`` the original whole-entry merge behavior is retained
    for callers outside the poll cycle.  In both modes, ``bot_comment_ids`` is
    append-only and is unioned with the latest value so concurrent comment
    bookkeeping is not lost.
    """
    protected = protected_slugs or set()
    with LockedQueue() as lq:
        for slug, entry in queue.items():
            if slug in protected:
                continue

            on_disk_missing = slug not in lq.queue
            on_disk = lq.queue.get(slug)
            base = (
                baseline.get(slug, _MISSING)
                if baseline is not None
                else _MISSING
            )
            if baseline is not None and base is not _MISSING and entry == base:
                # Do not turn an unchanged stale snapshot into a write.  This
                # is what prevents an old queue entry from overwriting a
                # targeted worker's terminal transition.
                continue

            if baseline is None:
                # Backwards-compatible behavior for direct save_queue users.
                merged = dict(entry)
            elif on_disk_missing:
                if base is not _MISSING:
                    # The entry was deleted after the cycle snapshot.  Do not
                    # resurrect it from a stale in-memory patch.
                    continue
                merged = dict(entry)
            elif on_disk is None:
                merged = dict(entry)
            elif base is _MISSING or base is None:
                # The slug was absent at cycle start but was created by another
                # writer meanwhile.  There is no safe field-level diff, so keep
                # that writer's entry rather than clobbering it with our stale
                # snapshot.  The append-only comment-ID union is still applied.
                merged = dict(on_disk)
            else:
                merged = dict(on_disk)
                # Preserve explicit removals unless another writer changed
                # the same field after our baseline was taken.
                for key, old_value in base.items():
                    if (
                        key not in entry
                        and key in merged
                        and merged[key] == old_value
                    ):
                        merged.pop(key, None)
                for key, value in entry.items():
                    if key in base:
                        # A caller may overwrite a field only while the fresh
                        # on-disk value still equals the baseline.  If another
                        # writer changed (or removed) it, its value wins.
                        if (
                            value != base[key]
                            and key in merged
                            and merged[key] == base[key]
                        ):
                            merged[key] = value
                    elif key not in merged:
                        # A field absent from a legacy baseline is not evidence
                        # that the field is new on disk.  In particular, do not
                        # materialize ``autoswe_status=None`` over a concurrent
                        # terminal status.  Only add fields missing on disk.
                        merged[key] = value

            if on_disk is not None:
                ours = list(entry.get("bot_comment_ids") or [])
                theirs = list(on_disk.get("bot_comment_ids") or [])
                merged["bot_comment_ids"] = list(dict.fromkeys(ours + theirs))
            lq.queue[slug] = merged
