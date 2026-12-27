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
            # added later: items priced / items, per-item values (fixed once known), days rares were priced after death
            for c, typ in (("priced", "INTEGER"), ("nitems", "INTEGER"), ("vals", "TEXT"), ("lag", "INTEGER")):
                if c not in cols:
                    self.db.execute(f"ALTER TABLE graves ADD COLUMN {c} {typ}")
            self.db.commit()

    @staticmethod
    def item_values(p: dict, unique_price) -> list:
        """[[key, name, rarity, div|None, priced_at_ms|None], ...] for every item. unique_price(key) -> div or None."""
        items, px, out = p["char"].get("items") or [], p.get("px") or [], []
        for i, it in enumerate(items[:60]):
            if not isinstance(it, dict):
                continue
            name, base, rar = clean(it.get("name"), 80), clean(it.get("base"), 80), it.get("rarity")
            key, v, at = f"u:{name}|{base}" if rar == "unique" else f"{clean(it.get('slot'), 20)}:{name}|{base}", None, None
            if rar == "unique":
                v = unique_price(key)
            elif i < len(px) and isinstance(px[i], dict) and isinstance(px[i].get("div"), (int, float)):
                v = max(0.0, min(float(px[i]["div"]), RARE_CAP))
                at = px[i].get("at") if isinstance(px[i].get("at"), (int, float)) else None
            out.append([key, name or base, "u" if rar == "unique" else "r", round(v, 3) if v else None, at])
        return out

    @staticmethod
    def summarize(vals: list, died: str) -> tuple[float, list, int, int, int]:
        """total, top 3 [name, rarity, div], items priced, items, days after death the last rare was priced."""
        have = [v for v in vals if v[3]]
        top = [[v[1], v[2], v[3]] for v in sorted(have, key=lambda v: -v[3])[:3]]
        death = time.mktime(time.strptime(died + " 12", "%Y-%m-%d %H"))
        lag = max([int((v[4] / 1000 - death) // 86400) for v in have if v[2] == "r" and v[4]] + [0])
        return round(sum(v[3] for v in have), 3), top, len(have), len(vals), lag

    def add(self, share_id: str, p: dict, league: str, unique_price, token: str | None = None) -> tuple[str, str]:
        """unique_price(key, day) -> div: our stored price for that day (or the first day after it we have)."""
        c, rip = p["char"], p.get("rip") if isinstance(p.get("rip"), dict) else {}
        died = str(rip.get("date") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", died) or died > date.today().isoformat():
            died = date.today().isoformat()
        level = int(c["level"]) if str(c.get("level") or "").isdigit() and 0 < int(c["level"]) <= 100 else None
        asc = clean(c.get("asc"), 40) if c.get("asc") not in (None, "", "—") else ""
        played = int(p["played"]) if isinstance(p.get("played"), (int, float)) and 0 < p["played"] < 60 * 24 * 365 else None
        vals = self.item_values(p, lambda k: unique_price(k, died))
        name, cls = clean(c.get("name"), 40) or (asc or clean(c.get("cls"), 40)), clean(c.get("cls"), 40)
        with self.lock:
            old = self.db.execute("SELECT id, token, vals FROM graves WHERE share = ?", (share_id,)).fetchone()
            if not old:   # character names are unique in the game: the same name + class in this league is the same character
                old = self.db.execute("SELECT id, token, vals FROM graves WHERE league = ? AND lower(name) = lower(?) AND cls = ?",
                                      (league, name, cls)).fetchone()
            if not old and token:   # an update from the owner: the character changed (re-priced, re-imported), so its share id did too
                h = hashlib.sha256(token.encode()).hexdigest()
                old = self.db.execute("SELECT id, token, vals FROM graves WHERE token = ?", (h,)).fetchone()
            if old:  # the same character again: only its owner (token) may update it
                if not token or hashlib.sha256(token.encode()).hexdigest() != old[1]:
                    raise PermissionError("already listed")
                # the value is the value AT DEATH: an item's price, once known, stays; updates only fill in items
                # that had no price yet (e.g. rares priced after listing). Market moves since don't change it.
                kept = {v[0]: v for v in json.loads(old[2] or "[]") if v[3]}
                vals = [kept.get(v[0], v) for v in vals]
            val, top, npriced, nitems, lag = self.summarize(vals, died)
            row = (share_id, league, name, level, asc, cls, val, json.dumps(top, separators=(",", ":")), died,
                   clean(rip.get("cause"), 60), clean(rip.get("epitaph"), 80), played, npriced, nitems,
                   json.dumps(vals, separators=(",", ":")), lag)
            if old:
                self.db.execute("""UPDATE graves SET share=?, league=?, name=?, level=?, asc=?, cls=?, value=?, items=?, died=?,
                                   killer=?, epitaph=?, played=?, priced=?, nitems=?, vals=?, lag=? WHERE id=?""", (*row, old[0]))
                self.db.commit()
                return old[0], token
            gid, tok = secrets.token_urlsafe(6)[:8], token or secrets.token_urlsafe(24)
            self.db.execute("""INSERT INTO graves (id, share, league, name, level, asc, cls, value, items, died, killer, epitaph,
                               played, priced, nitems, vals, lag, added, token) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (gid, *row, int(time.time()), hashlib.sha256(tok.encode()).hexdigest()))
            self.db.commit()
            return gid, tok

    def remove(self, gid: str, token: str) -> bool:
        with self.lock:
            n = self.db.execute("DELETE FROM graves WHERE id = ? AND token = ?",
                                (gid, hashlib.sha256(token.encode()).hexdigest())).rowcount
            self.db.commit()
        return n > 0

    def list(self, league: str, today_price=None, limit: int = 2000) -> dict:
        """today_price(key) -> today's div for a unique, or None: adds "today" (uniques now, rares as at death)."""
        with self.lock:
            rows = self.db.execute("""SELECT id, share, name, level, asc, cls, value, items, died, killer, epitaph, played, added, priced,
                                      nitems, lag, vals FROM graves WHERE league = ? ORDER BY added DESC LIMIT ?""", (league, limit)).fetchall()
            n, lost, top = self.db.execute("SELECT COUNT(*), COALESCE(SUM(value),0), MAX(level) FROM graves WHERE league = ?",
                                           (league,)).fetchone()
        keys = ("id", "share", "name", "level", "asc", "cls", "value", "items", "died", "killer", "epitaph", "played", "added", "priced",
                "nitems", "lag", "vals")
        out = [dict(zip(keys, r)) for r in rows]
        for e in out:
            e["items"] = json.loads(e["items"] or "[]")
            vals = json.loads(e.pop("vals") or "[]")
            # each top item's type as a 4th field ("Empyrean Strap" is a Fine Belt); None when the name already says it
            base = {v[1]: str(v[0]).split("|", 1)[1] for v in vals if "|" in str(v[0])}
            e["items"] = [[*it[:3], b if (b := base.get(it[0])) and b.lower() not in str(it[0]).lower() else None] for it in e["items"]]
            if today_price and vals:
                e["today"] = round(sum((today_price(v[0]) if v[2] == "u" and today_price(v[0]) is not None else v[3] or 0)
                                       for v in vals), 3)
        return {"league": league, "count": n, "lost": round(lost, 1), "maxLevel": top, "entries": out}
