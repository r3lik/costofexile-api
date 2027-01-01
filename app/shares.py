"""Short share links for characters.

The site packs a character (gear, name, the prices it saw) into a compressed string and asks us for a short id,
so the link fits in a Discord message. We keep that string as-is next to its id and the day it was made; no IP,
no account, nothing else. Links stop working a year after they were made.
"""
from __future__ import annotations

import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path

PAYLOAD_RE = re.compile(r"^[A-Za-z0-9_-]{16,12000}$")  # base64url text, at most ~9 KB of compressed data
ID_RE = re.compile(r"^[A-Za-z0-9_-]{8}$")


class ShareStore:
    def __init__(self, path: Path, keep_days: int = 365):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.keep = keep_days * 86400
        with self.lock:
            # day = whole days since 1970: enough to expire links, without an exact timestamp
            self.db.execute("CREATE TABLE IF NOT EXISTS shares (id TEXT PRIMARY KEY, payload TEXT NOT NULL, day INTEGER NOT NULL)")
            # view counter, added later: a plain number per link
            if "views" not in [r[1] for r in self.db.execute("PRAGMA table_info(shares)")]:
                self.db.execute("ALTER TABLE shares ADD COLUMN views INTEGER NOT NULL DEFAULT 0")
            # A character gets a new link whenever its prices or gear change. root = the first link of that
            # character, so the view count is the character's (all its links together) and doesn't restart at 0.
            if "root" not in [r[1] for r in self.db.execute("PRAGMA table_info(shares)")]:
                self.db.execute("ALTER TABLE shares ADD COLUMN root TEXT")
                self.db.execute("CREATE INDEX IF NOT EXISTS shares_root ON shares (root)")
            # The public "Recently priced" list. listed = the page asked for this character to be on it (only links
            # made since the list existed can be: older ones stay 0). hidden = the operator took it off the list.
            for col in ("listed", "hidden"):
                if col not in [r[1] for r in self.db.execute("PRAGMA table_info(shares)")]:
                    self.db.execute(f"ALTER TABLE shares ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
            self.db.commit()

    def _total(self, sid: str) -> int:
        """Views of every link of the same character as sid (call with the lock held)."""
        row = self.db.execute("SELECT root FROM shares WHERE id = ?", (sid,)).fetchone()
        root = (row and row[0]) or sid
        return self.db.execute("SELECT COALESCE(SUM(views), 0) FROM shares WHERE id = ? OR root = ?", (root, root)).fetchone()[0]

    def add(self, payload: str, prev: str | None = None, listed: bool | None = None) -> str:
        """prev = the link this character had before (its page sends it): the new link joins that one's family.
        listed: True puts this link on the Recently priced list, False takes the character's links off it, None
        (pages from before the list) leaves things as they are."""
        if not PAYLOAD_RE.match(payload):
            raise ValueError("bad payload")
        with self.lock:
            root = None
            if prev and ID_RE.match(prev):
                p = self.db.execute("SELECT id, root FROM shares WHERE id = ?", (prev,)).fetchone()
                root = p and (p[1] or p[0])
            if listed is False and root:
                self.db.execute("UPDATE shares SET listed = 0 WHERE id = ? OR root = ?", (root, root))
            # once the operator has taken a character off the list, its later links stay off
            gone = bool(root and self.db.execute("SELECT 1 FROM shares WHERE (id = ? OR root = ?) AND hidden = 1 LIMIT 1", (root, root)).fetchone())
            # the same character shared twice gets the same link
            row = self.db.execute("SELECT id FROM shares WHERE payload = ?", (payload,)).fetchone()
            if row:
                if listed is not None:
                    self.db.execute("UPDATE shares SET listed = ? WHERE id = ?", (int(listed), row[0]))
                self.db.commit()
                return row[0]
            while True:
                sid = secrets.token_urlsafe(6)  # 8 characters, 48 random bits
                try:
                    self.db.execute("INSERT INTO shares (id, payload, day, root, listed, hidden) VALUES (?, ?, ?, ?, ?, ?)",
                                    (sid, payload, int(time.time() // 86400), root, int(bool(listed)), int(gone)))
                    self.db.commit()
                    return sid
                except sqlite3.IntegrityError:
                    continue

    def get(self, sid: str) -> tuple[str, int] | None:
        """(payload, views) or None."""
        if not ID_RE.match(sid):
            return None
        with self.lock:
            row = self.db.execute("SELECT payload, day FROM shares WHERE id = ?", (sid,)).fetchone()
            total = self._total(sid) if row else 0
        if not row or (time.time() // 86400 - row[1]) * 86400 > self.keep:
            return None
        return row[0], total

    def view(self, sid: str) -> int | None:
        """Count one view; returns the new total (None if the link doesn't exist)."""
        if not ID_RE.match(sid):
            return None
        with self.lock:
            self.db.execute("UPDATE shares SET views = views + 1 WHERE id = ?", (sid,))
            self.db.commit()
            row = self.db.execute("SELECT views FROM shares WHERE id = ?", (sid,)).fetchone()
            return self._total(sid) if row else None

    def recent(self, days: int = 7, cap: int = 5000) -> tuple[list[tuple[str, str, int, int, int]], int]:
        """The newest link of each character made in the last `days` days, newest first:
        ([(id, payload, day, links of that character in the window, views of those links)], characters in all).
        Every link in the window is counted (ids only, which is cheap); payloads are read for the newest `cap`
        characters only, since each one is about 3 KB and takes about a millisecond to unpack."""
        since = int(time.time() // 86400) - max(0, days - 1)
        with self.lock:
            fams: dict[str, list] = {}
            for sid, day, views, root in self.db.execute("SELECT id, day, views, root FROM shares WHERE day >= ? ORDER BY rowid DESC", (since,)):
                f = fams.setdefault(root or sid, [sid, day, 0, 0])
                f[2] += 1
                f[3] += views
            top = list(fams.values())[:cap]
            out = []
            for sid, day, links, views in top:
                row = self.db.execute("SELECT payload FROM shares WHERE id = ?", (sid,)).fetchone()
                if row:
                    out.append((sid, row[0], day, links, views))
        return out, len(fams)

    def listed(self, cap: int = 300) -> list[tuple[str, str]]:
        """The Recently priced list: the newest listed link of each character, newest first, as (id, payload)."""
        seen, out = set(), []
        with self.lock:
            for sid, payload, root in self.db.execute("SELECT id, payload, root FROM shares WHERE listed = 1 AND hidden = 0 ORDER BY rowid DESC LIMIT ?", (cap * 4,)):
                if (root or sid) not in seen:
                    seen.add(root or sid)
                    out.append((sid, payload))
        return out[:cap]

    def hide(self, sid: str) -> bool:
        """Take a character (every link of it) off the Recently priced list for good. The links keep working."""
        if not ID_RE.match(sid):
            return False
        with self.lock:
            row = self.db.execute("SELECT id, root FROM shares WHERE id = ?", (sid,)).fetchone()
            if not row:
                return False
            root = row[1] or row[0]
            self.db.execute("UPDATE shares SET hidden = 1 WHERE id = ? OR root = ?", (root, root))
            self.db.commit()
        return True

    def prune(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM shares WHERE day < ?", (int((time.time() - self.keep) // 86400),))
            self.db.commit()
