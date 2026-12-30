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
-- One row per pricing result a helper reported, kept 30 days: the record the accuracy report is built from
-- (how many listings a price rested on, which search decided it, how a price moves between runs). No "who".
create table if not exists runs (
  at real not null, league text not null, key text not null, mode text, total integer, first integer,
  n integer not null, div real not null, wall integer not null, ceil real, trial integer not null default 0
);
create index if not exists runs_at on runs(at);
"""
RUNS_DAYS = 30


def cheap_end(prices: list[float], fair: bool | str = False) -> float | None:
    """What the item sells for: the cheapest real listing, since that's what a buyer pays and what a seller must
    beat. One suspiciously cheap listing (under 40% of the next one, with 3+ listings) is skipped as bait or a
    mispriced item that's already gone; the helper already drops bait among 6+ listings. Same rule as the site
    (assets/pricing.js).

    fair (trial, see stats.EXPERIMENTS): the cheapest listing when it sits within the market (at half the median
    of the listings read, or more) or when a second listing agrees with it (within 1.5x); otherwise the median.
    A lone cheap listing far under the rest is a steal that will be gone, not the price."""
    s = sorted(p for p in prices if p > 0)
    if not s:
        return None
    if fair:      # two listings that agree (within WALL of each other) are a market, however far above them the rest sit
        med = statistics.median(s)
        if len(s) < 3 or s[0] >= 0.5 * med or s[1] <= WALL * s[0]:
            return s[0]
        if fair == "agree":
            # Trial "agree": the cheapest listing is a lone lowball, but the median overshoots (matches at 1, 2, 2,
            # 6, 7, 9 div gave 6.5 with two near-identical items on sale at 2). Take the first price a second
            # listing agrees with (within WALL), never above the median.
            for i in range(1, len(s) - 1):
                if s[i + 1] <= WALL * s[i]:
                    return min(s[i], med)
            if len(s) < 5:
                # A handful of asks that don't agree is not a market, so there is no "rest" for the cheapest to be
                # a lowball against: three rings at 3, 15 and 30 div were priced 15. The cheapest ask stands,
                # unless it is under a tenth of the next (3 c beside 1 div is bait at any count).
                return s[1] if s[0] < 0.1 * s[1] else s[0]
        return med
    if len(s) >= 3 and s[0] < 0.4 * s[1]:
        s = s[1:]
    return s[0]


KEEP_TTL = 7 * 86400   # trial "keep": how long a flask's or charm's price stands in for a new search
WALL = 1.5   # listings priced within 1.5x of the cheapest real one stand "at the same price"


def wall(prices: list[float], fair: bool | str = False) -> int:
    """How many listings sit at about the cheapest price. One lone cheap listing is a seller's guess; five within
    1.5x of each other is a price the market agrees on."""
    low = cheap_end(prices, fair)
    return sum(1 for p in prices if low is not None and low <= p <= low * WALL)


class PriceCache:
    def __init__(self, path: Path, ttl: int = 3600 * 24):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        have = {r[1] for r in self.db.execute("pragma table_info(contrib)")}
        for col, kind in (("total", "integer"), ("ceil", "text"), ("ctotal", "integer")):   # added later: old rows keep NULL
            if col not in have:
                self.db.execute(f"alter table contrib add column {col} {kind}")
        if "cat" not in {r[1] for r in self.db.execute("pragma table_info(runs)")}:
            self.db.execute("alter table runs add column cat text")      # item category, so the report can say "boots"
        self.db.commit()
        self.ttl = ttl

    @staticmethod
    def who(ip: str, salt: str) -> str:
        # store a salted hash, never the IP: enough to count distinct contributors
        return hashlib.sha256((salt + ip).encode()).hexdigest()[:16]

    def add(self, key: str, league: str, who: str, prices: list[float], total: int | None = None,
            ceil: list[float] | None = None, ctotal: int | None = None, mode: str | None = None,
            first: int | None = None, trial: bool = False, cat: str | None = None) -> None:
        """total = how many listings the search matched in all. ceil = asking prices of items at least as good
        (the "as good as yours" search), ctotal = how many of those exist; None when that search wasn't run.
        mode = which search decided the price, first = how many the main search matched, trial = a trial rule
        decided it: for the report only."""
        clean = sorted(p for p in prices if 0 < p < 100000)[:40]
        if not clean:
            return
        top = sorted(p for p in (ceil or []) if 0 < p < 100000)[:40]
        self.db.execute("insert into runs (at, league, key, mode, total, first, n, div, wall, ceil, trial, cat) values (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (time.time(), league, key, mode, total, first, len(clean), cheap_end(clean), wall(clean), cheap_end(top), int(trial), cat))
        self.db.execute("insert or replace into contrib (key, league, who, at, prices, total, ceil, ctotal) values (?,?,?,?,?,?,?,?)",
                        (key, league, who, time.time(), ",".join(f"{p:.4f}" for p in clean), total,
                         ",".join(f"{p:.4f}" for p in top) if ceil is not None else None, ctotal))
        self.db.commit()

    def get(self, key: str, league: str, fair: bool | str = False, ttl: int | None = None) -> dict | None:
        """ttl: how old a search may be to count; the usual day unless the caller keeps this kind of item longer."""
        run = self.db.execute("select mode from runs where key=? and league=? and mode is not null order by at desc limit 1", (key, league)).fetchone()
        rows = self.db.execute("select prices, at, total, ceil, ctotal from contrib where key=? and league=? and at>? order by at desc",
                               (key, league, time.time() - (ttl or self.ttl))).fetchall()
        if not rows:
            return None
        # each contributor's own cheapest real listing, then the median of those: one bad actor can't drag it far
        lists = [[float(x) for x in p.split(",")] for p, *_ in rows]
        per = [cheap_end(l, fair) for l in lists]
        listings = sum(len(l) for l in lists)
        out = {"div": statistics.median(per), "contributors": len(rows), "listings": listings,
               "spread": (max(per) - min(per)) / statistics.median(per) if len(per) > 1 else None,
               "updated": max(r[1] for r in rows),
               # the newest search's evidence, for the confidence rating
               "wall": wall(lists[0], fair), "seen": len(lists[0]), "total": next((r[2] for r in rows if r[2] is not None), None),
               "mode": run[0] if run else None}    # which search the newest price came from: the page links to that one
        tops = [(cheap_end([float(x) for x in r[3].split(",")]) if r[3] else None, r[4]) for r in rows if r[3] is not None]
        if tops:    # someone ran the "as good as yours" search: its cheapest listing (None = nothing that good is listed)
            found = [t for t, _ in tops if t is not None]
            out["ceil"] = {"div": statistics.median(found) if found else None, "total": tops[0][1]}
        return out

    def prune(self) -> int:
        self.db.execute("delete from runs where at<?", (time.time() - RUNS_DAYS * 86400,))
        cur = self.db.execute("delete from contrib where at<?", (time.time() - max(self.ttl, KEEP_TTL),))
        self.db.commit()
        return cur.rowcount
