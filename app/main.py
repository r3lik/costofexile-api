"""CostofExile API.

  GET  /healthz, /readyz         liveness / readiness for Kubernetes
  POST /v1/query                 item -> official trade search (strict + loose) + fingerprint + cached price
  POST /v1/query/batch           same for up to 30 items (a whole character) in one call
  GET  /v1/pob?u=<pobb.in link>   the build code behind a pobb.in link
  POST /v1/own                   items -> each one's own armour / evasion / energy shield (for items with no search)
  GET  /v1/prices/{key}          shared price for a fingerprint, if anyone contributed one recently
  POST /v1/prices                contribute asking prices seen in your own trade search
  POST /v1/share                 store a shared character (compressed text from the site) -> short id
  GET  /v1/share/{id}            fetch it back (links last a year) + its view count
  POST /v1/share/{id}/view       count a view (once a day per visitor)
  GET  /v1/recent                characters recently priced whose page asked to be listed 
  POST /v1/recent/{id}/hide      the operator takes one off that list (needs the moderation token)
  GET  /c/{id}, /c/{id}.png      link preview page + card image (served as s.costofexile.com/<id>)
  GET  /v1/history               daily uniques/currency prices for a league (value-over-time charts)
  GET  /v1/graveyard             Hardcore characters their players listed as dead (public list)
  POST /v1/graveyard             list a dead character (packed like a share) -> id + removal token
  POST /v1/graveyard/{id}/remove take it off the list (needs the token)

This server never logs in to GGG and never runs trade searches. It only reads the public, static
stat list (once a day) and stores prices that users' browsers send it.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import math
import os
import re
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .cache import KEEP_TTL, PriceCache
from .feedback import Feedback
from .history import PriceHistory
from .graveyard import Graveyard
from .shares import ShareStore
from . import preview
from .stats import CATEGORIES, MID_BELOW, TIGHT_FROM, WIDEN_BELOW, WIDEN_MAX, StatIndex, build_query, own_defences, template
from .market import Market, tmpl
from . import upgrades

DATA = Path(os.environ.get("COST_DATA", "/data"))
UA = os.environ.get("COST_UA", "CostofExile/0.1 (+https://costofexile.com)")
SALT = os.environ.get("COST_SALT", "dev-salt")
ORIGINS = os.environ.get("COST_ORIGINS", "https://costofexile.com,https://www.costofexile.com").split(",")

@asynccontextmanager
async def lifespan(_app):
    task = asyncio.create_task(upkeep())   # stat list refresh + cache pruning, hourly
    yield
    task.cancel()


app = FastAPI(title="CostofExile API", docs_url=None, redoc_url=None, lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def refused(req: Request, exc: RequestValidationError):
    """A refused request says why in the log (which field, which rule; never the value): the market feed was
    refused for a week without a trace."""
    print(f"refused: {req.url.path} " + "; ".join(f"{'.'.join(map(str, e.get('loc', ())))[:80]} {e.get('type')} {e.get('ctx') or ''}" for e in exc.errors()[:6]), flush=True)
    return await request_validation_exception_handler(req, exc)


app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["GET", "POST"], allow_headers=["Content-Type", "Authorization"])
stats = StatIndex(DATA / "stats.json", UA)
prices = PriceCache(DATA / "prices.sqlite", ttl=int(float(os.environ.get("COST_TTL_H", "24")) * 3600))
shares = ShareStore(DATA / "shares.sqlite")
feedback = Feedback(DATA / "feedback.sqlite")
graveyard = Graveyard(DATA / "graveyard.sqlite")
market = Market(DATA / "market.sqlite")
history = PriceHistory(DATA / "history.sqlite", os.environ.get("COST_SITE", "https://costofexile.com"), UA)


class Item(BaseModel):
    base: str = Field(max_length=80)
    rarity: str = Field(default="rare", max_length=10)
    name: Optional[str] = Field(default=None, max_length=80)
    mods: list[str] = Field(default_factory=list, max_length=20)
    quality: Optional[float] = Field(default=None, ge=0, le=40)   # weapons: counts toward physical DPS
    req: Optional[int] = Field(default=None, ge=1, le=100)        # level requirement (or the character's level): twink gear
    # implicit and socketed-rune lines (not searched as mods): weapon DPS and upgrade comparisons count them
    imp: Optional[list[str]] = Field(default=None, max_length=6)
    clvl: Optional[int] = Field(default=None, ge=1, le=100)       # the wearer's level: implicits are required on endgame items only
    rmods: Optional[list[str]] = Field(default=None, max_length=8)


class QueryIn(BaseModel):
    league: str = Field(max_length=60)
    item: Item
    peek: bool = False    # a listing someone is looking at, not gear they wear: leave it out of the worn-gear counts


class BatchIn(BaseModel):
    league: str = Field(max_length=60)
    items: list[Item] = Field(min_length=1, max_length=30)
    # the character's class and ascendancy, for mod suggestions (what players like this one wear): see worn()
    cls: Optional[str] = Field(default=None, max_length=40)
    asc: Optional[str] = Field(default=None, max_length=40)


class OwnIn(BaseModel):
    items: list[Item] = Field(min_length=1, max_length=30)


class ShareIn(BaseModel):
    payload: str = Field(min_length=16, max_length=24000)   # room for a shared upgrade scan
    prev: Optional[str] = Field(default=None, max_length=8)  # the character's link before this one: views carry on
    list: Optional[bool] = None    # True: show it on the Recently priced list; False: keep this character off it


class GraveIn(BaseModel):
    payload: str = Field(min_length=16, max_length=12000)
    token: Optional[str] = Field(default=None, max_length=64)


class GraveOut(BaseModel):
    token: str = Field(min_length=8, max_length=64)


class PricesIn(BaseModel):
    key: str = Field(min_length=16, max_length=40)
    league: str = Field(max_length=60)
    prices: list[float] = Field(min_length=1, max_length=40)  # asking prices in Divine Orbs
    total: Optional[int] = Field(default=None, ge=0, le=1_000_000)         # how many listings the search matched
    ceil: Optional[list[float]] = Field(default=None, max_length=40)       # the "as good as yours" search's prices
    ctotal: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    mode: Optional[str] = Field(default=None, pattern=r"^(strict|tight|mid|loose|widest)$")   # which search decided the price
    first: Optional[int] = Field(default=None, ge=0, le=1_000_000)         # how many the main search matched
    trial: Optional[bool] = None                                           # a trial rule decided this price
    cat: Optional[str] = Field(default=None, pattern=r"^[a-z]+(\.[a-z0-9]+)?$", max_length=40)   # item category, for the report


# --- per-visitor rate limit (in memory; one replica) -------------------------------------
HITS: dict[str, deque] = defaultdict(deque)


def client_ip(req: Request) -> str:
    # Traefik overwrites X-Real-IP with the address that actually connected, so a visitor can't fake it.
    # Only trust it when the request really came through Traefik (a pod address), not straight to the pod.
    peer = req.client.host if req.client else "?"
    if peer.startswith("10.42.") or peer in ("127.0.0.1", "testclient"):
        return req.headers.get("x-real-ip") or peer
    return peer


def limit(req: Request, n: int, per: float) -> None:
    # rate limit per visitor, keyed by a salted hash (the raw IP is never kept, not even in memory)
    k, now = f"{req.url.path}|{PriceCache.who(client_ip(req), SALT)}", time.time()
    q = HITS[k]
    while q and q[0] < now - per:
        q.popleft()
    if len(HITS) > 50_000:  # forget idle visitors
        for key in [x for x, d in HITS.items() if not d or d[-1] < now - 3600]:
            HITS.pop(key, None)
    if len(q) >= n:
        raise HTTPException(429, "Slow down a little.", headers={"Retry-After": str(int(per))})
    q.append(now)


def fingerprint(base: str, matched: list[dict]) -> str:
    """Similar items share a key: same base, same stats, values in ~10% buckets."""
    parts = sorted(f'{m["ids"][0]}:{round(math.log(m["value"]) / math.log(1.1)) if m["value"] else 0}' for m in matched)
    return hashlib.sha1((base + "|" + ",".join(parts)).encode()).hexdigest()[:24]


def trade_url(league: str, q: dict) -> str:
    return f"https://www.pathofexile.com/trade2/search/poe2/{quote(league)}?q={quote(json.dumps(q, separators=(',', ':')))}"


# --- routes ----------------------------------------------------------------------------------
@app.get("/healthz")
def healthz():
    """Liveness: the process is up. Kubernetes restarts the pod if this stops answering."""
    return {"ok": True}


@app.get("/readyz")
def readyz():
    """Readiness: only take traffic once the stat list is loaded."""
    if not stats.by_kind:
        raise HTTPException(503, "loading stat list")
    return {"ok": True, "stats_age_s": int(time.time() - stats.loaded_at)}


class FeedbackIn(BaseModel):
    message: str = Field(min_length=5, max_length=3000)
    page: str = Field(default="", max_length=200)          # the address the visitor was on (path only)
    contact: str = Field(default="", max_length=120)       # optional: where to reply
    context: str = Field(default="", max_length=200)       # league, helper version, beta on/off: for reproducing a bug
    website: str = Field(default="", max_length=200)       # a field people never see: only bots fill it in


@app.post("/v1/feedback")
def feedback_add(body: FeedbackIn, req: Request):
    """A message from the site's Feedback form. Stored only; a job on the owner's computer emails it."""
    limit(req, 5, 3600)
    if body.website.strip():        # a bot: say thanks, keep nothing
        return {"ok": True}
    contact = body.contact.strip()
    if contact and not re.match(r"^[^@\s<>]{1,64}@[^@\s<>]{1,60}\.[A-Za-z]{2,}$", contact):
        raise HTTPException(400, "That doesn't look like an email address. Leave it empty if you don't want a reply.")
    clean = lambda s: "".join(ch for ch in s if ch == "\n" or ch >= " ").strip()      # no control characters
    if not feedback.add(clean(body.message), clean(body.page)[:200], contact, clean(body.context)[:200]):
        raise HTTPException(503, "The feedback box is full right now. Please try again tomorrow.")
    return {"ok": True}


BETA_ORIGIN = re.compile(r"^https://(beta|dev)\.costofexile\.com$|^http://(127\.0\.0\.1|localhost)(:\d+)?$")


def trying(req: Request) -> frozenset:
    """Which trial search changes apply to this request: all of stats.EXPERIMENTS when it comes from a testing
    site (the browser says which site a request came from in its Origin header); from costofexile.com, only the
    promoted ones (stats.PROMOTED)."""
    from . import stats as S
    return frozenset(S.EXPERIMENTS) if BETA_ORIGIN.match(req.headers.get("origin") or "") else frozenset(S.PROMOTED & set(S.EXPERIMENTS))


@app.get("/v1/experiments")
def experiments(req: Request):
    """What the testing sites search differently from the live site, if anything."""
    from . import stats as S
    return {"on": bool(trying(req)), "trials": S.EXPERIMENTS, "live": sorted(S.PROMOTED & set(S.EXPERIMENTS))}


RESULT_TRIALS = frozenset({"tight", "widen"})    # trials that change which search's result is used, not the search


def answer(q: dict, base: str, league: str, tr: frozenset) -> dict:
    """The key(s), trial settings and cached price for one built search.

    key: the item's fingerprint, the same on every site. key_trial: where a testing site keeps a price that a trial
    rule decided (the tighter or the wider search). A price from the plain main search is the same on every site
    and is stored under `key` from wherever it was found. A testing site reads its trial price first; it falls back
    to the shared one only when no trial rule would have changed it (the main search matched 8 to 299)."""
    key = fingerprint(q["category"] or base, q["matched"])
    # Trial "keep" (see EXPERIMENTS): a flask or charm priced in the last week isn't searched again
    ttl = KEEP_TTL if "keep" in tr and str(q["category"] or "").startswith("flask") else None
    rule = "agree" if "agree" in tr and "fair" in tr else "fair" in tr     # which price rule reads the stored listings
    out = {"key": key, "key_trial": None, "tight": q["tight"], "tight_from": TIGHT_FROM if q["tight"] else None,
           "mid": q.get("mid"), "mid_below": MID_BELOW if q.get("mid") else None,
           "widen_below": None, "widen_max": None, "fair": "fair" in tr, "agree": rule == "agree", "cached": prices.get(key, league, rule, ttl)}
    if tr & RESULT_TRIALS:
        out["key_trial"] = kt = fingerprint(q["category"] or base, q["matched"] + [{"ids": ["try-result"], "value": None}])
        if q.get("widen"):
            out.update(widen_below=WIDEN_BELOW, widen_max=WIDEN_MAX)
        shared = out["cached"]
        low = WIDEN_BELOW if q.get("widen") else 0
        high = TIGHT_FROM if q["tight"] else 10 ** 9
        plain = shared and shared.get("total") is not None and low <= shared["total"] < high
        out["cached"] = prices.get(kt, league, rule, ttl) or (shared if plain else None)
    return out


# Learn from what players wear: off until the privacy page that describes it is live (COST_LEARN_WORN=1).
LEARN_WORN = os.environ.get("COST_LEARN_WORN") == "1"


# ...and with the wearer's class, ascendancy and weapon type, for mod suggestions. From the testing sites only
# until the privacy line that says so is on the live site; then COST_LEARN_BUILD=1 turns it on for everyone.
LEARN_BUILD = os.environ.get("COST_LEARN_BUILD") == "1"


def worn(league: str, cat: str | None, item, build: dict | None = None) -> None:
    """Note an equipped rare's category and mod types (no rolls, nothing about the player) for demand learning."""
    if LEARN_WORN and item.rarity in (None, "rare"):
        market.wear(league, cat, item.base, item.mods, build)


