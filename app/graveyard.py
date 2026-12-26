"""The Graveyard: Hardcore characters their players marked as dead and chose to list publicly.

The site sends the same packed character it uses for share links. We keep a share link for it (so every entry
opens the character as it died) and a small row for the list: name, level, class, gear value, date, killer,
epitaph, time played, the three most valuable items. No IP, no account.

The gear value is worked out HERE, not taken from the browser: uniques from our own daily price history,
rares from the trade prices the player's searches found (each capped, since we can't re-check them). The gear
itself comes from a Path of Building code, which can't be verified with GGG yet; the page says so.

Removing: adding an entry returns a random token that only the player's browser keeps; with it the entry can be
deleted. We store only a hash of the token.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from datetime import date
from pathlib import Path

RARE_CAP = 500.0          # div: highest value we'll count for one rare item from the player's own searches
CTRL = re.compile(r"[\x00-\x1f\x7f]")


def clean(s, n: int) -> str:
    return " ".join(CTRL.sub(" ", str(s or "")).split())[:n]


class Graveyard:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("""CREATE TABLE IF NOT EXISTS graves (
                id TEXT PRIMARY KEY, share TEXT UNIQUE NOT NULL, league TEXT NOT NULL, name TEXT, level INTEGER,
                asc TEXT, cls TEXT, value REAL, items TEXT, died TEXT, killer TEXT, epitaph TEXT, played INTEGER,
                added INTEGER NOT NULL, token TEXT NOT NULL)""")
            self.db.execute("CREATE INDEX IF NOT EXISTS graves_league ON graves (league, added)")
            cols = [r[1] for r in self.db.execute("PRAGMA table_info(graves)")]
            for c in ("priced", "nitems"):   # added later: how many of the items had a price when listed
                if c not in cols:
                    self.db.execute(f"ALTER TABLE graves ADD COLUMN {c} INTEGER")
            self.db.commit()

    @staticmethod
    def value(p: dict, league: str, unique_price) -> tuple[float, list, int, int]:
        """Server-side gear value, top 3 items, items priced, items. unique_price(key) -> div or None (our price history)."""
        items, px, out = p["char"].get("items") or [], p.get("px") or [], []
        for i, it in enumerate(items[:60]):
            if not isinstance(it, dict):
                continue
            name, base, rar = clean(it.get("name"), 80), clean(it.get("base"), 80), it.get("rarity")
            v = None
            if rar == "unique":
                v = unique_price(f"u:{name}|{base}")
            elif i < len(px) and isinstance(px[i], dict) and isinstance(px[i].get("div"), (int, float)):
                v = max(0.0, min(float(px[i]["div"]), RARE_CAP))
            if v:
                out.append((name or base, "u" if rar == "unique" else "r", round(v, 3)))
        out.sort(key=lambda x: -x[2])
        return round(sum(x[2] for x in out), 3), out[:3], len(out), len([i for i in items[:60] if isinstance(i, dict)])

    def add(self, share_id: str, p: dict, league: str, unique_price, token: str | None = None) -> tuple[str, str]:
        c, rip = p["char"], p.get("rip") if isinstance(p.get("rip"), dict) else {}
        died = str(rip.get("date") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", died) or died > date.today().isoformat():
            died = date.today().isoformat()
        level = int(c["level"]) if str(c.get("level") or "").isdigit() and 0 < int(c["level"]) <= 100 else None
        asc = clean(c.get("asc"), 40) if c.get("asc") not in (None, "", "—") else ""
        played = int(p["played"]) if isinstance(p.get("played"), (int, float)) and 0 < p["played"] < 60 * 24 * 365 else None
        val, top, npriced, nitems = self.value(p, league, unique_price)
        row = (share_id, league, clean(c.get("name"), 40) or (asc or clean(c.get("cls"), 40)), level, asc,
               clean(c.get("cls"), 40), val, json.dumps(top, separators=(",", ":")), died, clean(rip.get("cause"), 60),
               clean(rip.get("epitaph"), 80), played, npriced, nitems)
        with self.lock:
            old = self.db.execute("SELECT id, token FROM graves WHERE share = ?", (share_id,)).fetchone()
            if not old:   # character names are unique in the game: the same name + class in this league is the same character
                old = self.db.execute("SELECT id, token FROM graves WHERE league = ? AND lower(name) = lower(?) AND cls = ?",
                                      (row[1], row[2], row[5])).fetchone()
            if not old and token:   # an update from the owner: the character changed (re-priced, re-imported), so its share id did too
                h = hashlib.sha256(token.encode()).hexdigest()
                old = self.db.execute("SELECT id, token FROM graves WHERE token = ?", (h,)).fetchone()
            if old:  # the same character again: only its owner (token) may update it
                if not token or hashlib.sha256(token.encode()).hexdigest() != old[1]:
                    raise PermissionError("already listed")
                self.db.execute("""UPDATE graves SET share=?, league=?, name=?, level=?, asc=?, cls=?, value=?, items=?, died=?,
                                   killer=?, epitaph=?, played=?, priced=?, nitems=? WHERE id=?""", (*row, old[0]))
                self.db.commit()
                return old[0], token
            gid, tok = secrets.token_urlsafe(6)[:8], token or secrets.token_urlsafe(24)
            self.db.execute("""INSERT INTO graves (id, share, league, name, level, asc, cls, value, items, died, killer, epitaph,
                               played, priced, nitems, added, token) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (gid, *row, int(time.time()), hashlib.sha256(tok.encode()).hexdigest()))
            self.db.commit()
            return gid, tok

    def remove(self, gid: str, token: str) -> bool:
        with self.lock:
            n = self.db.execute("DELETE FROM graves WHERE id = ? AND token = ?",
                                (gid, hashlib.sha256(token.encode()).hexdigest())).rowcount
            self.db.commit()
        return n > 0

    def list(self, league: str, limit: int = 2000) -> dict:
        with self.lock:
            rows = self.db.execute("""SELECT id, share, name, level, asc, cls, value, items, died, killer, epitaph, played, added, priced, nitems
                                      FROM graves WHERE league = ? ORDER BY added DESC LIMIT ?""", (league, limit)).fetchall()
            n, lost, top = self.db.execute("SELECT COUNT(*), COALESCE(SUM(value),0), MAX(level) FROM graves WHERE league = ?",
                                           (league,)).fetchone()
        keys = ("id", "share", "name", "level", "asc", "cls", "value", "items", "died", "killer", "epitaph", "played", "added", "priced", "nitems")
        out = [dict(zip(keys, r)) for r in rows]
        for e in out:
            e["items"] = json.loads(e["items"] or "[]")
        return {"league": league, "count": n, "lost": round(lost, 1), "maxLevel": top, "entries": out}
