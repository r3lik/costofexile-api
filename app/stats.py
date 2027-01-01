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

# Base type -> trade category ("Bombard Crossbow" -> "weapon.crossbow"), from RePoE's item classes. Searching the
# category instead of the exact base finds far more comparable rares: the mods drive a rare's price, not the base.
CATEGORIES: dict[str, str] = json.loads((Path(__file__).parent / "assets" / "categories.json").read_text())
# weapon base -> [physical damage min, max, attack time ms] (from RePoE base_items): lets us work out physical DPS
WEAPONS: dict[str, list[int]] = json.loads((Path(__file__).parent / "assets" / "weapons.json").read_text())
# armour base -> [armour, evasion, energy shield] of the plain base: which of the three it has is its armour type
DEFENCES: dict[str, list[float]] = json.loads((Path(__file__).parent / "assets" / "defences.json").read_text())
DEF_NAMES = {"ar": "armour", "ev": "evasion", "es": "energy shield"}
# the mods that change an armour piece's own defences (on armour these are local: they are part of its totals)
DEF_INC = {
    "#% increased Armour": ["ar"], "#% increased Evasion Rating": ["ev"], "#% increased Energy Shield": ["es"],
    "#% increased maximum Energy Shield": ["es"], "#% increased Armour and Evasion": ["ar", "ev"],
    "#% increased Armour and Energy Shield": ["ar", "es"], "#% increased Evasion and Energy Shield": ["ev", "es"],
    "#% increased Armour, Evasion and Energy Shield": ["ar", "ev", "es"],
}
DEF_FLAT = {"# to Armour": "ar", "# to Evasion Rating": "ev", "# to maximum Energy Shield": "es"}
DEF_MODS = set(DEF_INC) | set(DEF_FLAT)
IMP_FROM = 65       # rule "imp": implicits are required from this level requirement or character level (where maps begin)
CEIL_ROLL = 1.0     # the "as good as yours" search: every searched mod at its full roll


def armour_type(base: str) -> list[str] | None:
    """['ev'] for an evasion base, ['ar', 'es'] for an armour/energy shield one; None for anything else."""
    d = DEFENCES.get(base)
    if not d or not any(d) or not str(CATEGORIES.get(base, "")).startswith("armour."):
        return None
    return [k for k, v in zip(("ar", "ev", "es"), d) if v]
# Low-value mods: they don't move a rare's price, so they're left out of the search (shown as "not searched").
# Requiring them only narrows the search to the few items that happen to share them (a +2 melee glove with
# "life per enemy killed" in its pool found one 45 div listing). Kept when an item has almost nothing else.
FILLER = {
    "#% reduced Freeze Duration on you", "#% reduced Chill Duration on you", "#% reduced Ignite Duration on you",
    "#% reduced Shock Duration on you", "#% reduced Duration of Ignite, Shock and Chill on you",
    "#% increased Stun Recovery", "#% reduced Poison Duration on you", "#% reduced Bleeding Duration on you",
    "Gain # Life per enemy killed", "Gain # Mana per enemy killed", "#% increased Light Radius",
    "#% reduced Attribute Requirements", "# to Stun Threshold", "#% increased Stun Threshold",
    "Gain # Life per Enemy Hit with Attacks", "#% increased Stun Duration", "# to Accuracy Rating",
    "Gain Deflection Rating equal to #% of Evasion Rating",
}
# Mods that decide what an item is worth, like skill levels: always required. Boots without movement speed are
# vendor trash whatever else they roll; a 35% MS boot priced at 1c because "3 of 6 mods" matched 1324 boots
# without it.
# Spirit pays for auras, heralds and persistent buffs: a build either has the spirit it needs or doesn't work, so
# items with it sell on it (like movement speed on boots).
KEY_MODS = {"#% increased Movement Speed", "# to Spirit", "#% increased Spirit"}
TWINK_BELOW = 70   # level requirement under which searches only compare items wearable at that level


CHARM_RE = re.compile(r"(?i)^(?:fractured: |desecrated: )?(?:has |\+)?(\d+) charm slots?(?: \(global\))?$")
CHARM_STATS = {"Has # Charm Slot", "# Charm Slot (Global)"}     # the belt's implicit, and the "+1 Charm Slot" mod


def is_key(m: dict) -> bool:
    line = re.sub(r"^(?:Fractured|Desecrated):\s*", "", m["line"])   # a desecrated "+33 to Spirit" is still spirit
    return bool(LEVEL_RE.search(line)) or template(line)[0] in KEY_MODS


PDPS_MODS = {"#% increased Physical Damage", "Adds # to # Physical Damage", "#% increased Attack Speed"}