@app.post("/v1/query")
def query(body: QueryIn, req: Request):
    limit(req, 60, 60)
    if not stats.by_kind:
        raise HTTPException(503, "Stat list not loaded yet.")
    q = build_query(body.item.model_dump(), stats, market=market, league=body.league, trying=trying(req))
    a = answer(q, body.item.base, body.league, trying(req))
    if not body.peek:
        worn(body.league, q["category"], body.item)
    return {**a, "matched": [m["line"] for m in q["matched"]], "unmatched": q["unmatched"],
            "category": q["category"], "filters": q["filters"], "own": q["own"],
            "strict": q["strict"], "loose": q["loose"], "widest": q["widest"], "ceil": q["ceil"],
            "url": {"strict": trade_url(body.league, q["strict"]), "loose": trade_url(body.league, q["loose"])},
            "left": market.left(body.league, a["key"])}


@app.post("/v1/query/batch")
def query_batch(body: BatchIn, req: Request):
    """One call for a whole character: a search + cached price for every item, in order."""
    limit(req, 20, 60)
    if not stats.by_kind:
        raise HTTPException(503, "Stat list not loaded yet.")
    out = []
    build = None
    if (LEARN_BUILD or BETA_ORIGIN.match(req.headers.get("origin") or "")) and (body.cls or body.asc):
        build = {"cls": body.cls, "asc": body.asc, "wcat": next((c for c in (CATEGORIES.get(i.base) for i in body.items) if c and c.startswith("weapon.")), None)}
    for it in body.items:
        q = build_query(it.model_dump(), stats, market=market, league=body.league, trying=trying(req))
        a = answer(q, it.base, body.league, trying(req))
        worn(body.league, q["category"], it, build)
        out.append({**a, "matched": len(q["matched"]), "unmatched": q["unmatched"],
                    "category": q["category"], "filters": q["filters"], "own": q["own"],
                    "strict": q["strict"], "loose": q["loose"], "widest": q["widest"], "ceil": q["ceil"], "url": trade_url(body.league, q["strict"]),
                    "left": market.left(body.league, a["key"])})
    return {"items": out}


