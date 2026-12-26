"""Feedback from the site's "Feedback" form.

A visitor's message, the page they were on and, only if they typed one, an address to reply to. Kept until it
has been read; nothing about who sent it (no IP, no account). Nothing in this service reads the messages back
out over the internet: a job on the owner's own computer collects them from inside the cluster and emails them
(~/chkm8/coe_feedback.py), so the server holds no mail password and the messages have no public address.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

KEEP_DAYS = 90      # delivered messages are deleted after this long
MAX_WAITING = 500   # undelivered messages kept at most: a flood can't fill the disk


class Feedback:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("""CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
                page TEXT NOT NULL, message TEXT NOT NULL, contact TEXT NOT NULL, context TEXT NOT NULL, sent REAL)""")
            self.db.commit()

    def add(self, message: str, page: str, contact: str, context: str) -> bool:
        with self.lock:
            if self.db.execute("SELECT count(*) FROM feedback WHERE sent IS NULL").fetchone()[0] >= MAX_WAITING:
                return False
            self.db.execute("INSERT INTO feedback (at, page, message, contact, context) VALUES (?,?,?,?,?)",
                            (time.time(), page, message, contact, context))
            self.db.commit()
        return True

    def prune(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM feedback WHERE sent IS NOT NULL AND sent < ?", (time.time() - KEEP_DAYS * 86400,))
            self.db.commit()
