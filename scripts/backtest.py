#!/usr/bin/env python3
"""Measure how good our rare prices are, against real listings.

For each sampled listing on the trade site we do what the site does for a player's item: ask our API for the
search (/v1/query), run it the way the helper does (main -> wider -> widest while fewer than 3 are found), leave
the listing itself out, and take the price rule's answer. Then we compare with what the listing actually asks.

What the numbers mean:
  too high   our price is more than 2x the listing's own ask. This is always an error: the item itself can be
             bought for less than we say it is worth. (The 19 div twink boots were this.)
  far below  our price is under 20% of the ask. Not always an error: unsold listings are often overpriced. But a
             high share means comparables are junk that only looks similar.
  no price   fewer than 1 comparable found after all three searches.
  ratio      our price / the ask. Around 0.5-1 is healthy: the cheapest similar item is a bit under a typical ask.

Run from the repo root (the trade site allows 30 searches per 5 minutes per IP; this paces itself under that
and stops on the first refusal):
  .venv/bin/python scripts/backtest.py --per 3                    # 8 slots x 3 listings, about 10 minutes
  .venv/bin/python scripts/backtest.py --cats armour.boots --per 6
  .venv/bin/python scripts/backtest.py --replay backtest/<file>.jsonl   # same listings again, after a change
  .venv/bin/python scripts/backtest.py --replay backtest/<file>.jsonl --trial   # ...with the changes on trial (as beta gets them)
Results: backtest/<utc time>-<league>.jsonl, one line per listing, plus a summary on screen.
--feed also sends every listing seen to /v1/market (base, mods, price; no seller), which is what the price
learning runs on.
"""
from __future__ import annotations

import argparse, json, os, re, statistics, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.cache import cheap_end, wall   # the live price rule, not a copy of it

TRADE = "https://www.pathofexile.com/api/trade2"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
      "Content-Type": "application/json", "Accept": "application/json"}
CATS = ["armour.helmet", "armour.chest", "armour.gloves", "armour.boots", "accessory.ring", "accessory.amulet",
        "accessory.belt", "weapon.bow"]
PACE = 10.5        # seconds between searches: 30 per 5 minutes is the tightest rule
SNAP = {"Conquerors of Wraeclast": "conquerors-of-wraeclast", "HC Conquerors of Wraeclast": "hc-conquerors-of-wraeclast"}


# Keep one session, as a browser does. Without this every answer set a new anonymous session cookie, and the site
# refused all requests for 10 minutes after about 30 of them (twice, at the 31st and 34th request, with none of its
# published limits reached). With the cookie kept, 77 requests in 11 minutes went through.
import http.cookiejar
urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())))


class Stop(Exception):
    pass