class MarketIn(BaseModel):
    league: str = Field(max_length=80)
    base: str = Field(max_length=80)
    # Loose on purpose: a report that is a little off (a longer search id, a few listings too many, an odd entry)
    # is trimmed below, not refused. Strict limits here once threw away every report for a week.
    grp: str = Field(min_length=1, max_length=8000)         # the trade search id: its listings are compared together
    listings: list = Field(default_factory=list, max_length=200)
    # pricing searches only (cheapest first): the item's price key and which search ran, to notice listings that leave
    key: Optional[str] = Field(default=None, max_length=120)
    mode: Optional[str] = Field(default=None, max_length=40)


@app.post("/v1/market")
def market_add(body: MarketIn, req: Request):
    """Listings a player's trade search saw (item + price only), to learn which mods move prices."""
    limit(req, 60, 60)
    odd = [w for w, bad in (("%d listings" % len(body.listings), len(body.listings) > 30), ("non-item entries", any(not isinstance(l, dict) for l in body.listings)),
                            ("key of %d" % len(body.key or ""), bool(body.key) and not 16 <= len(body.key) <= 40),
                            ("mode of %d" % len(body.mode or ""), len(body.mode or "") > 10)) if bad]
    if odd:
        print("market: trimmed (" + ", ".join(odd) + ")", flush=True)
    body.listings = [l for l in body.listings if isinstance(l, dict)][:30]
    # the trade site's search ids grew from about ten characters to hundreds: keep a short digest of a long one
    # (cutting it could make two different searches look like one)
    body.grp = body.grp if len(body.grp) <= 80 else "h:" + hashlib.sha1(body.grp.encode()).hexdigest()
    body.mode = (body.mode or "")[:10] or None
    body.key = body.key[:40] if body.key and len(body.key) >= 16 else None
    cat = CATEGORIES.get(body.base)
    if not cat:
        print(f"market: no category for base {body.base[:40]!r}, {len(body.listings)} listings dropped", flush=True)
        return {"stored": 0}
    tiers = market.learn_tiers(cat, body.listings)
    gone = market.track(body.league, f"{body.key}|{body.mode or 'strict'}", body.listings) if body.key else 0
    stored = market.add(body.league, cat, body.grp, body.listings)
    # one line per report (no visitor, no listing): the feed went quiet once without anyone noticing
    print(f"market: {cat} {len(body.listings)} listings, {stored} stored, {tiers} new tiers, {'pricing' if body.key else 'scan'}", flush=True)
    return {"stored": stored, "gone": gone}