def weapon_pdps(base: str, matched: list[dict], quality: float = 0) -> float | None:
    """Physical DPS the way the trade site shows it: (base + flat) x (1 + increased%) x (1 + quality%) x attacks/second.
    Rune lines count when the caller passes them (items imported before runes were kept don't have them: errs low)."""
    w = WEAPONS.get(base)
    if not w:
        return None
    lo, hi, t = w
    inc = ias = 0.0
    for m in matched:
        text = template(m["line"])[0]
        if text == "Adds # to # Physical Damage" and len(m["nums"]) == 2:
            lo, hi = lo + m["nums"][0], hi + m["nums"][1]
        elif text == "#% increased Physical Damage":
            inc += m["value"] or 0
        elif text == "#% increased Attack Speed":
            ias += m["value"] or 0
    # Quality multiplies (it doesn't add to "% increased"): a 388% + 36% rune + 20% quality cannon lists 333-773 from a
    # 53-123 base = 53 x 5.24 x 1.2. Adding quality to the increase put our figure up to 15% under the trade site's.
    mult = (1 + inc / 100) * (1 + (quality or 0) / 100)
    return round((lo + hi) / 2 * mult * (1000 / t) * (1 + ias / 100), 1)

# Mods that the trade site sums into "pseudo" totals. Searching the total (e.g. 70% elemental resistance in any
# split) matches what players care about and finds listings whose resistances are split differently.
F, C, L, X = "fire", "cold", "lightning", "chaos"
PSEUDO_PARTS = {
    "#% to Fire Resistance": [F], "#% to Cold Resistance": [C], "#% to Lightning Resistance": [L],
    "#% to all Elemental Resistances": [F, C, L],
    "#% to Fire and Cold Resistances": [F, C], "#% to Fire and Lightning Resistances": [F, L],
    "#% to Cold and Lightning Resistances": [C, L],
    "#% to Chaos Resistance": [X], "#% to Fire and Chaos Resistances": [F, X],
    "#% to Cold and Chaos Resistances": [C, X], "#% to Lightning and Chaos Resistances": [L, X],
    "# to maximum Life": ["life"], "# to maximum Mana": ["mana"],
    "# to Strength": ["str"], "# to Dexterity": ["dex"], "# to Intelligence": ["int"],
    "# to all Attributes": ["str", "dex", "int"], "# to Strength and Dexterity": ["str", "dex"],
    "# to Strength and Intelligence": ["str", "int"], "# to Dexterity and Intelligence": ["dex", "int"],
}
# total -> (trade pseudo id, text shown to the player)
PSEUDO = {
    "ele": ("pseudo.pseudo_total_elemental_resistance", "#% total Elemental Resistance"),
    X: ("pseudo.pseudo_total_chaos_resistance", "#% total Chaos Resistance"),
    "life": ("pseudo.pseudo_total_life", "# total maximum Life"),
    "mana": ("pseudo.pseudo_total_mana", "# total maximum Mana"),
    "str": ("pseudo.pseudo_total_strength", "# total Strength"),
    "dex": ("pseudo.pseudo_total_dexterity", "# total Dexterity"),
    "int": ("pseudo.pseudo_total_intelligence", "# total Intelligence"),
    "all": ("pseudo.pseudo_total_all_attributes", "# total to all Attributes"),
}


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
        # A few stat texts keep a "+" before the number in mid-sentence ("Mark Skills have +# to Limit"), which a
        # mod line's template never has: such mods matched nothing (a bow's implicit could not be searched).
        for texts in idx.values():
            for text, ids in list(texts.items()):
                if "+#" in text:
                    for i in ids:
                        if i not in texts.setdefault(text.replace("+#", "#"), []):
                            texts[text.replace("+#", "#")].append(i)
        self.by_kind = idx
        # Armour and weapons carry LOCAL versions of some mods (they change the item's own evasion, armour, attack
        # speed...). The trade site lists those as separate stats, "#% increased Evasion Rating (Local)". Item text
        # never says "(Local)", so an evasion helmet's mod was searched as the global stat that only jewellery has:
        # that filter matched nothing and silently used up the search's one allowed miss.
        local: dict[str, dict[str, list[str]]] = {}
        for kind, texts in idx.items():
            for text, ids in texts.items():
                if text.endswith(" (Local)"):
                    local.setdefault(kind, {})[text[:-8]] = ids
        self.local = local
        # Some stat texts contain fixed numbers ("... against Enemies within 2m"). A mod line's numbers all turn into
        # "#", so those texts never matched. Index them a second time with their fixed numbers as "#" too, and
        # remember which "#" are the mod's own values (True) and which were fixed (False).
        lit: dict[str, dict[str, tuple[list[str], list[bool]]]] = {}
        for kind, texts in idx.items():
            for text, ids in texts.items():
                if not re.search(r"\d", text):
                    continue
                mask = [t == "#" for t in re.findall(r"#|[+-]?\d+(?:\.\d+)?", text)]
                lit.setdefault(kind, {})[template(text)[0]] = (ids, mask)
        self.lit = lit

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
            hit = getattr(self, "lit", {}).get(k, {}).get(text)
            if hit and len(hit[1]) == len(nums):
                own = [n for n, var in zip(nums, hit[1]) if var]
                return {"line": line, "ids": hit[0], "kind": k, "value": sum(own) / len(own) if own else None, "nums": own}
        return None


