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
            self.db.commit()

    def add(self, payload: str) -> str:
        if not PAYLOAD_RE.match(payload):
            raise ValueError("bad payload")
        with self.lock:
            # the same character shared twice gets the same link
            row = self.db.execute("SELECT id FROM shares WHERE payload = ?", (payload,)).fetchone()
            if row:
                return row[0]
            while True:
                sid = secrets.token_urlsafe(6)  # 8 characters, 48 random bits
                try:
                    self.db.execute("INSERT INTO shares (id, payload, day) VALUES (?, ?, ?)", (sid, payload, int(time.time() // 86400)))
                    self.db.commit()
                    return sid
                except sqlite3.IntegrityError:
                    continue

    def get(self, sid: str) -> tuple[str, int] | None:
        """(payload, views) or None."""
        if not ID_RE.match(sid):
            return None
        with self.lock:
            row = self.db.execute("SELECT payload, day, views FROM shares WHERE id = ?", (sid,)).fetchone()
        if not row or (time.time() // 86400 - row[1]) * 86400 > self.keep:
            return None
        return row[0], row[2]

    def view(self, sid: str) -> int | None:
        """Count one view; returns the new total (None if the link doesn't exist)."""
        if not ID_RE.match(sid):
            return None
        with self.lock:
            self.db.execute("UPDATE shares SET views = views + 1 WHERE id = ?", (sid,))
            self.db.commit()
            row = self.db.execute("SELECT views FROM shares WHERE id = ?", (sid,)).fetchone()
        return row[0] if row else None

    def prune(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM shares WHERE day < ?", (int((time.time() - self.keep) // 86400),))
            self.db.commit()