@app.get("/v1/market/learned")
def market_learned(league: str, req: Request, resp: Response):
    limit(req, 30, 60)
    resp.headers["Cache-Control"] = "public, max-age=600"
    return market.summary(league)


class UpgradeIn(BaseModel):
    league: str = Field(max_length=80)
    item: Item
    goal: str = Field(max_length=10)
    gain: float = Field(default=0.1, ge=0, le=5)
    budget_ex: Optional[float] = Field(default=None, gt=0, le=10_000_000)
    keep_res: bool = True
    no_uniques: bool = False
    same_type: bool = True     # armour: only the equipped item's armour type (evasion stays evasion)
    same_base: bool = False    # rings and amulets: only the equipped item's base type (pages before "keep implicits")
    keep_imp: Optional[list[str]] = Field(default=None, max_length=6)   # implicit lines an upgrade must have too (a setting)
    want: Optional[list[str]] = Field(default=None, max_length=3)       # mod types an upgrade must have ("# to Level of all Projectile Skills")


@app.post("/v1/upgrades/query")
def upgrade_query(body: UpgradeIn, req: Request):
    limit(req, 60, 60)
    try:
        q = upgrades.build(body.item.model_dump(), body.goal, body.gain, body.budget_ex, body.keep_res, body.no_uniques, index=stats, same_type=body.same_type, same_base=body.same_base,
                           keep_imp=[str(l)[:200] for l in body.keep_imp or []], want=[str(l)[:160] for l in body.want or []])
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {**q, "url": trade_url(body.league, q["query"])}