def min_value(m: dict, roll: float) -> float | int:
    """Lowest roll to search for. Skill levels are whole numbers and +2 vs +3 is a different item, so they're
    searched as-is (this level or higher). Other whole-number mods round down to a whole number; decimal mods
    (e.g. 0.25 charges per second) keep two decimals."""
    v = m["value"]
    if LEVEL_RE.search(m["line"]) or template(m["line"])[0] in KEY_MODS:
        return int(round(v)) if float(v).is_integer() else v   # key mods: this value or higher (35% MS != 30%)
    if all(float(n).is_integer() for n in m.get("nums", [v])):
        return max(1, math.floor(v * roll)) if v >= 1 else math.floor(v * roll)
    return round(v * roll, 2)


KEY_SPAN = 1.15   # key mods are compared within about one tier of their own roll


def key_max(m: dict) -> float | int | None:
    """Highest roll a comparable may have on a KEY mod. Twink boots with 25% movement speed were priced at
    19 div because every boots listing with 25% or more that also had life and resistance had 35%: those sell
    for 5-50 div, while the near-twin with 25% asked 1 div. A clearly better key roll is a different item, so
    skill levels match exactly (+2 is not +3) and other key mods stay within ~15% (25% MS: 25-28, not 30/35)."""
    v = m.get("value")
    if not v:
        return None
    if LEVEL_RE.search(m["line"]):
        return int(round(v))
    top = v * KEY_SPAN
    return math.floor(top) if all(float(x).is_integer() for x in m.get("nums", [v])) else round(top, 2)


# Search changes being tried out. A name listed here is switched on only for requests from the testing sites
# (beta. and dev.costofexile.com, see main.py); costofexile.com keeps the proven search until the change is
# promoted by deleting its `if "name" in trying` and its entry here. A price is kept apart from the live ones
# (under key_trial, see main.py) only when a trial decided it: an item the trial left alone is priced by the same
# search as on the live site, and its price is shared with it.
#   name -> what it changes (shown on /v1/experiments)
# Trials that have been promoted: they apply on every site, costofexile.com included. (All six, 2026-12-27, on the
# owner's say after comparing a character on both sites.) A new trial is added to EXPERIMENTS only and reaches the
# testing sites alone until its name is added here.
PROMOTED: frozenset = frozenset({"tight", "widen", "jewel", "fair", "keep", "defs", "agree", "chaos", "charms", "life", "imp"})   # chaos: 2026-12-31, on the owner's say; agree: 2026-12-27, after 34 test pricings
EXPERIMENTS: dict[str, str] = {
    "tight": "When the main search matches hundreds of listings, price from a tighter one instead: every searched "
             "mod required, at 90% of its roll or better. In a deep market the main search (may miss one mod, 80% "
             "of each roll) matches thousands of items and the cheapest of thousands is always floor junk: 9 of 10 "
             "sampled listings asking 5 ex to 1.3 div were priced at 1 ex.",
    "widen": "When the main search matches fewer than 8 listings, try one that may miss ONE more mod (key mods "
             "stay required) and use it when it finds 3 to 300. Items with 4+ searched mods, not jewels. The first "
             "version fell back to the half-the-mods search and priced a jewel at 2 c; one step keeps the "
             "comparables alike.",
    "jewel": "Jewels: the main search requires every mod, the wider one may miss one, and there is no widest "
             "search. A jewel is its exact combination of mods: one with 3 of 4 asked 1, 6 and 9 div while the "
             "123 that shared 2 of 4 started at 2 c.",
    "fair": "The price is the cheapest listing unless that is under half the median of the listings read; then it "
            "is the median. Three listings at 1, 6 and 9 div were priced 1 div, which the owner called a steal.",
    "agree": "When the cheapest listing is a lone lowball, the price is the first one a second listing agrees with "
             "(within 1.5x), never above the median. The median alone overshot: matches at 1, 2, 2, 6, 7 and 9 div "
             "were priced 6.5 with two near-identical items on sale at 2.",
    "defs": "Armour is searched by how much armour, evasion or energy shield it has (85% of the item's or more, as the "
            "trade site lists it at 20% quality), the way weapons are searched by physical DPS; its defence mods drop "
            "out of the mod filters. Before, only the armour type was asked for, so a 1500 energy shield coat was "
            "compared with 300 energy shield ones that shared its other mods.",
    "chaos": "An item with chaos resistance is only compared with items that have it: the total is required in every "
             "search (at the usual 80% of the roll, no upper limit), where it used to be one of the mods a listing "
             "could miss. A belt with 22% chaos resistance was priced from belts without any.",
    "life": "An item with maximum life is only compared with items that have life: the total is required in every "
            "search (at the usual 80% of the roll, no upper limit), where it used to be one of the mods a listing "
            "could miss.",
    "imp": "An endgame item's implicits (level requirement or character level 65+) are required in every search (at the usual 80% of the roll, no upper limit), so it is "
           "compared with bases that share them. A base wanted for its implicit was priced from every base in its "
           "category. Weapons and armour; not rings, amulets or belts, whose stats matter more than their base.",
    "charms": "A belt with 2 or more charm slots is only compared with belts that have at least as many, in every "
              "search: the implicit and any '+1 Charm Slot' mod are added up. Charm slots make or break a belt, and "
              "they were not searched at all.",
    "keep": "A flask or charm that anyone priced in the last 7 days keeps that price instead of being searched again "
            "(other items: 1 day). They were 5 of 14 searches on a character and 14 c of its 32 div, and the "
            "trade site's search limit made that character take 2 min 41 s.",
}
TIGHT_ROLL = 0.9     # the tight search: each mod at 90% of its roll or better...
MID_BELOW = 8        # the tight search found fewer than this: try the middle one (every mod, at the main search's rolls)
TIGHT_FROM = 300     # ...used when the main search matched at least this many listings
TIGHT_DPS = 0.93     # weapons: 93% of the physical DPS
WIDEN_BELOW = 8      # trial "widen": the wider search is tried when the main one matched fewer than this...
WIDEN_MAX = 300      # ...and used when it matched 3 to this many (more is a deep market of half-alike items)


