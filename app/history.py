"""Daily price history for uniques and currency.

The site's hourly job (GitHub Actions) saves poe.ninja prices as static JSON on costofexile.com, but keeps only
the latest copy. Once a day this server downloads those same files from costofexile.com (our own site, not
poe.ninja, so it adds no load there) and keeps one price per item per day. That lets a character page draw its
uniques' value for any past day, even days the player didn't visit.

Stored: league, day (YYYY-MM-DD, UTC), item key, price in Divine Orbs, plus the day's exchange rates.
Public market data only: nothing about players.
Item keys match the site: uniques "u:<name>|<base type>", currency "c:<id>".
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class PriceHistory:
    def __init__(self, path: Path, site: str, ua: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.site, self.ua = site.rstrip("/"), ua
        with self.lock:
            self.db.execute("CREATE TABLE IF NOT EXISTS price (league TEXT, day TEXT, key TEXT, div REAL,"
                            " PRIMARY KEY (league, key, day))")
            self.db.execute("CREATE TABLE IF NOT EXISTS rates (league TEXT, day TEXT, ex REAL, chaos REAL,"
                            " PRIMARY KEY (league, day))")
            self.db.commit()

    # --- writing -------------------------------------------------------------------------------
    def _get(self, path: str):
        req = urllib.request.Request(f"{self.site}/{path}?d={int(time.time() // 3600)}",
                                     headers={"User-Agent": self.ua, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)

    def has(self, league: str, day: str) -> bool:
        with self.lock:
            return self.db.execute("SELECT 1 FROM rates WHERE league = ? AND day = ?", (league, day)).fetchone() is not None

    def record(self, snap: dict, day: str | None = None) -> int:
        """Store one league snapshot (the site's data/<league>.json) as that day's prices."""
        day, lg = day or today(), snap["league"]
        rows = {}
        for u in snap.get("uniques", []):
            if u.get("primaryValue") is not None:
                rows.setdefault(f'u:{u["name"]}|{u.get("baseType", "")}', u["primaryValue"])
        for c in snap.get("currency", []):
            if c.get("div") is not None:
                rows.setdefault(f'c:{c["id"]}', c["div"])
        r = snap.get("rates") or {}
        with self.lock:
            self.db.executemany("INSERT OR REPLACE INTO price VALUES (?, ?, ?, ?)",
                                [(lg, day, k, float(v)) for k, v in rows.items()])
            self.db.execute("INSERT OR REPLACE INTO rates VALUES (?, ?, ?, ?)", (lg, day, r.get("exalted"), r.get("chaos")))
            self.db.commit()
        return len(rows)

    def daily(self) -> None:
        """Once a day: copy today's prices for every current league. Cheap no-op if already done."""
        index = self._get("data/index.json")
        for lg in index.get("leagues", []):
            if not self.has(lg["id"], today()):
                n = self.record(self._get(lg["file"]))
                print(f"history: {lg['id']} {today()} {n} prices", flush=True)

    def latest(self, league: str, max_age_days: int = 3):
        """-> function(key) giving the newest stored price (at most max_age_days old), or None."""
        since = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).strftime("%Y-%m-%d")
        with self.lock:
            rows = self.db.execute("SELECT key, div FROM price WHERE league = ? AND day >= ? ORDER BY day", (league, since)).fetchall()
        prices = dict(rows)   # ordered by day: the newest day wins
        return prices.get

    def on_day(self, league: str):
        """-> function(key, day) giving the price stored for that day, else the first day after it, else the newest."""
        cache = {}
        def get(key: str, day: str):
            if (key, day) not in cache:
                with self.lock:
                    r = self.db.execute("SELECT div FROM price WHERE league = ? AND key = ? AND day >= ? ORDER BY day LIMIT 1",
                                        (league, key, day)).fetchone() \
                        or self.db.execute("SELECT div FROM price WHERE league = ? AND key = ? ORDER BY day DESC LIMIT 1",
                                           (league, key)).fetchone()
                cache[(key, day)] = r[0] if r else None
            return cache[(key, day)]
        return get

    # --- reading -------------------------------------------------------------------------------
    def series(self, league: str, keys: list[str], days: int) -> dict:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        out = {"league": league, "series": {k: {} for k in keys}, "rates": {}}
        with self.lock:
            for day, ex, chaos in self.db.execute("SELECT day, ex, chaos FROM rates WHERE league = ? AND day >= ? ORDER BY day",
                                                  (league, since)):
                out["rates"][day] = [ex, chaos]
            if keys:
                q = ",".join("?" * len(keys))
                for key, day, div in self.db.execute(
                        f"SELECT key, day, div FROM price WHERE league = ? AND day >= ? AND key IN ({q}) ORDER BY day",
                        (league, since, *keys)):
                    out["series"][key][day] = div
        out["days"] = sorted(out["rates"])
        return out