class ScoreIn(BaseModel):
    item: Item
    goal: str = Field(max_length=10)
    listings: list[dict] = Field(default_factory=list, max_length=30)


POBB = re.compile(r"^(?:https?://)?(?:www\.)?pobb\.in/(?:pob/)?([A-Za-z0-9_-]{4,32})(?:/raw)?/?(?:[?#].*)?$")


def pobb_fetch(pid: str) -> tuple[int, str]:
    """(status, text) of pobb.in's public raw build code. Its own function so the tests can stand in for it."""
    import httpx
    r = httpx.get(f"https://pobb.in/{pid}/raw", headers={"User-Agent": "costofexile.com (build link import)"}, timeout=10, follow_redirects=False)
    return r.status_code, r.text[:600_000]


@app.get("/v1/pob")
def pob_link(u: str, req: Request):
    """The build code behind a pobb.in link (a browser page can't read pobb.in itself). Only pobb.in, only its
    /<id>/raw address built from the id, so this can't be pointed at anything else."""
    limit(req, 20, 60)
    m = POBB.match(u.strip())
    if not m:
        raise HTTPException(400, "Only pobb.in links can be read. For other sites, open the link and copy the build code.")
    try:
        status, text = pobb_fetch(m.group(1))
    except Exception:
        raise HTTPException(502, "pobb.in didn't answer. Try again, or paste the build code.")
    if status == 404:
        raise HTTPException(404, "pobb.in has no build at that link.")
    code = text.strip()
    if status != 200 or not re.fullmatch(r"[A-Za-z0-9_\-+/=]{50,}", code):
        raise HTTPException(502, "pobb.in didn't return a build code. Try again, or paste the build code.")
    return {"code": code}


@app.post("/v1/own")
def own(body: OwnIn, req: Request):
    """Each item's own armour / evasion / energy shield (null when it isn't armour): for items the page doesn't
    ask a search for, such as uniques."""
    limit(req, 30, 60)
    return {"own": [own_defences(it.model_dump()) for it in body.items]}


class TierItem(BaseModel):
    base: str = Field(max_length=80)
    mods: list[str] = Field(default_factory=list, max_length=20)


class TiersIn(BaseModel):
    items: list[TierItem] = Field(max_length=40)


@app.post("/v1/tiers")
def mod_tiers(body: TiersIn, req: Request):
    """The tier of each mod on these items ({t: "P2", m: its roll ranges, l: item level it needs}), or null where
    it isn't known yet: the table is learned from the listings helpers read."""
    limit(req, 30, 60)
    out = []
    for it in body.items:
        cat, row = CATEGORIES.get(it.base), []
        for line in it.mods:
            m = stats.match(str(line)[:200])
            if not m or not m.get("nums"):
                row.append(None)
                continue
            t = template(m["line"])[0]
            ids = list(m["ids"]) + [i for k in ("explicit", "fractured", "desecrated") for i in getattr(stats, "local", {}).get(k, {}).get(t, [])]
            row.append(market.tier_of(cat, list(dict.fromkeys("stat_" + i.split("stat_")[-1] for i in ids if "stat_" in i)), m["nums"]))
        out.append(row)
    return {"tiers": out}


class SuggestItem(BaseModel):
    base: str = Field(max_length=80)
    mods: list[str] = Field(default_factory=list, max_length=20)


class SuggestIn(BaseModel):
    league: str = Field(max_length=80)
    cls: Optional[str] = Field(default=None, max_length=40)
    asc: Optional[str] = Field(default=None, max_length=40)
    weapon: Optional[str] = Field(default=None, max_length=80)     # the equipped weapon's base type
    items: list[SuggestItem] = Field(max_length=30)


@app.post("/v1/upgrades/suggest")
def upgrade_suggest(body: SuggestIn, req: Request):
    """Per item: up to three mod types that players like this one wear in that slot and this item lacks
    ({mod, n, of, share, group: asc | cls | wcat | all, who}). Only mods the trade site can search for."""
    limit(req, 30, 60)
    wcat = CATEGORIES.get(body.weapon or "")
    wcat = wcat if wcat and wcat.startswith("weapon.") else None
    ok = lambda m: bool(upgrades.want_ids(stats, m))
    return {"items": [market.suggest(body.league, CATEGORIES.get(it.base), {tmpl(re.sub(r"^(?:Fractured|Desecrated):\s*", "", str(x))[:160]) for x in it.mods},
                                     body.cls, body.asc, wcat, ok) for it in body.items]}