class Trade:
    """Searches and fetches, kept under the trade site's limits. Every answer carries the rules for its kind of
    request ("30:300:1800" = at most 30 per 300 s, or wait 1800 s) and how much is used; we keep our own log of
    request times per kind and wait before a request that would come within two of a cap. A refusal ends the run:
    retrying into a ban only lengthens it, and the same limit is the player's own."""
    DEFAULT = {"search": [(5, 10), (15, 60), (30, 300)], "fetch": [(6, 4), (12, 12), (24, 300)]}   # until the site tells us

    def __init__(self, league: str, budget: int):
        self.league, self.budget, self.used = league, budget, 0
        self.rules = {k: list(v) for k, v in self.DEFAULT.items()}
        self.times: dict[str, list[float]] = {"search": [], "fetch": []}
        self.seen: dict[str, str] = {}      # the rules the site reported, per kind of request

    def _wait(self, kind: str) -> None:
        gap = PACE if kind == "search" else 2.0
        while True:
            now, ts = time.time(), self.times[kind]
            need = (ts[-1] + gap - now) if ts else 0
            for cap, window in self.rules[kind]:
                recent = [t for t in ts if t > now - window]
                if len(recent) >= max(1, cap - 2):
                    need = max(need, recent[0] + window - now + 0.5)
            if need <= 0:
                return
            time.sleep(min(need, 30))

    def _call(self, kind: str, req) -> dict:
        self._wait(kind)
        try:
            resp = urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise Stop(f"the trade site refused a {kind} (retry after {e.headers.get('Retry-After')} s; rules {e.headers.get('X-Rate-Limit-Ip')}, used {e.headers.get('X-Rate-Limit-Ip-State')})")
            raise RuntimeError(f"trade site answered {e.code}: {e.read()[:200]!r}")
        self.times[kind].append(time.time())
        rules, state = resp.headers.get("X-Rate-Limit-Ip", ""), resp.headers.get("X-Rate-Limit-Ip-State", "")
        if rules:
            self.seen[kind] = f"{rules} (used {state})"
        try:
            parsed = [(int(r.split(":")[0]), int(r.split(":")[1])) for r in rules.split(",") if r]
            used = [int(x.split(":")[0]) for x in state.split(",") if x]
            if parsed:
                self.rules[kind] = [(c, w) for c, w in parsed if w <= 600] or parsed
                # other requests from this address (the player's own searches) count too: when the site's count is
                # ahead of ours, act as if those were ours, made just now
                for (c, w), u in zip(parsed, used):
                    mine = sum(1 for t in self.times[kind] if t > time.time() - w)
                    if w <= 600 and u > mine:
                        self.times[kind] = sorted(self.times[kind] + [time.time()] * (u - mine))
                    if w > 600 and u >= c * 0.8 and kind == "search":
                        self.budget = self.used        # four fifths of the long window gone: leave the rest to the player
        except ValueError:
            pass
        return json.loads(resp.read())

    def search(self, query: dict) -> dict:
        if self.used >= self.budget:
            raise Stop(f"search budget of {self.budget} used")
        self.used += 1
        return self._call("search", urllib.request.Request(f"{TRADE}/search/poe2/{urllib.parse.quote(self.league)}", data=json.dumps(query).encode(), headers=UA))

    def fetch(self, ids: list[str], qid: str) -> list[dict]:
        return self._call("fetch", urllib.request.Request(f"{TRADE}/fetch/{','.join(ids[:10])}?query={qid}", headers=UA)).get("result") or []


def plain(m) -> str:
    s = m.get("description") if isinstance(m, dict) else m
    return re.sub(r"\[(?:[^\]|]*\|)?([^\]]*)\]", r"\1", s or "")


def as_item(x: dict) -> dict:
    """A trade listing as the site would send a player's own item to /v1/query."""
    it = x["item"]
    mods = ([plain(m) for m in it.get("explicitMods") or []] + ["Fractured: " + plain(m) for m in it.get("fracturedMods") or []]
            + ["Desecrated: " + plain(m) for m in it.get("desecratedMods") or []])
    q = next((p for p in it.get("properties") or [] if "Quality" in plain(p.get("name", ""))), None)
    lvl = next((r for r in it.get("requirements") or [] if "Level" in plain(r.get("name", ""))), None)
    out = {"base": it.get("baseType"), "rarity": "rare", "mods": mods[:20]}
    if q:
        out["quality"] = float(re.sub(r"[^\d.]", "", q["values"][0][0]) or 0)
    if lvl:
        out["req"] = int(re.sub(r"\D", "", str(lvl["values"][0][0])) or 0) or None
    rm = [plain(m) for m in it.get("runeMods") or [] if not plain(m).startswith("Bonded:")]
    if rm:
        out["rmods"] = rm[:8]
    return {k: v for k, v in out.items() if v is not None}


def compact(x: dict, rates: dict) -> dict | None:
    it, p = x["item"], (x.get("listing") or {}).get("price") or {}
    div = to_div(p, rates)
    if div is None:
        return None
    return {"iid": x["id"], "base": it.get("baseType"), "frame": it.get("frameType"), "div": div,
            "mods": {"e": [plain(m) for m in it.get("explicitMods") or []], "f": [plain(m) for m in it.get("fracturedMods") or []],
                     "d": [plain(m) for m in it.get("desecratedMods") or []], "i": [plain(m) for m in it.get("implicitMods") or []]}}


def to_div(p: dict, rates: dict) -> float | None:
    a, c = p.get("amount"), p.get("currency")
    if not a or a <= 0:
        return None
    return a if c == "divine" else a / rates["exalted"] if c == "exalted" else a / rates["chaos"] if c == "chaos" else None


