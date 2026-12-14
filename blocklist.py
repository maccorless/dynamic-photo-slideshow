"""Persistent "never show again" list for the slideshow.

Photos are identified by their Apple Photos UUID. The list lives in a small JSON file next to
the other cache files, is written atomically, and never touches the Photos library itself
(nothing is hidden or deleted in Photos). Remove an entry (or delete the file) to show a
photo again.
"""
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional


class BlockList:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.logger = logging.getLogger(__name__)
        self._lock = threading.Lock()
        self._items: Dict[str, Dict] = {}     # uuid -> {"filename": str, "added": epoch seconds}
        self._order: List[str] = []           # insertion order, for undo
        self._load()

    # ---- queries -------------------------------------------------------------------------
    def __contains__(self, uuid) -> bool:
        return uuid in self._items

    def __len__(self) -> int:
        return len(self._items)

    def uuids(self) -> set:
        return set(self._items)

    def entries(self) -> List[Dict]:
        """Blocked photos as {uuid, filename, added}, newest first (a snapshot copy)."""
        with self._lock:
            rows = [{"uuid": u, "filename": v.get("filename", ""), "added": v.get("added", 0)}
                    for u, v in self._items.items()]
        rows.sort(key=lambda r: r["added"], reverse=True)
        return rows

    # ---- changes -------------------------------------------------------------------------
    def add(self, uuid: Optional[str], filename: str = "") -> bool:
        """Block a photo. Returns True if it was newly added."""
        if not uuid:
            return False
        with self._lock:
            if uuid in self._items:
                return False
            self._items[uuid] = {"filename": filename or "", "added": int(time.time())}
            self._order.append(uuid)
            self._save_locked()
        self.logger.info(f"Blocked photo {filename or uuid} ({len(self._items)} blocked)")
        return True

    def add_many(self, entries: Iterable) -> List[str]:
        """Block several (uuid, filename) pairs; returns the uuids newly added."""
        added = []
        for uuid, filename in entries:
            if self.add(uuid, filename):
                added.append(uuid)
        return added

    def remove(self, uuid: str) -> bool:
        with self._lock:
            if uuid not in self._items:
                return False
            del self._items[uuid]
            if uuid in self._order:
                self._order.remove(uuid)
            self._save_locked()
        self.logger.info(f"Unblocked photo {uuid}")
        return True

    def undo_last(self, count: int = 1) -> List[str]:
        """Unblock the most recently blocked photos. Returns the uuids restored."""
        restored = []
        for _ in range(max(1, count)):
            with self._lock:
                uuid = self._order[-1] if self._order else None
            if uuid is None:
                break
            if self.remove(uuid):
                restored.append(uuid)
        return restored

    # ---- persistence ---------------------------------------------------------------------
    def _load(self) -> None:
        try:
            if not self.path.exists():
                return
            data = json.loads(self.path.read_text())
            items = data.get("blocked", {}) if isinstance(data, dict) else {}
            if not isinstance(items, dict):
                raise ValueError("'blocked' is not an object")
            self._items = {str(k): v for k, v in items.items() if isinstance(v, dict)}
            self._order = sorted(self._items, key=lambda u: self._items[u].get("added", 0))
        except Exception as e:
            # Keep the unreadable file for inspection; start empty rather than crash.
            backup = self.path.with_name(f"{self.path.name}.corrupt-{int(time.time())}")
            self.logger.error(f"Blocklist unreadable ({e}); moved to {backup}")
            try:
                os.replace(self.path, backup)
            except OSError:
                pass
            self._items, self._order = {}, []

    def _save_locked(self) -> bool:
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=self.path.name + ".", suffix=".tmp")
            with os.fdopen(fd, "w") as f:
                json.dump({"version": 1, "blocked": self._items}, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            tmp = None
            return True
        except Exception as e:
            self.logger.error(f"Could not save blocklist: {e}")
            return False
        finally:
            if tmp and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
