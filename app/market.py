"""What the market lists, as seen by players' own trade searches, and what we learn from it.

Each time a player's helper searches the trade site (to price a rare, or to look for upgrades), the site sends us
the listings it saw: the item's base, its mods and its asking price. Never the seller, the player or anything
else about anyone: just public market data.

Learning: the listings from ONE search are similar items (same kind, similar mods), so within a search, comparing
listings that have a mod with those that don't shows roughly what that mod adds to the price. Combining that over
many searches (recent ones weigh more: half as much after 2 weeks) gives, per item category and mod, a "lift": the typical price ratio with/without it.
  lift ~1    -> the mod doesn't move the price (filler: don't narrow searches with it)
  lift >= 3  -> the mod decides the price (key: always require it)
The search builder uses these once a mod has been seen in enough searches; until then it uses the hand-made lists.
No numpy: medians of medians are robust to bait listings and cheap to compute.

Gone listings: a pricing search returns an item's ten cheapest comparables. When the same search runs again and a
listing that was among them is missing, although it was cheap enough to still be in the ten, it was bought,
taken down or re-priced. Asking prices say what sellers hope for; a listing that left at its price is the closest
thing to a sale the trade site lets anyone see. Kept per search key: how many left recently and at what price.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import statistics
import threading
import time
from collections import defaultdict
from pathlib import Path

NUM = re.compile(r"[+-]?\d+(?:\.\d+)?")
HALF_LIFE = 14          # days: a search counts half as much after 2 weeks, a quarter after 4 (patches, league start)
KEEP_DAYS = 60          # long enough to see trends; lifts are price RATIOS within a search, so older searches still count
MIN_SEARCHES = 8        # a mod's lift is used only after it showed up (with and without) in this many searches
FILLER_LIFT = 1.15      # at most +15%: doesn't move the price
KEY_LIFT = 3.0          # 3x or more: decides the price
GONE_DAYS = 14          # "left the market recently" looks this far back
SEEN_DAYS = 7           # a listing not seen for longer is forgotten rather than counted as gone


TAG2, TAG1 = re.compile(r"\[[^\]|]*\|([^\]]*)\]"), re.compile(r"\[([^\]|]*)\]")


def tmpl(line: str) -> str:
    """'+30% to [Resistances|Fire Resistance]' -> '#% to Fire Resistance' (trade tags stripped; the shape
    stats.template gives)."""
    line = TAG1.sub(r"\1", TAG2.sub(r"\1", str(line)))
    return NUM.sub("#", line).replace("+#", "#").strip()


def wmedian(pairs: list[tuple[float, float]]) -> float:
    """Weighted median of (value, weight): the value where half the total weight lies on each side."""
    s = sorted(pairs)
    half, acc = sum(w for _, w in s) / 2, 0.0
    for i, (v, w) in enumerate(s):
        acc += w
        if acc > half:
            return v
        if acc == half and i + 1 < len(s):
            return (v + s[i + 1][0]) / 2
    return s[-1][0]


class Market:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript("""
            CREATE TABLE IF NOT EXISTS obs (league TEXT NOT NULL, cat TEXT NOT NULL, grp TEXT NOT NULL, iid TEXT NOT NULL,
                base TEXT, mods TEXT NOT NULL, div REAL NOT NULL, day INTEGER NOT NULL, PRIMARY KEY (league, grp, iid));
            CREATE INDEX IF NOT EXISTS obs_cat ON obs (league, cat);
            CREATE TABLE IF NOT EXISTS learned (league TEXT NOT NULL, cat TEXT NOT NULL, mod TEXT NOT NULL,
                lift REAL NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (league, cat, mod));
            CREATE TABLE IF NOT EXISTS seen (league TEXT NOT NULL, key TEXT NOT NULL, iid TEXT NOT NULL, div REAL NOT NULL,
                first REAL NOT NULL, last REAL NOT NULL, PRIMARY KEY (league, key, iid));
            CREATE TABLE IF NOT EXISTS gone (league TEXT NOT NULL, key TEXT NOT NULL, iid TEXT NOT NULL, div REAL NOT NULL,
                at REAL NOT NULL, stayed REAL NOT NULL, PRIMARY KEY (league, key, iid));
            """)
            self.db.commit()
        self.cache: dict[str, dict[str, dict[str, tuple[float, int]]]] = {}   # league -> cat -> mod -> (lift, n)
        self._load_learned()

    # --- collecting ---
    def add(self, league: str, cat: str, grp: str, listings: list[dict]) -> int:
        """Store one search's listings. grp = the trade search id (listings of one search are compared together)."""
        day, rows = int(time.time() // 86400), []
        for l in listings[:30]:
            div, iid = l.get("div"), str(l.get("iid") or "")[:80]
            if not isinstance(div, (int, float)) or not (0 < div < 100000) or not iid:
                continue
            mods = l.get("mods") if isinstance(l.get("mods"), dict) else {}
            lines = [str(x.get("description", "") if isinstance(x, dict) else x)[:160] for k in ("e", "f", "d", "c") for x in (mods.get(k) or [])[:20]]   # rolled mods only
            rows.append((league, cat, str(grp)[:80], iid, str(l.get("base") or "")[:80],
                         json.dumps(sorted({tmpl(x) for x in lines}), separators=(",", ":")), float(div), day))
        if rows:
            with self.lock:
                self.db.executemany("INSERT OR REPLACE INTO obs VALUES (?,?,?,?,?,?,?,?)", rows)
                self.db.commit()
        return len(rows)

    def track(self, league: str, key: str, listings: list[dict], now: float | None = None) -> int:
        """One pricing search's listings (its cheapest ten), for one search key. Returns how many listings seen by
        an earlier run of the same search have left. A listing counts as gone only if it was priced at or under the
        dearest listing in this run: otherwise it may simply have been pushed out of the ten by cheaper ones."""
        now = now or time.time()
        cur = {str(l.get("iid") or "")[:80]: float(l["div"]) for l in listings[:30]
               if isinstance(l.get("div"), (int, float)) and 0 < l["div"] < 100000 and l.get("iid")}
        if not cur:
            return 0
        window = max(cur.values())
        with self.lock:
            prev = self.db.execute("SELECT iid, div, first, last FROM seen WHERE league = ? AND key = ?", (league, key)).fetchall()
            left = [(league, key, iid, div, now, now - first) for iid, div, first, last in prev
                    if iid not in cur and div <= window and last >= now - SEEN_DAYS * 86400]
            self.db.executemany("INSERT OR REPLACE INTO gone VALUES (?,?,?,?,?,?)", left)
            self.db.execute("DELETE FROM seen WHERE league = ? AND key = ?", (league, key))
            first = {iid: f for iid, _, f, _ in prev}
            self.db.executemany("INSERT INTO seen VALUES (?,?,?,?,?,?)",
                                [(league, key, iid, div, first.get(iid, now), now) for iid, div in cur.items()])
            self.db.commit()
        return len(left)

    def left(self, league: str, key: str) -> dict | None:
        """Listings that left this search's cheapest ten in the last two weeks: how many, and their median price."""
        with self.lock:
            rows = self.db.execute("SELECT div, at FROM gone WHERE league = ? AND key LIKE ? AND at > ?",
                                   (league, key + "|%", time.time() - GONE_DAYS * 86400)).fetchall()
        if not rows:
            return None
        return {"n": len(rows), "div": statistics.median(d for d, _ in rows), "last": max(a for _, a in rows)}

    def prune(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM obs WHERE day < ?", (int(time.time() // 86400) - KEEP_DAYS,))
            self.db.execute("DELETE FROM seen WHERE last < ?", (time.time() - SEEN_DAYS * 86400,))
            self.db.execute("DELETE FROM gone WHERE at < ?", (time.time() - KEEP_DAYS * 86400,))
            self.db.commit()

    # --- learning ---
    def learn(self) -> dict:
        """Recompute every (league, category, mod) lift from the stored searches."""
        with self.lock:
            rows = self.db.execute("SELECT league, cat, grp, mods, div, day FROM obs").fetchall()
        today = time.time() // 86400
        groups: dict[tuple, list] = defaultdict(list)
        age: dict[tuple, float] = {}
        for league, cat, grp, mods, div, day in rows:
            groups[(league, cat, grp)].append((set(json.loads(mods)), div))
            age[(league, cat, grp)] = min(age.get((league, cat, grp), 1e9), today - day)
        deltas: dict[tuple, list[tuple[float, float]]] = defaultdict(list)   # (difference, weight)
        for (league, cat, grp), items in groups.items():
            w = 0.5 ** (age[(league, cat, grp)] / HALF_LIFE)
            if len(items) < 4:
                continue
            for mod in set().union(*(m for m, _ in items)):
                have = [math.log(d) for m, d in items if mod in m]
                lack = [math.log(d) for m, d in items if mod not in m]
                if len(have) >= 2 and len(lack) >= 2:
                    deltas[(league, cat, mod)].append((statistics.median(have) - statistics.median(lack), w))
        out = [(lg, cat, mod, round(math.exp(wmedian(ds)), 3), len(ds)) for (lg, cat, mod), ds in deltas.items()]
        with self.lock:
            self.db.execute("DELETE FROM learned")
            self.db.executemany("INSERT INTO learned VALUES (?,?,?,?,?)", out)
            self.db.commit()
        self._load_learned()
        return {"searches": len(groups), "mods": len(out)}

    def _load_learned(self) -> None:
        cache: dict = {}
        with self.lock:
            for lg, cat, mod, lift, n in self.db.execute("SELECT league, cat, mod, lift, n FROM learned"):
                cache.setdefault(lg, {}).setdefault(cat, {})[mod] = (lift, n)
        self.cache = cache

    def verdict(self, league: str | None, cat: str | None, mod_text: str) -> str | None:
        """'filler', 'key', 'normal', or None when we haven't seen enough of this mod in this kind of item."""
        hit = self.cache.get(league or "", {}).get(cat or "", {}).get(mod_text)
        if not hit or hit[1] < MIN_SEARCHES:
            return None
        lift = hit[0]
        return "filler" if lift <= FILLER_LIFT else "key" if lift >= KEY_LIFT else "normal"

    def lift(self, league: str | None, cat: str | None, mod_text: str) -> float | None:
        hit = self.cache.get(league or "", {}).get(cat or "", {}).get(mod_text)
        return hit[0] if hit and hit[1] >= MIN_SEARCHES else None

    def summary(self, league: str) -> dict:
        with self.lock:
            n, s = self.db.execute("SELECT count(*), count(DISTINCT grp) FROM obs WHERE league = ?", (league,)).fetchone()
            top = self.db.execute("""SELECT cat, mod, lift, n FROM learned WHERE league = ? AND n >= ?
                                     ORDER BY n DESC LIMIT 300""", (league, MIN_SEARCHES)).fetchall()
        return {"listings": n, "searches": s,
                "mods": [{"cat": c, "mod": m, "lift": l, "searches": k,
                          "verdict": "filler" if l <= FILLER_LIFT else "key" if l >= KEY_LIFT else "normal"} for c, m, l, k in top]}