class ImplicitsIn(BaseModel):
    lines: list[str] = Field(max_length=60)


@app.post("/v1/upgrades/implicits")
def upgrade_implicits(body: ImplicitsIn, req: Request):
    """Which of these implicit lines the trade site can search for: the page offers "keep this implicit" only for those."""
    limit(req, 60, 60)
    return {"ok": [bool(upgrades.implicit_ids(stats, str(l)[:200])[0]) for l in body.lines]}


@app.post("/v1/upgrades/score")
def upgrade_score(body: ScoreIn, req: Request):
    limit(req, 120, 60)
    if body.goal not in upgrades.GOALS:
        raise HTTPException(400, "unknown goal")
    # the listings of an upgrade scan carry their mods' tiers too (helper 1.0.12+): learn them here as well, so
    # worn gear gets its tier tags even when the page's market report doesn't arrive
    by_cat: dict = {}
    for l in body.listings:
        c = CATEGORIES.get(str(l.get("base") or "")) or CATEGORIES.get(body.item.base)
        if c and l.get("tm"):
            by_cat.setdefault(c, []).append(l)
    new = sum(market.learn_tiers(c, ls) for c, ls in by_cat.items())
    print(f"score: {len(body.listings)} listings, {sum(map(len, by_cat.values()))} with tiers, {new} new tiers", flush=True)
    return {"scores": upgrades.score(body.item.model_dump(), body.goal, body.listings)}


@app.get("/v1/prices/{key}")
def get_price(key: str, league: str, req: Request, resp: Response):
    limit(req, 120, 60)
    hit = prices.get(key, league)
    if not hit:
        raise HTTPException(404, "No price for this item in the last day.")
    resp.headers["Cache-Control"] = "public, max-age=300"  # Cloudflare's edge may answer repeats for 5 min
    return hit


@app.post("/v1/prices", status_code=204)
def add_price(body: PricesIn, req: Request):
    limit(req, 30, 60)
    # trial = a testing site sent it and a trial rule decided it (its page then sends key_trial as the key)
    prices.add(body.key, body.league, PriceCache.who(client_ip(req), SALT), body.prices, body.total, body.ceil, body.ctotal,
               mode=body.mode, first=body.first, trial=bool(body.trial), cat=body.cat)
    return Response(status_code=204)


@app.post("/v1/share")
def add_share(body: ShareIn, req: Request):
    limit(req, 10, 60)
    try:
        return {"id": shares.add(body.payload, body.prev, body.list)}
    except ValueError:
        raise HTTPException(400, "That doesn't look like a CostofExile character.")


@app.get("/v1/share/{sid}")
def get_share(sid: str, req: Request, resp: Response):
    limit(req, 60, 60)
    hit = shares.get(sid)
    if not hit:
        raise HTTPException(404, "This share link doesn't exist or has expired.")
    resp.headers["Cache-Control"] = "no-store"  # the view count changes
    return {"payload": hit[0], "views": hit[1]}


# The operator's view of what is being imported. Off unless COST_ADMIN_SHA256 is set (the SHA-256 of a long random
# token; the token itself is never on the server). Character names are left out: class, level, league, value and
# how much got priced are what shows whether pricing works. The id opens the character, for chasing one bug.
ADMIN_SHA = os.environ.get("COST_ADMIN_SHA256", "").strip().lower()


def admin(req: Request) -> None:
    got = req.headers.get("authorization", "")
    tok = got[7:].strip() if got.lower().startswith("bearer ") else ""
    if not ADMIN_SHA or not tok or not hmac.compare_digest(hashlib.sha256(tok.encode()).hexdigest(), ADMIN_SHA):
        raise HTTPException(404, "Not Found")   # the same answer as a path that doesn't exist


@app.get("/v1/admin/recent")
def admin_recent(req: Request, resp: Response, days: int = 7):
    limit(req, 20, 60)
    admin(req)
    resp.headers["Cache-Control"] = "no-store"
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    rows, by_day, by_league = [], {}, {}
    found, characters = shares.recent(max(1, min(days, 365)))   # links are kept a year
    for sid, payload, day, links, views in found:
        try:
            p = preview.decode(payload)
            s, items = preview.summary(p), [i for i in (p["char"].get("items") or []) if isinstance(i, dict)]
        except Exception:
            continue
        px, upx = (p.get("px") if isinstance(p.get("px"), list) else []), (p.get("upx") if isinstance(p.get("upx"), list) else [])
        priced = sum(1 for i in range(len(items)) if (i < len(px) and isinstance(px[i], dict) and num(px[i].get("div"))) or (i < len(upx) and num(upx[i])))
        date = time.strftime("%Y-%m-%d", time.gmtime(day * 86400))
        rows.append({"id": sid, "day": date, "cls": s["cls"], "base": s["base_cls"], "level": s["level"], "league": s["league"],
                     "total": p.get("total") if num(p.get("total")) else None, "conf": s["conf"] and {"word": s["conf"]["word"], "score": s["conf"]["score"]},
                     "items": len(items), "priced": priced, "died": s["died"], "links": links, "views": views})
        by_day[date] = by_day.get(date, 0) + 1
        by_league[s["league"] or "?"] = by_league.get(s["league"] or "?", 0) + 1
    return {"days": days, "characters": characters, "shown": len(rows), "by_day": by_day, "by_league": by_league, "rows": rows}


