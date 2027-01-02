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

Worn gear: what players actually have equipped says what they want, which asking prices alone don't. For each
item sent for pricing we keep its category and which mods it has (the mod texts with the numbers taken out;
nothing about the player or the character). Compared with a plain sample of what is for sale, that gives each
mod a DEMAND: how much more often it is on gear people wear than on gear people are trying to get rid of.
Movement speed on boots is on nearly every worn pair and a minority of listed ones; light radius is the reverse.
"""
from __future__ import annotations

import hashlib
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
MIN_WORN = 25           # demand is used once this many different worn items of a category were seen...
MIN_LISTED = 40         # ...and this many plain-sample listings (scripts/backtest.py feeds those, grp "sample-...")
WANTED = 1.5            # on worn gear 1.5x as often as on listed gear, and on at least a fifth of it: wanted
WANTED_SHARE = 0.2
UNWANTED = 0.5          # half as often or less: players drop it


TAG2, TAG1 = re.compile(r"\[[^\]|]*\|([^\]]*)\]"), re.compile(r"\[([^\]|]*)\]")


MIN_PEERS = 8           # a group answers once it has this many items of the kind
PEER_SHARE = 0.33       # players like you: a mod on a third of their items is worth suggesting
ALL_SHARE = 0.15        # everyone: a lower bar, since builds differ (and the skill-level mods are picked by weapon)
LEVEL_OF = re.compile(r"Level of all (\w+) Skills")
# which "+N to Level of all X Skills" suit a weapon type
SKILL_KIND = {**{w: ("Projectile", "Attack") for w in ("weapon.bow", "weapon.crossbow")}, "weapon.spear": ("Projectile", "Melee", "Attack"),
              **{w: ("Spell",) for w in ("weapon.wand", "weapon.staff")}, "weapon.sceptre": ("Minion", "Spell"),
              **{w: ("Melee", "Attack") for w in ("weapon.claw", "weapon.dagger", "weapon.flail", "weapon.oneaxe", "weapon.onemace", "weapon.onesword",
                                                 "weapon.twoaxe", "weapon.twomace", "weapon.twosword", "weapon.warstaff", "weapon.talisman")}}
TIER_RE, STAT_RE = re.compile(r"^[PS]\d{1,2}$"), re.compile(r"^stat_\d{1,12}$")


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
            CREATE TABLE IF NOT EXISTS peers (league TEXT NOT NULL, cat TEXT NOT NULL, wid TEXT NOT NULL, mods TEXT NOT NULL,
                day INTEGER NOT NULL, cls TEXT, asc TEXT, wcat TEXT, PRIMARY KEY (league, wid));
            CREATE TABLE IF NOT EXISTS tiers (cat TEXT NOT NULL, stat TEXT NOT NULL, tier TEXT NOT NULL, mags TEXT NOT NULL,
                level INTEGER, seen INTEGER NOT NULL, PRIMARY KEY (cat, stat, tier, mags));
            CREATE TABLE IF NOT EXISTS worn (league TEXT NOT NULL, cat TEXT NOT NULL, wid TEXT NOT NULL, mods TEXT NOT NULL,
                day INTEGER NOT NULL, PRIMARY KEY (league, wid));
            CREATE TABLE IF NOT EXISTS demand (league TEXT NOT NULL, cat TEXT NOT NULL, mod TEXT NOT NULL, worn REAL NOT NULL,
                listed REAL NOT NULL, ratio REAL NOT NULL, n_worn INTEGER NOT NULL, n_listed INTEGER NOT NULL, PRIMARY KEY (league, cat, mod));
            """)
            self.db.commit()
        self.cache: dict[str, dict[str, dict[str, tuple[float, int]]]] = {}   # league -> cat -> mod -> (lift, n)
        self._load_learned()
        self.tiers: dict = {}
        with self.lock:
            for cat, stat, tier, mags, level, seen in self.db.execute("SELECT cat, stat, tier, mags, level, seen FROM tiers"):
                self.tiers.setdefault((cat, stat), {})[(tier, mags)] = [level, seen]

    # --- mod tiers ---
    # The trade site names each rolled mod's tier ("P3" = third-best prefix, "S1" = best suffix) with the range it
    # rolls in. Helpers send that with the listings they read; kept per item category, it tells the tier of a mod
    # on a character's own gear, which a build code does not carry. Game data only: nothing about a listing is kept.
    def learn_tiers(self, cat: str, listings: list[dict]) -> int:
        rows = []
        for l in listings[:30]:
            tm = l.get("tm") if isinstance(l.get("tm"), dict) else {}
            for k in ("e", "f", "d"):
                for x in (tm.get(k) or [])[:20] if isinstance(tm.get(k), list) else []:
                    if not isinstance(x, dict) or not TIER_RE.match(str(x.get("t") or "")) or not STAT_RE.match(str(x.get("h") or "")):
                        continue
                    m = x.get("m")
                    if not (isinstance(m, list) and 1 <= len(m) <= 4 and all(isinstance(r, list) and len(r) == 2 and all(isinstance(v, (int, float)) and abs(v) < 1e6 for v in r) and r[0] <= r[1] for r in m)):
                        continue
                    lv = x.get("l") if isinstance(x.get("l"), int) and 0 < x["l"] <= 100 else None
                    rows.append((cat, x["h"], x["t"], json.dumps(m, separators=(",", ":")), lv))
        new = 0
        with self.lock:
            for cat_, stat, tier, mags, lv in rows:
                e = self.tiers.setdefault((cat_, stat), {}).setdefault((tier, mags), [lv, 0])
                new += e[1] == 0
                e[1] += 1
                self.db.execute("INSERT INTO tiers VALUES (?,?,?,?,?,1) ON CONFLICT(cat, stat, tier, mags) DO UPDATE SET seen = seen + 1", (cat_, stat, tier, mags, lv))
            if rows:
                self.db.commit()
        return new

    def tier_of(self, cat: str | None, stats: list[str], nums: list[float]) -> dict | None:
        """The tier whose roll range holds these numbers, for any of the mod's stat ids. The most often seen wins."""
        best = None
        for s in stats:
            for (tier, mags), (level, seen) in self.tiers.get((cat, s), {}).items():
                m = json.loads(mags)
                if len(m) == len(nums) and all(lo - 1e-9 <= n <= hi + 1e-9 for n, (lo, hi) in zip(nums, m)) and (best is None or seen > best[0]):
                    best = (seen, {"t": tier, "m": m, "l": level})
        return best[1] if best else None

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

    def wear(self, league: str, cat: str | None, base: str, lines: list[str], build: dict | None = None) -> None:
        """One equipped item sent for pricing. wid is a hash of the item itself, so opening the same character
        again doesn't count its gear twice; it says nothing about whose item it is."""
        mods = sorted({tmpl(re.sub(r"^(?:Fractured|Desecrated):\s*", "", str(x))[:160]) for x in lines[:20]})
        if not cat or len(mods) < 2:
            return
        wid = hashlib.sha256(json.dumps([base, sorted(str(x) for x in lines[:20])]).encode()).hexdigest()[:20]
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO worn VALUES (?,?,?,?,?)",
                            (league, cat, wid, json.dumps(mods, separators=(",", ":")), int(time.time() // 86400)))
            # with the wearer's class, ascendancy and weapon type (never a name or a level): "what do bow Pathfinders
            # wear on an amulet?" for mod suggestions. Only sent along where the privacy page says so.
            if build and any(build.get(k) for k in ("cls", "asc", "wcat")):
                self.db.execute("INSERT OR REPLACE INTO peers VALUES (?,?,?,?,?,?,?,?)",
                                (league, cat, wid, json.dumps(mods, separators=(",", ":")), int(time.time() // 86400),
                                 *(str(build.get(k) or "")[:40] or None for k in ("cls", "asc", "wcat"))))
            self.db.commit()

    # --- mod suggestions ---
    def suggest(self, league: str, cat: str | None, have: set, cls: str | None, asc: str | None, wcat: str | None, ok=None) -> list[dict]:
        """Mods that players like this one wear on this kind of item and this item lacks. The closest group with
        enough items decides: same ascendancy, then same class, then same weapon type, then everyone (the plain
        worn-gear counts, which carry no build). ok(mod) -> whether the mod can be searched for."""
        if not cat:
            return []
        groups = []
        with self.lock:
            for label, col, val, floor in (("asc", "asc", asc, PEER_SHARE), ("cls", "cls", cls, PEER_SHARE), ("wcat", "wcat", wcat, PEER_SHARE)):
                if val:
                    groups.append((label, val, floor, self.db.execute(f"SELECT mods FROM peers WHERE league = ? AND cat = ? AND {col} = ?", (league, cat, val)).fetchall()))
            groups.append(("all", None, ALL_SHARE, self.db.execute("SELECT mods FROM worn WHERE league = ? AND cat = ?", (league, cat)).fetchall()))
        kind = SKILL_KIND.get(wcat or "")
        for label, val, floor, rows in groups:
            if len(rows) < MIN_PEERS:
                continue
            n, count = len(rows), defaultdict(int)
            for (mods,) in rows:
                for m in set(json.loads(mods)):
                    count[m] += 1
            out = []
            # skill levels for the wearer's weapon go first: they shape a build more than any resistance does
            for m, c in sorted(count.items(), key=lambda kv: (not (kind and LEVEL_OF.search(kv[0])), -kv[1])):
                lv = LEVEL_OF.search(m)
                # "+N to Level of all Melee Skills" is no use to a bow: skill levels are suggested for the wearer's weapon only
                if m in have or c / n < floor or c < 3 or (lv and kind and lv.group(1) not in kind) or (ok and not ok(m)):
                    continue
                out.append({"mod": m, "n": c, "of": n, "share": round(c / n, 2), "group": label, "who": val})
                if len(out) == 3:
                    break
            return out   # the closest group with enough items answers, even with nothing to suggest
        return []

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
            self.db.execute("DELETE FROM worn WHERE day < ?", (int(time.time() // 86400) - KEEP_DAYS,))
            self.db.execute("DELETE FROM peers WHERE day < ?", (int(time.time() // 86400) - KEEP_DAYS,))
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
        dem = self._learn_demand()
        self._load_learned()
        return {"searches": len(groups), "mods": len(out), "demand": dem}

    def _learn_demand(self) -> int:
        """Per (league, category, mod): the share of worn items that have it against the share of listed items.
        Listed = plain samples of what is for sale only (grp "sample-..."): the listings a pricing search returns
        were picked BECAUSE they share the worn item's mods, so they'd make every popular mod look ordinary."""
        with self.lock:
            worn = self.db.execute("SELECT league, cat, mods FROM worn").fetchall()
            listed = self.db.execute("SELECT league, cat, mods FROM obs WHERE grp LIKE 'sample-%' GROUP BY league, iid").fetchall()
        def shares(rows):
            n, c = defaultdict(int), defaultdict(lambda: defaultdict(int))
            for league, cat, mods in rows:
                n[(league, cat)] += 1
                for mod in json.loads(mods):
                    c[(league, cat)][mod] += 1
            return n, c
        nw, cw = shares(worn)
        nl, cl = shares(listed)
        out = []
        for k in nw:
            if nw[k] < MIN_WORN or nl.get(k, 0) < MIN_LISTED:
                continue
            for mod in set(cw[k]) | set(cl[k]):
                w, l = (cw[k][mod] + 0.5) / (nw[k] + 1), (cl[k][mod] + 0.5) / (nl[k] + 1)   # +0.5: one sighting isn't a trend
                out.append((k[0], k[1], mod, round(cw[k][mod] / nw[k], 4), round(cl[k][mod] / nl[k], 4), round(w / l, 3), nw[k], nl[k]))
        with self.lock:
            self.db.execute("DELETE FROM demand")
            self.db.executemany("INSERT INTO demand VALUES (?,?,?,?,?,?,?,?)", out)
            self.db.commit()
        return len(out)

    def _load_learned(self) -> None:
        cache: dict = {}
        with self.lock:
            for lg, cat, mod, lift, n in self.db.execute("SELECT league, cat, mod, lift, n FROM learned"):
                cache.setdefault(lg, {}).setdefault(cat, {})[mod] = (lift, n)
        self.cache = cache
        dem: dict = {}
        with self.lock:
            for lg, cat, mod, worn, listed, ratio in self.db.execute("SELECT league, cat, mod, worn, listed, ratio FROM demand"):
                dem.setdefault(lg, {}).setdefault(cat, {})[mod] = (worn, listed, ratio)
        self.dem = dem

    def demand(self, league: str | None, cat: str | None, mod_text: str) -> str | None:
        """'wanted' (players keep it: far more common on worn gear than on gear for sale), 'unwanted', or None."""
        hit = getattr(self, "dem", {}).get(league or "", {}).get(cat or "", {}).get(mod_text)
        if not hit:
            return None
        worn, _, ratio = hit
        return "wanted" if ratio >= WANTED and worn >= WANTED_SHARE else "unwanted" if ratio <= UNWANTED else None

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
            dem = self.db.execute("""SELECT cat, mod, worn, listed, ratio, n_worn, n_listed FROM demand WHERE league = ?
                                     ORDER BY cat, ratio DESC""", (league,)).fetchall()
            nworn = self.db.execute("SELECT count(*) FROM worn WHERE league = ?", (league,)).fetchone()[0]
        return {"listings": n, "searches": s, "worn_items": nworn,
                "demand": [{"cat": c, "mod": mo, "worn": w, "listed": l, "ratio": r, "n_worn": a, "n_listed": b,
                            "verdict": "wanted" if r >= WANTED and w >= WANTED_SHARE else "unwanted" if r <= UNWANTED else "normal"}
                           for c, mo, w, l, r, a, b in dem],
                "mods": [{"cat": c, "mod": m, "lift": l, "searches": k,
                          "verdict": "filler" if l <= FILLER_LIFT else "key" if l >= KEY_LIFT else "normal"} for c, m, l, k in top]}
