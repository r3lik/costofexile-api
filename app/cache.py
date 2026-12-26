"""Shared price cache: comparable-listing results contributed by users' own trade searches.

Nobody's login touches this server. A user's browser runs a trade search under their own account,
then sends us only the asking prices it saw (in Divine Orbs) for one item fingerprint. We store
each contribution for 24 hours and answer with the median across contributors of each one's cheap-end price, so the next person pricing a
similar item doesn't need to search at all. Fewer searches for everyone, GGG included.
"""
from __future__ import annotations

import hashlib
import sqlite3
import statistics
import time
from pathlib import Path

SCHEMA = """
create table if not exists contrib (
  key text not null, league text not null, who text not null, at real not null,
  prices text not null, primary key (key, league, who)
);
create index if not exists contrib_at on contrib(at);
"""


def cheap_end(prices: list[float]) -> float | None:
    """What the item sells for: the cheapest real listing, since that's what a buyer pays and what a seller must
    beat. One suspiciously cheap listing (under 40% of the next one, with 3+ listings) is skipped as bait or a
    mispriced item that's already gone; the helper already drops bait among 6+ listings. Same rule as the site
    (assets/pricing.js)."""
    s = sorted(p for p in prices if p > 0)
    if not s:
        return None
    if len(s) >= 3 and s[0] < 0.4 * s[1]:
        s = s[1:]
    return s[0]


class PriceCache:
    def __init__(self, path: Path, ttl: int = 3600 * 24):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.ttl = ttl

    @staticmethod
    def who(ip: str, salt: str) -> str:
        # store a salted hash, never the IP: enough to count distinct contributors
        return hashlib.sha256((salt + ip).encode()).hexdigest()[:16]

    def add(self, key: str, league: str, who: str, prices: list[float]) -> None:
        clean = sorted(p for p in prices if 0 < p < 100000)[:40]
        if not clean:
            return
        self.db.execute("insert or replace into contrib values (?,?,?,?,?)",
                        (key, league, who, time.time(), ",".join(f"{p:.4f}" for p in clean)))
        self.db.commit()

    def get(self, key: str, league: str) -> dict | None:
        rows = self.db.execute("select prices, at from contrib where key=? and league=? and at>?",
                               (key, league, time.time() - self.ttl)).fetchall()
        if not rows:
            return None
        # each contributor's own median, then the median of those: one bad actor can't drag it far
        per = [cheap_end([float(x) for x in p.split(",")]) for p, _ in rows]
        listings = sum(len(p.split(",")) for p, _ in rows)
        return {"div": statistics.median(per), "contributors": len(rows), "listings": listings,
                "spread": (max(per) - min(per)) / statistics.median(per) if len(per) > 1 else None,
                "updated": max(at for _, at in rows)}

    def prune(self) -> int:
        cur = self.db.execute("delete from contrib where at<?", (time.time() - self.ttl,))
        self.db.commit()
        return cur.rowcount