# ---- Recently priced: a public list of characters whose page asked to be on it (the import form has a "don't list"
# box). Public since the user's go-ahead (RECENT_PUBLIC; False = the dev site only). Names are cut to the game's own
# limit, and the operator can take a character off with a token (COST_MOD_SHA256 = its SHA-256; unset = off).
RECENT_PUBLIC = True
DEV_ORIGIN = re.compile(r"^https://dev\.costofexile\.com$|^http://(127\.0\.0\.1|localhost)(:\d+)?$")
NAME_MAX = 23            # the longest character name the game allows
MOD_SHA = os.environ.get("COST_MOD_SHA256", "").strip().lower()
_recent = {"at": 0.0, "rows": []}


def recent_rows() -> list:
    if time.time() - _recent["at"] < 60:
        return _recent["rows"]
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    rows, seen = [], set()
    for sid, payload in shares.listed():
        try:
            p = preview.decode(payload)
            s, items = preview.summary(p), [i for i in (p["char"].get("items") or []) if isinstance(i, dict)]
        except Exception:
            continue
        px, upx = (p.get("px") if isinstance(p.get("px"), list) else []), (p.get("upx") if isinstance(p.get("upx"), list) else [])
        # flasks and charms do not count: the site leaves them out of its automatic pricing run
        main = [i for i in range(len(items)) if not str(items[i].get("slot") or "").startswith(("flask", "charm"))]
        priced = sum(1 for i in main if (i < len(px) and isinstance(px[i], dict) and num(px[i].get("div"))) or (i < len(upx) and num(upx[i])))
        total = p.get("total") if num(p.get("total")) else 0
        # a whole character with (nearly) everything priced: not a single pasted item, not a run still going
        if len(main) < 6 or priced < 0.9 * len(main) or total < 0.05:
            continue
        raw = " ".join(str(p["char"].get("name") or "").split())
        # One row per character. Links of one browser already share a family (root), but the same character priced
        # in a second browser or on a testing site starts another: it showed twice, with two totals. A character's
        # name is its own in a league, so the newest row for a name wins (rows come newest first).
        who = None if s["fallback"] or not raw else (raw.lower(), s["league"])
        if who in seen:
            continue
        if who:
            seen.add(who)
        rows.append({"id": sid, "name": (s["cls"] or "A character") if s["fallback"] else raw[:NAME_MAX], "cls": s["cls"], "base": s["base_cls"],
                     "level": s["level"], "league": s["league"], "hc": s["hc"], "died": s["died"], "total": round(total, 3),
                     "conf": s["conf"] and {"word": s["conf"]["word"], "score": s["conf"]["score"]},
                     "at": int(p["at"]) if num(p.get("at")) and p["at"] <= time.time() * 1000 + 60000 else None})
        if len(rows) >= 50:
            break
    _recent.update(at=time.time(), rows=rows)
    return rows


@app.get("/v1/recent")
def recent(req: Request, resp: Response):
    limit(req, 60, 60)
    if not (RECENT_PUBLIC or DEV_ORIGIN.match(req.headers.get("origin") or "")):
        raise HTTPException(404, "Not Found")
    resp.headers["Cache-Control"] = "no-store"
    return {"rows": recent_rows()}


@app.post("/v1/recent/{sid}/hide")
def recent_hide(sid: str, req: Request):
    """The operator takes a character off the list (an offensive name, say). Its links keep working."""
    limit(req, 20, 60)
    got = req.headers.get("authorization", "")
    tok = got[7:].strip() if got.lower().startswith("bearer ") else ""
    if not MOD_SHA or not tok or not hmac.compare_digest(hashlib.sha256(tok.encode()).hexdigest(), MOD_SHA):
        raise HTTPException(404, "Not Found")
    if not shares.hide(sid):
        raise HTTPException(404, "No such character.")
    _recent["at"] = 0.0
    return {"ok": True}


SEEN: dict[str, float] = {}  # salted visitor hash + link id -> when we last counted them (memory only)