def own_defences(item: dict, trade: bool = False) -> dict | None:
    """An armour piece's own armour / evasion / energy shield from its base, mods, runes and quality: the figures
    the game shows, or (trade=True) the trade site's, which lists everything at 20% quality or better. None for
    anything that isn't armour."""
    kind = armour_type(item["base"])
    if not kind:
        return None
    from .upgrades import TRADE_Q, item_stats, own_lines      # (upgrades imports this module)
    q = item.get("quality") or 0
    s = item_stats(item["base"], own_lines(item), max(q, TRADE_Q) if trade else q, runes=item.get("rmods") or [])
    return {d: int(s[d]) for d in kind if s[d] > 0} or None


def build_query(item: dict, index: StatIndex, roll: float = 0.8, max_mods: int = 6, market=None, league: str | None = None,
                trying: frozenset = frozenset()) -> dict:
    """Search for items like this one: same item category, its best mods at >= 80% of its rolls.

    Resistances, life, mana and attributes are searched as the trade site's pseudo totals (all sources summed),
    the rest as their own stat. Returns a main query (all but one filter when there are 4+) and a loose one (about
    half), because a perfect match often has zero listings. The caller tries main first, then loose.
    """
    matched, unmatched = [], []
    for line in item.get("mods", []):
        m = index.match(line)
        if m and m["kind"] in ("fractured", "desecrated"):
            # a fractured/desecrated mod is the same stat on other listings as a normal one: accept either
            explicit = index.by_kind.get("explicit", {}).get(template(m["line"])[0]) or index.lit.get("explicit", {}).get(template(m["line"])[0], ([],))[0]
            m = {**m, "ids": [i for i in m["ids"] + explicit if i]}
        if m and str(CATEGORIES.get(item["base"], "")).startswith(("armour.", "weapon.")):
            loc = getattr(index, "local", {})
            ids = [i for k in dict.fromkeys([m["kind"], "explicit"]) for i in loc.get(k, {}).get(template(m["line"])[0], [])]
            if ids:                    # armour and weapons: the item's own (local) version of the stat
                m = {**m, "ids": list(dict.fromkeys(ids))}
        (matched if m else unmatched).append(m or line)
    # The same stat twice (a fractured "37% increased Evasion Rating" plus a normal 54%) is ONE stat on other
    # listings (91%); searching both as separate filters let any evasion helmet count twice in the count group.
    merged: dict[str, dict] = {}
    for m in list(matched):
        t, nums = template(m["line"])
        if t in merged and len(nums) == 1 and m["value"]:
            o = merged[t]
            v = o["value"] + m["value"]
            vs = int(v) if float(v).is_integer() else round(v, 2)
            o.update(value=v, nums=[v], ids=list(dict.fromkeys(o["ids"] + m["ids"])),
                     line=t.replace("#", str(vs), 1))
            matched.remove(m)
        elif len(nums) == 1:
            merged[t] = m
    # Trial "charms" (see EXPERIMENTS): a belt's charm slots, from its implicit ("Has 2 Charm Slots") and a
    # "+1 Charm Slot" mod, required as a total in every search. From 2 up: every belt has one.
    charm = None
    if "charms" in trying and CATEGORIES.get(item["base"]) == "accessory.belt":
        own = [m for m in matched if CHARM_RE.match(m["line"])]
        loose_ = [l for l in unmatched if CHARM_RE.match(str(l))]
        slots = sum(int(CHARM_RE.match(str(l)).group(1)) for l in [l for l in item.get("imp") or [] if CHARM_RE.match(str(l))] + [m["line"] for m in own] + loose_)
        ids = [i for k, by in index.by_kind.items() if k != "pseudo" for t, v in by.items() if t in CHARM_STATS for i in v]
        if slots >= 2 and ids:
            matched = [m for m in matched if m not in own]
            unmatched = [l for l in unmatched if l not in loose_]
            charm = {"slots": slots, "group": {"type": "weight", "value": {"min": slots},
                                               "filters": [{"id": i, "value": {"weight": 1}, "disabled": False} for i in dict.fromkeys(ids)]}}
    # Weapons: their value is mostly damage, which depends on the base AND the damage mods. Searching physical DPS
    # (the trade site's own filter) covers both, so a top-tier base isn't compared with a cheap one, and the damage
    # mods drop out of the mod filters.
    # socketed runes raise a weapon's damage too ("36% increased Physical Damage"): counted in its DPS, never searched as mods
    runes = [{"line": str(l), "nums": template(str(l))[1], "value": (template(str(l))[1] or [0])[0]} for l in item.get("rmods") or []]
    pdps = weapon_pdps(item["base"], matched + runes, item.get("quality") or 0) if str(CATEGORIES.get(item["base"], "")).startswith("weapon.") else None
    if pdps and pdps >= 60:
        matched = [m for m in matched if template(m["line"])[0] not in PDPS_MODS]
    else:
        pdps = None
    # Armour: its value is partly its armour / evasion / energy shield, which depends on the base AND the defence
    # mods (a 1500 ES coat and a 300 ES one can share every other mod). own = the figures the game shows (its own
    # quality), for the page. Trial "defs" (see EXPERIMENTS): the search asks for the totals, the way weapons are
    # searched by DPS, and the defence mods drop out of the mod filters. The trade site compares at 20% quality.
    kind = armour_type(item["base"])
    own = defs = None
    if kind:
        own = own_defences(item)
        if "defs" in trying:
            defs = own_defences(item, trade=True)
    if defs:
        matched = [m for m in matched if template(m["line"])[0] not in DEF_MODS]
    totals: dict[str, float] = {}
    attrs: dict[str, float] = {}           # strength/dexterity/intelligence from their own (or two-attribute) mods
    every = 0.0                            # "+# to all Attributes"
    rest = []
    for m in matched:
        text = template(m["line"])[0]
        parts = PSEUDO_PARTS.get(text)
        if not (parts and m["value"]):
            rest.append(m)
        elif text == "# to all Attributes":
            every += m["value"]
        else:
            for part in parts:
                if part in ("str", "dex", "int"):
                    attrs[part] = attrs.get(part, 0) + m["value"]
                else:
                    key = "ele" if part in (F, C, L) else part
                    totals[key] = totals.get(key, 0) + m["value"]
    # all-attributes counts toward each attribute the item already has; on its own it's searched as itself
    for a, v in attrs.items():
        totals[a] = v + every
    if every and not attrs:
        totals["all"] = every

    def pm(k: str, v: float) -> dict:
        n = int(v) if float(v).is_integer() else round(v, 2)
        return {"line": "+" + PSEUDO[k][1].replace("#", str(n), 1), "ids": [PSEUDO[k][0]], "value": v, "nums": [v],
                "kind": "pseudo"}
    # most valuable first; the trade site query keeps up to max_mods filters
    first = [pm(k, totals[k]) for k in ("ele", "life", X) if k in totals]
    later = [pm(k, totals[k]) for k in ("mana", "str", "dex", "int", "all") if k in totals]
    # What the market taught us (app/market.py): per item category, which mods move the price. Used once a mod
    # has been seen in enough searches; until then the hand-made FILLER / KEY_MODS lists decide.
    cat_ = CATEGORIES.get(item["base"])
    learned = (lambda m: market.verdict(league, cat_, template(m["line"])[0])) if market else (lambda m: None)
    lift = (lambda m: market.lift(league, cat_, template(m["line"])[0]) or 0) if market else (lambda m: 0)
    hand_key = lambda m: is_key(m)
    # What players wear (app/market.py demand): a mod far more common on worn gear than on gear for sale is one
    # they look for, so it is searched even if the hand-made list calls it filler, and it goes ahead of the
    # others; one they mostly get rid of goes last, where the 6-filter cap and the wider searches drop it first.
    wants = (lambda m: market.demand(league, cat_, template(m["line"])[0])) if market else (lambda m: None)
    filler = [m for m in rest if not hand_key(m) and wants(m) != "wanted" and (template(m["line"])[0] in FILLER or learned(m) == "filler")]
    rest = [m for m in rest if m not in filler]
    # strongest mods first (stable: unknown ones keep their order)
    rest.sort(key=lambda m: (-lift(m), {"wanted": 0, None: 1, "unwanted": 2}[wants(m)]))
    keys = [m for m in rest if hand_key(m) or learned(m) == "key"]
    rest = keys + [m for m in rest if m not in keys]   # key mods first, so the 6-filter cap never drops them
    # Trial "chaos" (see EXPERIMENTS): the chaos-resistance total is required like a key mod, but with no upper
    # limit: more chaos resistance is the same kind of item, where 35% movement speed is not 25%.
    must = [m for m in first if m["ids"] == [PSEUDO[X][0]]] if "chaos" in trying else []
    # Trial "life" (see EXPERIMENTS): the same for maximum life. An item with life is only compared with items
    # that have life; it was one of the mods a listing could miss.
    must_life = [m for m in first if m["ids"] == [PSEUDO["life"][0]]] if "life" in trying else []
    must = must + must_life
    keys = keys + must
    core = first + rest + later
    if keys:
        core = keys + [m for m in core if m not in keys]
    skipped = filler if len(core) >= 3 else []   # an item with almost nothing else keeps its filler mods
    picked = (core + ([] if skipped else filler))[:max_mods]
    val = lambda m: {"value": {"min": min_value(m, roll)}} if m["value"] else {}
    # "disabled": False matches what the trade site itself writes into shared search links
    # Skill-level mods ("+4 to Level of all Projectile Skills") make or break an item's price: always required.
    # The others go in one group where a listing may miss one (main search) or about half (wider search).
    # A fractured/desecrated mod lists both its ids in that group (other listings carry it as a normal mod).
    need = [m for m in picked if m in keys]
    opt = [m for m in picked if m not in need]
    one = lambda m: [{"id": i, **val(m), "disabled": False} for i in m["ids"]]
    # key mods: this roll up to about one tier above it (see key_max); the "as good as yours" search keeps no cap
    top_of = lambda m: None if m in must else key_max(m)
    capped = lambda m: [{**f, "value": {**f["value"], "max": top_of(m)}} if "value" in f and top_of(m) is not None else f for f in one(m)]
    req = []
    for m in need:
        req.append({"type": "and", "filters": capped(m)} if len(m["ids"]) == 1 else {"type": "count", "value": {"min": 1}, "filters": capped(m)})
    if charm:
        req.append(charm["group"])
    pool = [f for m in opt for f in one(m)]
    n = len(opt)
    cat = CATEGORIES.get(item["base"])
    tf = {"rarity": {"option": "nonunique"}}
    if cat:
        tf["category"] = {"option": cat}
    base = {
        "status": {"option": "available"},  # instant buyout AND in-person (whisper) listings, as the player asked
        "filters": {"type_filters": {"filters": tf}},
    }
    if not cat:                              # unknown base (e.g. a new league's): fall back to the exact base type
        base["type"] = item["base"]
    # Armour type: an evasion helmet is compared with evasion helmets. Of the ten cheapest comparables for evasion
    # helmets and coats, only one or two were evasion: the rest were energy shield and armour pieces that happened
    # to share life and resistances, which other builds buy and which sell for less or more for their own reasons.
    typed = {d: ({"min": 1} if d in kind else {"max": 0}) for d in ("ar", "ev", "es")} if kind else None
    if typed:
        base["filters"]["equipment_filters"] = {"filters": typed}

    def eqf(share: float):
        """The trade site's own item figures to ask for: a weapon's physical DPS, or (trial "defs") an armour
        piece's defences, at this share of the item's. None: nothing beyond the armour type."""
        if pdps:
            return {"pdps": {"min": math.floor(pdps * share)}}
        if defs:
            return {**typed, **{d: {"min": max(1, math.floor(x * share))} for d, x in defs.items()}}
        return None
    # No level-requirement cap. Low-level gear used to be compared only with items wearable at its level ("twink"
    # pricing), which left 0 to 5 comparables on a levelling character: boots bought for a few chaos priced at 19
    # div, a helmet with no price at all. Without the cap the same items matched 9 to 150 listings (promoted from
    # the "nolvl" trial, 2026-12-26). Upgrades still caps the level: that is what the character can wear.
    req_max = None
    if req_max:
        base["filters"]["req_filters"] = {"filters": {"lvl": {"max": req_max}}}

    def search(miss_ok: int, share: float) -> dict:
        stats = list(req)
        if n:
            stats.append({"type": "count", "value": {"min": max(1, n - miss_ok)}, "filters": pool})
        filt = {**base["filters"]}
        if eqf(share):
            filt["equipment_filters"] = {"filters": eqf(share)}
        return {"query": {**base, "filters": filt, "stats": stats}, "sort": {"price": "asc"}}
    # Main search: may miss one of the other mods when there are 3 or more (rare items with every mod at 80%+ of
    # yours are rare too, and the trade site limits how many searches a player may run). Weapons: 85% of the DPS.
    strict = search(1 if n >= 3 else 0, 0.85)
    # "As good as yours": every searched mod required at its full roll (weapons: the full DPS). The cheapest of
    # those is what a buyer would pay for an item at least this good: the top of the item's price range, where
    # the main search's cheapest listing is the bottom. Often nothing matches: then nothing as good is for sale.
    cval = lambda m: {"value": {"min": min_value(m, CEIL_ROLL)}} if m["value"] else {}
    cstats = [{"type": "and", "filters": [{"id": m["ids"][0], **cval(m), "disabled": False}]} if len(m["ids"]) == 1
              else {"type": "count", "value": {"min": 1}, "filters": [{"id": i, **cval(m), "disabled": False} for i in m["ids"]]} for m in picked]
    cfilt = {**base["filters"]}
    if eqf(1.0):
        cfilt["equipment_filters"] = {"filters": eqf(1.0)}
    if charm:
        cstats.append(charm["group"])
    ceil = {"query": {**base, "filters": cfilt, "stats": cstats}, "sort": {"price": "asc"}} if picked or pdps or defs or charm else None
    # Trial "tight" (see EXPERIMENTS): between the main search and "as good as yours". Key mods keep their cap.
    tight = None
    if "tight" in trying and (picked or pdps or defs):
        def tval(m):
            if not m["value"]:
                return {}
            v = {"min": min_value(m, TIGHT_ROLL)}
            if m in need and top_of(m) is not None:
                v["max"] = top_of(m)
            return {"value": v}
        tstats = [{"type": "and", "filters": [{"id": m["ids"][0], **tval(m), "disabled": False}]} if len(m["ids"]) == 1
                  else {"type": "count", "value": {"min": 1}, "filters": [{"id": i, **tval(m), "disabled": False} for i in m["ids"]]} for m in picked]
        if charm:
            tstats.append(charm["group"])
        tfilt = {**base["filters"]}
        if eqf(TIGHT_DPS):
            tfilt["equipment_filters"] = {"filters": eqf(TIGHT_DPS)}
        tight = {"query": {**base, "filters": tfilt, "stats": tstats}, "sort": {"price": "asc"}}
    # The step between the main search and the tight one: every searched mod required, at the main search's rolls.
    # The tight search alone was all or nothing: a ring whose main search matched 361 listings matched 3 tight ones,
    # asking 3, 15 and 30 div, and was priced 15 div. The helper (1.0.6+) tries this when the tight search finds
    # fewer than MID_BELOW. None when the main search already requires every mod.
    mid = search(0, 0.85) if tight and n >= 3 else None
    # Wider search when the main one finds fewer than 3: the two strongest mods ("anchors", e.g. life and total
    # resistance on armour) are required and any one of the rest. "About half of the mods" let 748 helmets with
    # two evasion rolls and mana match a 91% res / 120 life helmet, all priced at 1c. Weapons: 75% of the DPS.
    anchors, others = opt[:2], opt[2:]

    def anchored(share: float, extra, ease: float = 1.0) -> dict:
        stats = list(req)
        for m in anchors:
            f = one(m)
            if ease != 1.0:     # widest search: the anchors themselves a bit lower
                f = [{**x, "value": {"min": (math.floor(x["value"]["min"] * ease) if float(x["value"]["min"]).is_integer() else round(x["value"]["min"] * ease, 2))}} if "value" in x else x for x in f]
            stats.append({"type": "and", "filters": f} if len(f) == 1 else {"type": "count", "value": {"min": 1}, "filters": f})
        if extra:
            stats.append(extra)
        filt = {**base["filters"]}
        if eqf(share):
            filt["equipment_filters"] = {"filters": eqf(share)}
        return {"query": {**base, "filters": filt, "stats": stats}, "sort": {"price": "asc"}}
    # 5+ mods: both anchors + any one other; 4: just the anchors; 3 or fewer: about half (the main search is
    # already "2 of 3", so the helper skips an identical wider search).
    if n >= 5:
        loose = anchored(0.75, {"type": "count", "value": {"min": 1}, "filters": [f for m in others for f in one(m)]})
    elif n == 4:
        loose = anchored(0.75, None)
    else:
        loose = search(n - max(1, -(-n // 2)), 0.75)
    # Widest search, when the wider one still finds fewer than 3: what makes the item valuable and little else.
    # With a skill-level mod: that mod plus any ONE of the two strongest other mods; otherwise 2 of the 3
    # strongest. A lone ask (one 45 div listing) is a seller's hope, not a price.
    # With a key mod: the key plus any ONE of the two anchors; otherwise both anchors and nothing else.
    widest = None
    top = [f for m in anchors for f in one(m)]
    if need:
        stats = list(req) + ([{"type": "count", "value": {"min": 1}, "filters": top}] if top else [])
        filt = {**base["filters"]}
        if eqf(0.7):
            filt["equipment_filters"] = {"filters": eqf(0.7)}
        widest = {"query": {**base, "filters": filt, "stats": stats}, "sort": {"price": "asc"}}
    elif n >= 5:
        widest = anchored(0.7, None)
    elif n == 4:
        widest = anchored(0.7, None, ease=0.85)
    # Trial "widen" (see EXPERIMENTS): the wider search is one step looser than the main one, not half the mods.
    wide_step = "widen" in trying and cat != "jewel" and n >= 4
    if wide_step:
        loose = search(2, 0.75)
    # Trial "jewel" (see EXPERIMENTS): all mods, then all but one, then nothing wider.
    jewel_all = "jewel" in trying and cat == "jewel" and n >= 2
    if jewel_all:
        loose, strict, widest = search(1 if n >= 3 else 0, 0.75), search(0, 0.85), None
    # what the item page lists under "Trade search"
    shown = [{"text": m["line"], "min": min_value(m, roll) if m["value"] else None, "pseudo": m.get("kind") == "pseudo",
              "level": bool(LEVEL_RE.search(m["line"])), "key": m in keys, "lift": lift(m) or None,
              **({"max": top_of(m)} if m in need and top_of(m) is not None else {})} for m in picked]
    shown += [{"text": m["line"], "min": None, "pseudo": False, "level": False, "skip": True} for m in skipped]
    if pdps:
        shown.insert(0, {"text": f"{pdps:g} physical DPS", "min": math.floor(pdps * 0.85), "pseudo": False, "level": False, "pdps": True})
    keyed = picked + ([{"ids": ["pdps"], "value": pdps, "line": "pdps"}] if pdps else [])   # the price-sharing key includes DPS
    if kind:      # ... and the armour type, so an evasion helmet's price isn't shared with an energy shield one's
        keyed.append({"ids": ["type-" + "-".join(kind)], "value": None, "line": "type"})
        shown.insert(0, {"text": "Armour type: " + " and ".join(DEF_NAMES[d] for d in kind) + " only", "min": None, "pseudo": False, "level": False, "type": True})
    for d, x in (defs or {}).items():     # ... and (trial "defs") how much of each defence it has
        keyed.append({"ids": ["def-" + d], "value": x, "line": d})
        shown.insert(1, {"text": f"{x} {DEF_NAMES[d]} (at 20% quality)", "min": math.floor(x * 0.85), "pseudo": False, "level": False, "def": True})
    if req_max:   # ... and the level cap (5-level steps), so twink prices aren't shared with endgame ones
        keyed.append({"ids": ["req"], "value": req_max // 5 * 5, "line": "req"})
        shown.insert(0, {"text": f"Level requirement {req_max} or lower", "min": None, "pseudo": False, "level": False, "req": True})
    if charm:         # ... and its charm slots
        keyed.append({"ids": ["charm-slots"], "value": charm["slots"], "line": "charm slots"})
        shown.insert(0, {"text": f"{charm['slots']} Charm Slots or more", "min": charm["slots"], "pseudo": False, "level": False, "key": True, "charms": True})
    if [m for m in must if m not in must_life]:          # a different search: its prices get their own key
        keyed.append({"ids": ["need-chaos"], "value": None, "line": "chaos required"})
    if must_life:
        keyed.append({"ids": ["need-life"], "value": None, "line": "life required"})
    if jewel_all:     # a different search: its prices get their own key
        keyed.append({"ids": ["all-mods"], "value": None, "line": "all mods"})
    # Rule "imp" (see EXPERIMENTS): the item's implicits are required in every search, at the usual share of the
    # roll and with no upper limit. A base is often wanted for its implicit (a player's greatsword was priced at
    # half of what that base sells for, from other two-handed swords). Weapons and armour only; a line the trade site doesn't list as an implicit (a corruption's
    # enchantment) is left out.
    # Endgame items only (the owner's rule): the item needs level IMP_FROM or more, or its wearer has reached it.
    # While levelling a base's implicit matters little and same-implicit listings are few.
    endgame = max(item.get("req") or 0, item.get("clvl") or 0) >= IMP_FROM
    # Not rings, amulets or belts (the owner's rule): their base matters little next to their stats.
    if "imp" in trying and endgame and str(cat or "").startswith(("weapon.", "armour.")):
        imps = []
        for raw in (item.get("imp") or [])[:6]:
            s = str(raw).strip()
            if CHARM_RE.match(s):
                continue
            t, nums = template(s)
            ids, v = index.by_kind.get("implicit", {}).get(t), nums[0] if len(nums) == 1 else None
            if not ids:
                ids, v = (index.lit.get("implicit", {}).get(t) or ([],))[0], None
            if ids and not any(x["ids"] == list(ids) for x in imps):
                imps.append({"ids": list(ids), "value": v, "nums": nums, "line": s})
        def imp_groups(share):
            val = lambda m: {"value": {"min": min_value(m, share)}} if m["value"] else {}
            return [{"type": "and", "filters": [{"id": m["ids"][0], **val(m), "disabled": False}]} if len(m["ids"]) == 1
                    else {"type": "count", "value": {"min": 1}, "filters": [{"id": i, **val(m), "disabled": False} for i in m["ids"]]} for m in imps]
        if imps:
            add = lambda q, share: q and {**q, "query": {**q["query"], "stats": list(q["query"]["stats"]) + imp_groups(share)}}
            strict, loose, widest, mid = add(strict, roll), add(loose, roll), add(widest, roll), add(mid, roll)
            tight, ceil = add(tight, TIGHT_ROLL), add(ceil, CEIL_ROLL)
            for m in imps:
                keyed.append({"ids": ["imp-" + m["ids"][0]], "value": m["value"], "line": m["line"]})
                shown.insert(0, {"text": "Implicit: " + m["line"], "min": min_value(m, roll) if m["value"] else None, "pseudo": False, "level": False, "key": True, "imp": True})
    return {"strict": strict, "loose": loose, "widest": widest, "ceil": ceil, "tight": tight, "mid": mid, "widen": wide_step, "own": own, "matched": keyed, "unmatched": unmatched,
            "category": cat, "filters": shown}