FEED = {"sent": 0, "stored": 0, "errors": []}     # a feed that fails silently teaches nothing: count it


def feed_market(base: str, body: dict) -> None:
    FEED["sent"] += 1
    # without a login the trade site's search ids are hundreds of characters; our API takes 80. Only sameness matters.
    if len(body["grp"]) > 80:
        import hashlib
        body = {**body, "grp": body["grp"][:7].rstrip("-") + "-" + hashlib.sha256(body["grp"].encode()).hexdigest()[:32]}
    try:
        FEED["stored"] += api(base, "/v1/market", body).get("stored", 0)
    except Exception as e:
        detail = e.read()[:300].decode("utf-8", "replace") if isinstance(e, urllib.error.HTTPError) else ""
        FEED["errors"].append(f"{type(e).__name__}: {e} {detail}"[:420])


KEEP_TIGHT = 30     # listings read from a tight search (--keep-tight); the helper reads 10
ORIGIN = "https://costofexile.com"     # --trial sends beta's, so our API answers with the search changes on trial


def api(base: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Origin": ORIGIN})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def sample(trade: Trade, cat: str, per: int, rates: dict, feed: str | None = None) -> list[dict]:
    """Newest listings of one category: a mix of prices, asked by people who just looked at the market."""
    q = {"query": {"status": {"option": "available"}, "filters": {"type_filters": {"filters": {"category": {"option": cat}, "rarity": {"option": "nonunique"}}}}},
         "sort": {"indexed": "desc"}}
    s = trade.search(q)
    got, sellers, fresh = [], set(), []
    for i in range(0, min(len(s.get("result") or []), 50), 10):
        page = trade.fetch(s["result"][i:i + 10], s["id"])
        for x in page:
            it, who = x.get("item") or {}, ((x.get("listing") or {}).get("account") or {}).get("name")
            if it.get("frameType") != 2 or it.get("corrupted") or len(it.get("explicitMods") or []) < 3:
                continue
            if who in sellers or to_div((x.get("listing") or {}).get("price") or {}, rates) is None:
                continue      # one listing per seller: a bulk lister shouldn't be the whole sample
            sellers.add(who)
            got.append(x)
        fresh.extend(c for c in (compact(x, rates) for x in page) if c and c.get("frame") == 2)
        if sum(1 for y in got if to_div(y["listing"]["price"], rates) * rates["exalted"] >= 3) >= per * 2:
            break
    if feed and fresh:    # a plain sample of what is for sale: the baseline that worn gear is compared with
        feed_market(feed, {"league": trade.league, "base": fresh[0]["base"], "grp": "sample-" + s["id"], "listings": fresh[:30]})
    # Most fresh listings ask 1-2 exalted (the price floor). Keep one of those per slot, since most gear is
    # worth that, and spread the rest over the price range: the items worth something are where prices go wrong.
    got.sort(key=lambda x: to_div(x["listing"]["price"], rates))
    floor = [x for x in got if to_div(x["listing"]["price"], rates) * rates["exalted"] < 3]
    rest = [x for x in got if x not in floor]
    pick = floor[:1] if per > 1 or not rest else []
    need = per - len(pick)
    if len(rest) <= need:
        return (pick + rest + floor[1:])[:per]
    step = (len(rest) - 1) / (need - 1) if need > 1 else 0
    return pick + [rest[round(i * step)] for i in range(need)]


def price_one(trade: Trade, base: str, league: str, x: dict, rates: dict, feed: bool) -> dict:
    item = as_item(x)
    ask = to_div(x["listing"]["price"], rates)
    row = {"id": x["id"], "base": item["base"], "ask": round(ask, 4), "item": item}
    try:
        q = api(base, "/v1/query", {"league": league, "item": item})
    except Exception as e:      # an item our API can't build a search for is a result too
        return {**row, "error": f"query: {e}"[:200]}
    row.update(cat=q.get("category"), key=q["key"], unmatched=q.get("unmatched") or [],
               filters=[f["text"] + (" (not searched)" if f.get("skip") else "") for f in q.get("filters") or []])
    mode, s = "strict", trade.search(q["strict"])
    row["strict_total"] = s.get("total", 0)
    main_search = s
    if q.get("tight") and s.get("total", 0) >= (q.get("tight_from") or 10 ** 9):     # as the helper does (1.0.4+)
        t = trade.search(q["tight"])
        row["tight_total"] = t.get("total", 0)
        if t.get("total", 0) >= 3:
            mode, s = "tight", t
    if s.get("total", 0) < 3 and q.get("loose") and q["loose"] != q["strict"]:
        mode, s = "loose", trade.search(q["loose"])
    if s.get("total", 0) < 3 and q.get("widest"):
        w = trade.search(q["widest"])
        if w.get("total", 0) > s.get("total", 0):
            mode, s = "widest", w
    def read(res: dict, n: int) -> list[dict]:
        ids = [i for i in (res.get("result") or []) if i != x["id"]][:n]
        got = [y for i in range(0, len(ids), 10) for y in trade.fetch(ids[i:i + 10], res["id"])]
        return [c for c in (compact(y, rates) for y in got) if c]
    # The helper reads the 10 cheapest. For the tight search, read up to KEEP_TIGHT and price both ways, and price
    # the main search's 10 too, so one run compares all three on the same listing.
    comps = read(s, KEEP_TIGHT if mode == "tight" else 10)
    if mode == "tight":
        deep = sorted(c["div"] for c in comps)
        row.update(read_n=len(deep), est_deep=round(cheap_end(deep), 4) if deep else None, wall_deep=wall(deep) if deep else 0)
        was = sorted(c["div"] for c in read(main_search, 10))
        row["est_main"] = round(cheap_end(was), 4) if was else None
        comps = comps[:10]
    prices = sorted(c["div"] for c in comps)
    est = cheap_end(prices) if prices else None
    row.update(mode=mode, total=s.get("total", 0), self_in=x["id"] in (s.get("result") or [])[:11], comps=[round(p, 4) for p in prices],
               est=round(est, 4) if est else None, wall=wall(prices) if prices else 0, ratio=round(est / ask, 3) if est else None)
    if feed and comps:
        feed_market(base, {"league": league, "base": item["base"], "grp": s["id"], "key": q["key"], "mode": mode, "listings": comps[:30]})
    return row


def summary(rows: list[dict]) -> str:
    done = [r for r in rows if "error" not in r]
    priced = [r for r in done if r.get("est")]
    if not done:
        return "nothing priced"
    hi = [r for r in priced if r["ratio"] > 2]
    lo = [r for r in priced if r["ratio"] < 0.2]
    out = [f"{len(done)} listings · priced {len(priced)} · no price {len(done) - len(priced)}"]
    if priced:
        out.append(f"too high (over 2x the item's own ask): {len(hi)} of {len(priced)} = {100 * len(hi) / len(priced):.0f}%")
        out.append(f"far below (under 20% of the ask):     {len(lo)} of {len(priced)} = {100 * len(lo) / len(priced):.0f}%")
        out.append(f"within 0.33x-1.5x of the ask:         {sum(1 for r in priced if 0.33 <= r['ratio'] <= 1.5)} of {len(priced)}")
        out.append(f"median ratio (our price / ask): {statistics.median(r['ratio'] for r in priced):.2f}")
        out.append("search used: " + ", ".join(f"{m} {sum(1 for r in priced if r['mode'] == m)}" for m in ("strict", "tight", "loose", "widest")))
    tight = [r for r in priced if r["mode"] == "tight" and r.get("est_main") and r.get("est_deep")]
    if tight:      # the same listings priced three ways
        col = lambda k: [r[k] / r["ask"] for r in tight]
        line = lambda name, v: f"  {name:34} median ratio {statistics.median(v):.2f} · under 20% of ask {sum(1 for x in v if x < 0.2)} · within 0.33x-1.5x {sum(1 for x in v if 0.33 <= x <= 1.5)} · over 2x {sum(1 for x in v if x > 2)}"
        out.append(f"the {len(tight)} listings that got the tight search, priced three ways:")
        out.append(line("main search, 10 read", col("est_main")))
        out.append(line("tight search, 10 read (helper now)", col("est")))
        out.append(line(f"tight search, up to {KEEP_TIGHT} read", col("est_deep")))
        out.append(f"  reading more changed the price on {sum(1 for r in tight if r['est_deep'] != r['est'])} of {len(tight)}")
    by = {}
    for r in done:
        by.setdefault(r.get("cat") or "?", []).append(r)
    for cat, rs in sorted(by.items()):
        ps = [r for r in rs if r.get("est")]
        out.append(f"  {cat:18} n={len(rs)} priced={len(ps)}" + (f" median ratio {statistics.median(r['ratio'] for r in ps):.2f}" if ps else ""))
    for label, bad in (("TOO HIGH", sorted(hi, key=lambda r: -r["ratio"])), ("FAR BELOW", sorted(lo, key=lambda r: r["ratio"]))):
        for r in bad[:8]:
            out.append(f"  {label}: {r['base']} asks {r['ask']} div, we say {r['est']} ({r['mode']}, {r['total']} found, comps {r['comps'][:5]})")
            out.append("      " + " | ".join(r["item"]["mods"][:7])[:230])
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--league", default="Conquerors of Wraeclast")
    ap.add_argument("--cats", default=",".join(CATS))
    ap.add_argument("--per", type=int, default=3)
    ap.add_argument("--api", default="https://api.costofexile.com")
    ap.add_argument("--budget", type=int, default=80, help="most searches to run")
    ap.add_argument("--feed", action="store_true", help="send the listings seen to /v1/market")
    ap.add_argument("--trial", action="store_true", help="ask our API as beta.costofexile.com does: with the search changes on trial")
    ap.add_argument("--keep-tight", type=int, default=30, help="listings to read from a tight search, to compare with the helper's 10")
    ap.add_argument("--replay", help="a results file: price the same listings again (skips sampling)")
    ap.add_argument("--out", default="backtest")
    a = ap.parse_args()
    global ORIGIN, KEEP_TIGHT
    KEEP_TIGHT = a.keep_tight
    if a.trial:
        ORIGIN = "https://beta.costofexile.com"
    snap = json.loads(urllib.request.urlopen(urllib.request.Request(
        f"https://costofexile.com/data/{SNAP.get(a.league, re.sub(r'[^a-z0-9]+', '-', a.league.lower()))}.json", headers={"User-Agent": "costofexile-backtest"}), timeout=30).read())
    rates = snap["rates"]
    trade = Trade(a.league, a.budget)
    os.makedirs(a.out, exist_ok=True)
    path = Path(a.out) / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{re.sub(r'[^a-z0-9]+', '-', a.league.lower())}.jsonl"
    rows = []
    print(f"league {a.league} · 1 div = {rates['exalted']} ex = {rates['chaos']} c · results -> {path}", flush=True)
    try:
        with open(path, "w") as f:
            def run(x):
                row = price_one(trade, a.api, a.league, x, rates, a.feed)
                row["raw"] = {"id": x["id"], "item": {k: x["item"].get(k) for k in ("baseType", "frameType", "explicitMods", "fracturedMods", "desecratedMods", "implicitMods", "runeMods", "properties", "requirements", "ilvl")},
                              "listing": {"price": x["listing"]["price"]}}
                rows.append(row); f.write(json.dumps(row) + "\n"); f.flush()
                print(f"  {row.get('cat') or '?':16} {row['base'][:26]:26} ask {row['ask']:<8} -> {row.get('est')} ({row.get('mode')}, {row.get('total')} found){'  ' + row['error'] if 'error' in row else ''}", flush=True)
            if a.replay:
                for line in open(a.replay):
                    run(json.loads(line)["raw"])
            else:
                for cat in a.cats.split(","):
                    for x in sample(trade, cat, a.per, rates, a.api if a.feed else None):
                        run(x)
    except Stop as e:
        print(f"stopped: {e}", flush=True)
    print(f"\n{trade.used} searches used · limits the site reported: {trade.seen}", flush=True)
    if a.feed:
        print(f"market feed: {FEED['sent']} posts, {FEED['stored']} listings stored" + (f", {len(FEED['errors'])} failed: {FEED['errors'][:3]}" if FEED["errors"] else ""), flush=True)
    print(summary(rows), flush=True)


if __name__ == "__main__":
    main()
