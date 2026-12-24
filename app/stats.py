"""Turn item mod text into official trade-site stat filters.

The trade site describes every searchable mod by an id ("explicit.stat_3299347043") and a text
template ("# to maximum Life"). GGG serves that list as static data (no login, cached 4 h), so we
download it once a day and match each mod line of an item against the templates.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path

import httpx

STATS_URL = "https://www.pathofexile.com/api/trade2/data/stats"
NUM = re.compile(r"[+-]?\d+(?:\.\d+)?")
# which stat groups an item line can belong to, by the prefix our importer puts on it
LEVEL_RE = re.compile(r"(?i)\bto level of\b")
KIND = {"Fractured: ": "fractured", "Desecrated: ": "desecrated"}


def template(line: str) -> tuple[str, list[float]]:
    """'+109 to Accuracy Rating' -> ('# to Accuracy Rating', [109.0])"""
    nums = [float(n) for n in NUM.findall(line)]
    text = NUM.sub("#", line).replace("+#", "#").strip()
    return text, nums


class StatIndex:
    def __init__(self, cache: Path, user_agent: str, max_age: int = 86400):
        self.cache, self.ua, self.max_age = cache, user_agent, max_age
        mirrors = [u.strip() for u in os.environ.get("COST_STATS_MIRRORS", "").split(",") if u.strip()]
        self.sources = [STATS_URL] + mirrors
        self.by_kind: dict[str, dict[str, list[str]]] = {}
        self.loaded_at = 0.0

    def _build(self, data: dict) -> None:
        # one text can map to several ids (e.g. a global and a weapon-local "Critical Hit Chance");
        # we keep them all and let the search accept any of them
        idx: dict[str, dict[str, list[str]]] = {}
        for group in data["result"]:
            for e in group["entries"]:
                ids = idx.setdefault(e["type"], {}).setdefault(e["text"], [])
                if e["id"] not in ids:
                    ids.append(e["id"])
        self.by_kind = idx

    def load(self, force: bool = False) -> None:
        fresh = self.cache.exists() and time.time() - self.cache.stat().st_mtime < self.max_age
        if not fresh or force:
            err = None
            for url in self.sources:        # GGG first; mirrors after (GGG refuses some datacenter IPs)
                try:
                    r = httpx.get(url, headers={"User-Agent": self.ua}, timeout=30, follow_redirects=True)
                    r.raise_for_status()
                    data = r.json()
                    if not data.get("result"):
                        raise ValueError("no result in stat list")
                    self.cache.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self.cache.with_suffix(".tmp")
                    tmp.write_text(r.text)
                    tmp.replace(self.cache)
                    err = None
                    break
                except Exception as e:
                    err = e
                    print(f"stat list from {url}: {e!r}", flush=True)
            if err and not self.cache.exists():
                raise err
            # otherwise keep using the last good copy (possibly stale) and try again next round
        self._build(json.loads(self.cache.read_text()))
        self.loaded_at = time.time()

    def match(self, line: str) -> dict | None:
        kind = "explicit"
        for prefix, k in KIND.items():
            if line.startswith(prefix):
                line, kind = line[len(prefix):], k
        text, nums = template(line)
        for k in (kind, "explicit") if kind != "explicit" else ("explicit",):
            ids = self.by_kind.get(k, {}).get(text)
            if ids:
                value = sum(nums) / len(nums) if nums else None
                return {"line": line, "ids": ids, "kind": k, "value": value, "nums": nums}
        return None


def min_value(m: dict, roll: float) -> float | int:
    """Lowest roll to search for. Skill levels are whole numbers and +2 vs +3 is a different item, so they're
    searched as-is (this level or higher). Other whole-number mods round down to a whole number; decimal mods
    (e.g. 0.25 charges per second) keep two decimals."""
    v = m["value"]
    if LEVEL_RE.search(m["line"]):
        return int(round(v))
    if all(float(n).is_integer() for n in m.get("nums", [v])):
        return max(1, math.floor(v * roll)) if v >= 1 else math.floor(v * roll)
    return round(v * roll, 2)


def build_query(item: dict, index: StatIndex, roll: float = 0.8, max_mods: int = 6) -> dict:
    """Search for items like this one: same base, its best mods at >= 80% of its rolls.

    Returns a strict query (all mods required) and a loose one (all but two), because a perfect
    match often has zero listings. The caller tries strict first and falls back to loose.
    """
    matched, unmatched = [], []
    for line in item.get("mods", []):
        m = index.match(line)
        (matched if m else unmatched).append(m or line)
    picked = matched[:max_mods]
    val = lambda m: {"value": {"min": min_value(m, roll)}} if m["value"] else {}
    # "disabled": False matches what the trade site itself writes into shared search links
    single = [{"id": m["ids"][0], **val(m), "disabled": False} for m in picked if len(m["ids"]) == 1]
    either = [{"type": "count", "value": {"min": 1}, "filters": [{"id": i, **val(m), "disabled": False} for i in m["ids"]]}
              for m in picked if len(m["ids"]) > 1]
    base = {
        "status": {"option": "available"},  # instant buyout AND in-person (whisper) listings, as the player asked
        "type": item["base"],
        "filters": {"type_filters": {"filters": {"rarity": {"option": "nonunique"}}}},
    }
    # Main search: with 4+ mods, any listing that has all but one of them (rare items with every mod at 80%+ of
    # yours are rare too, and the trade site limits how many searches a player may run, so one good search beats
    # a strict one that finds nothing plus a fallback).
    main = ({"type": "count", "value": {"min": len(single) - 1}, "filters": single} if len(single) >= 4
            else {"type": "and", "filters": single})
    strict = {"query": {**base, "stats": [main, *either]}, "sort": {"price": "asc"}}
    need = max(1, len(single) - 2)
    loose = {"query": {**base, "stats": [{"type": "count", "value": {"min": need}, "filters": single}]}, "sort": {"price": "asc"}}
    return {"strict": strict, "loose": loose, "matched": picked, "unmatched": unmatched}