@app.post("/v1/share/{sid}/view")
def view_share(sid: str, req: Request):
    """One view per visitor per link per day; repeats return the count without adding to it."""
    limit(req, 60, 60)
    now, k = time.time(), PriceCache.who(client_ip(req), SALT) + "|" + sid
    if len(SEEN) > 100_000:
        for x in [x for x, t in SEEN.items() if t < now - 86400]:
            SEEN.pop(x, None)
    if now - SEEN.get(k, 0) < 86400:
        hit = shares.get(sid)
        if not hit:
            raise HTTPException(404, "This share link doesn't exist or has expired.")
        return {"views": hit[1]}
    views = shares.view(sid)
    if views is None:
        raise HTTPException(404, "This share link doesn't exist or has expired.")
    SEEN[k] = now
    return {"views": views}


@app.get("/v1/history")
def price_history(league: str, keys: str = "", days: int = 120, req: Request = None):
    """Daily prices for up to 60 item keys ("u:<name>|<base>" or "c:<id>"), plus each day's exchange rates."""
    limit(req, 30, 60)
    ks = [k for k in keys.split(",") if k][:60]
    if len(league) > 60 or any(len(k) > 160 for k in ks):
        raise HTTPException(400, "Bad request.")
    return Response(json.dumps(history.series(league, ks, max(1, min(days, 400))), separators=(",", ":")),
                    media_type="application/json", headers={"Cache-Control": "public, max-age=1800"})


@app.get("/v1/graveyard")
def graveyard_list(league: str, req: Request):
    limit(req, 60, 60)
    if not league.startswith("HC ") or len(league) > 60:
        raise HTTPException(400, "The Graveyard is for Hardcore leagues.")
    return Response(json.dumps(graveyard.list(league, history.latest(league, 7)), separators=(",", ":")), media_type="application/json",
                    headers={"Cache-Control": "public, max-age=60"})


@app.post("/v1/graveyard")
def graveyard_add(body: GraveIn, req: Request):
    limit(req, 20, 3600)   # updates after re-pricing count too
    try:
        p = preview.decode(body.payload)
    except Exception:
        raise HTTPException(400, "That doesn't look like a CostofExile character.")
    league = str(p.get("league") or "")
    if not league.startswith("HC ") or len(league) > 60 or not (p.get("died") or p["char"].get("diedInHC")):
        raise HTTPException(400, "Only Hardcore characters marked as dead can go in the Graveyard.")
    try:
        sid = shares.add(body.payload)
        gid, token = graveyard.add(sid, p, league, history.on_day(league), body.token)
    except PermissionError:
        raise HTTPException(409, "This character is already in the Graveyard.")
    except ValueError:
        raise HTTPException(400, "That doesn't look like a CostofExile character.")
    return {"id": gid, "share": sid, "token": token}


@app.post("/v1/graveyard/{gid}/remove", status_code=204)
def graveyard_remove(gid: str, body: GraveOut, req: Request):
    limit(req, 30, 3600)
    if not graveyard.remove(gid, body.token):
        raise HTTPException(404, "Not found, or not yours to remove.")
    return Response(status_code=204)


# --- link previews (s.costofexile.com/<id>; Traefik adds the /c prefix) -------------------------
PREVIEW_BASE = os.environ.get("COST_SHARE_BASE", "https://s.costofexile.com")
CARDS = DATA / "cards"


@app.api_route("/c/", methods=["GET", "HEAD"])
def preview_root():
    return RedirectResponse(preview.SITE, status_code=302)


@app.api_route("/c/{name}", methods=["GET", "HEAD"])  # some preview bots ask HEAD first
def preview_link(name: str, req: Request):
    limit(req, 120, 60)
    sid, png = (name[:-4], True) if name.endswith(".png") else (name, False)
    hit = shares.get(sid)
    if not hit:
        return RedirectResponse(preview.SITE, status_code=302)
    try:
        p = preview.decode(hit[0])
    except Exception:
        return RedirectResponse(f"{preview.SITE}/character.html#s={sid}", status_code=302)
    if not png:
        return HTMLResponse(preview.page(sid, p, PREVIEW_BASE, full=True, script_fwd=req.query_params.get("text") != "1"), headers={"Cache-Control": "public, max-age=3600"})
    f = CARDS / f"{sid}-v{preview.CARD_V}.png"
    if not f.exists():   # a shared character never changes, so each card is drawn once
        CARDS.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_bytes(preview.card(p))
        tmp.replace(f)
    return Response(f.read_bytes(), media_type="image/png", headers={"Cache-Control": "public, max-age=604800, immutable"})


# --- background upkeep -------------------------------------------------------------------------
async def upkeep():
    while True:
        for job in (stats.load,      # refreshes from GGG only when the file is a day old
                    prices.prune, shares.prune, feedback.prune, market.prune, market.learn,
                    history.daily):  # downloads only when today's prices aren't stored yet
            try:
                await asyncio.to_thread(job)
            except Exception as e:  # keep serving with what we have; retry next round (one failure doesn't skip the rest)
                print("upkeep:", getattr(job, "__qualname__", job), repr(e), flush=True)
        await asyncio.sleep(3600)

