"""Upgrades: trade searches for the best items within a budget that beat an equipped item at one goal (life,
resistances, a defence, weapon physical DPS, movement speed), and scoring of the listings those searches return.

The search asks for the STRONGEST items under the price cap (sorted by the goal, highest first), of the same armour
type as the equipped one. Sorting by price instead returned the ten cheapest of 10 000 matches: 1 ex leftovers that
passed the bar on life but were a different armour type (an evasion helmet "upgraded" to a pure energy shield tiara).

The player's helper runs the search with their own login; this module only builds it and scores what comes back.
Numbers are for the ITEM (what it adds), not the whole character: whole-character damage needs Path of Building.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .stats import CATEGORIES, DEF_FLAT, DEF_INC, DEFENCES, LEVEL_RE, PSEUDO_PARTS, template, weapon_pdps

RES_PARTS = {k: v for k, v in PSEUDO_PARTS.items() if "Resistance" in k}

# "+# to Spirit" in every form an item can carry it (global and local ids; normal, implicit, fractured, desecrated,
# rune, crafted): one "count at least 1" group matches whichever the listing has
SPIRIT_IDS = [f"{k}.stat_{n}" for k in ("explicit", "implicit", "fractured", "desecrated", "rune", "crafted") for n in ("3981240776", "2704225257")]

GOALS = {   # goal -> (label, unit, smallest gain worth showing, trade filter)
    "spirit": ("Spirit", "spirit", 5, ("spirit", None)),
    # Life + resistances + energy shield from mods, one point each: an item that gives more of the three together
    # than the equipped one (the trade site's "weighted sum" filter searches exactly this)
    "all": ("Life + Res + ES", "points", 10, ("weight", None)),
    "life": ("Life", "life", 20, ("stat", "pseudo.pseudo_total_life")),
    "res": ("Resistances", "% res", 10, ("stat", "pseudo.pseudo_total_resistance")),
    "es": ("Energy Shield", "ES", 20, ("equip", "es")),
    "ar": ("Armour", "armour", 50, ("equip", "ar")),
    "ev": ("Evasion", "evasion", 50, ("equip", "ev")),
    "dps": ("Weapon physical DPS", "pDPS", 10, ("equip", "pdps")),
    "ms": ("Movement speed", "% speed", 5, ("stat", "pseudo.pseudo_increased_movement_speed")),
}
INC, FLAT = DEF_INC, DEF_FLAT
# "Bonded:" rune lines only work for one ascendancy: never counted
BONDED = re.compile(r"^Bonded:", re.I)
KEEP_LIFE = 0.5     # an upgrade for anything but life keeps at least this share of the life the equipped item has
KEEP_DEF = 0.7      # an upgrade for life/resistances keeps at least this share of each defence the equipped item has
TRADE_Q = 20        # the trade site lists armour/evasion/ES and DPS at 20% quality: compare the equipped item the same way
PREFIX = re.compile(r"^(?:Fractured|Desecrated|Crafted|Enchanted|Implicit):\s*", re.I)
# Trade listings write mods with tags: "+30% to [Resistances|Fire Resistance]", "[EnergyShield|Energy Shield]",
# "[Life]". Strip them to the plain text the game shows, or no mod would match.
TAG2, TAG1 = re.compile(r"\[[^\]|]*\|([^\]]*)\]"), re.compile(r"\[([^\]|]*)\]")


def plain(line) -> str:
    if isinstance(line, dict):      # trade2 mod object {description, hash, mods}: its text is the description
        line = line.get("description") or ""
    return TAG1.sub(r"\1", TAG2.sub(r"\1", str(line)))


def item_stats(base: str, lines: list[str], quality: float = 0, ext: dict | None = None, runes: list | None = None) -> dict:
    """What one item gives: life, total resistances (chaos included; 'all elemental' counts three times),
    armour/evasion/ES, movement speed, physical DPS. ext = the trade site's own numbers for a listing (exact).
    runes = socketed rune lines: they only count toward armour/evasion/ES and weapon DPS (the trade site's figures
    include them). Life and resistance from runes is never counted on either side: a rune is worth +75 life or +18%
    resistance per socket and the buyer sockets their own, so counting them ranked rune-stuffed items as upgrades."""
    out = {"spirit": 0.0, "all": 0.0, "allm": 0.0, "esp": 0.0, "esm": 0.0, "life": 0.0, "res": 0.0, "ms": 0.0, "ar": 0.0, "ev": 0.0, "es": 0.0, "dps": 0.0, "fire": 0.0, "cold": 0.0,
           "lightning": 0.0, "chaos": 0.0}
    inc = {"ar": 0.0, "ev": 0.0, "es": 0.0}
    flat = {"ar": 0.0, "ev": 0.0, "es": 0.0}
    matched = []
    own = len(lines)
    for n, raw in enumerate(list(lines) + list(runes or [])):
        line = PREFIX.sub("", plain(raw))
        if BONDED.match(line):
            continue
        t, nums = template(line)
        v = nums[0] if nums else 0
        if n >= own:                    # a rune: only what it does to the item's own defences and damage
            if t in INC:
                for d in INC[t]:
                    inc[d] += v
            elif t in FLAT and t != "# to maximum Energy Shield":
                flat[FLAT[t]] += v
            matched.append({"line": line, "nums": nums, "value": v})
            continue
        if t == "# to maximum Life":
            out["life"] += v
        elif t in RES_PARTS:
            for part in RES_PARTS[t]:
                out[part] += v
                out["res"] += v
        elif t == "#% increased Movement Speed":
            out["ms"] += v
        elif t == "# to Spirit":
            out["spirit"] += v
        elif t in INC:
            for d in INC[t]:
                inc[d] += v
        elif t in FLAT:
            flat[FLAT[t]] += v
            if t == "# to maximum Energy Shield":
                out["esm"] += v
        matched.append({"line": line, "nums": nums, "value": v})
    ar, ev, es = DEFENCES.get(base, [0, 0, 0])
    for d, b in (("ar", ar), ("ev", ev), ("es", es)):
        if b or flat[d]:
            # quality multiplies: a 296-evasion cap with 91% increased and 20% quality has 296 x 1.91 x 1.2 = 678
            out[d] = round((b + flat[d]) * (1 + inc[d] / 100) * (1 + (quality or 0) / 100))
    out["dps"] = weapon_pdps(base, matched, quality or 0) or 0.0
    for k in ("ar", "ev", "es"):
        if ext and isinstance(ext.get(k), (int, float)):
            out[k] = float(ext[k])
    # "Life + Res + ES": an energy shield armour piece counts ALL its energy shield (base, mods and quality: a 1500
    # ES coat against a 300 ES one), anything else its "+# to maximum Energy Shield" mod. esp = that ES part;
    # allm = the mods-only sum, which is what the trade site's totals can be searched by.
    out["esp"] = out["es"] if es and str(CATEGORIES.get(base, "")).startswith("armour.") else out["esm"]
    out["allm"] = out["life"] + out["res"] + out["esm"]
    out["all"] = out["life"] + out["res"] + out["esp"]
    if ext and isinstance(ext.get("pdps"), (int, float)):
        out["dps"] = float(ext["pdps"])
    return out


# Rune-free searches: the trade site's "total life / total resistance" figures include socketed runes, so the
# strongest-first search filled up with rune-stuffed items (gloves "with +155 life" that were +5 without their two
# life runes). Weighing the item's own stat ids instead (normal, implicit, fractured, desecrated) leaves runes out.
LIFE_T, ES_T = "# to maximum Life", "# to maximum Energy Shield"
RES_T = {"#% to Fire Resistance": 1, "#% to Cold Resistance": 1, "#% to Lightning Resistance": 1, "#% to Chaos Resistance": 1,
         "#% to all Elemental Resistances": 3}


def bare_group(index, goal: str, target: float) -> dict | None:
    if index is None or goal not in ("all", "life", "res"):
        return None
    f: list[dict] = []

    def add(text: str, weight: int, kinds: tuple) -> None:
        for k in kinds:
            for i in index.by_kind.get(k, {}).get(text, []):
                if not any(x["id"] == i for x in f):
                    f.append({"id": i, "value": {"weight": weight}, "disabled": False})
    if goal in ("all", "life"):
        add(LIFE_T, 1, ("explicit", "implicit", "fractured", "desecrated"))
    if goal in ("all", "res"):
        for text, w in RES_T.items():
            add(text, w, ("explicit", "implicit", "fractured") if w == 1 else ("explicit", "implicit"))
    if goal == "all":
        add(ES_T, 1, ("explicit",))
        for i in getattr(index, "local", {}).get("explicit", {}).get(ES_T, []):     # on armour the mod is the local stat
            f.append({"id": i, "value": {"weight": 1}, "disabled": False})
    return {"type": "weight", "value": {"min": target}, "filters": f} if f else None


def own_lines(item: dict) -> list:
    """The equipped item's own lines: its mods, plus its implicits when the site sent them (never its runes)."""
    return list(item.get("mods") or []) + list(item.get("imp") or [])


def whole(item: dict) -> bool:
    """True when the site sent the item's implicit lines (characters imported before it kept them don't): only
    then can listings' implicits be counted without favouring the listing."""
    return item.get("imp") is not None


def equipped(item: dict) -> dict:
    return item_stats(item["base"], own_lines(item), max(item.get("quality") or 0, TRADE_Q), runes=item.get("rmods") or [])


def implicit_ids(index, raw) -> tuple[list, float | None]:
    """The trade site's implicit stat ids for one implicit line, and its number when it has exactly one.
    ([], None) when the trade site doesn't list the line as an implicit: it can't be searched."""
    if index is None:
        return [], None
    t, nums = template(plain(raw).strip())
    ids = index.by_kind.get("implicit", {}).get(t)
    if ids:
        return list(ids), (nums[0] if len(nums) == 1 else None)
    return list((index.lit.get("implicit", {}).get(t) or ([],))[0]), None


WANT_KEEP = 0.5   # with a wanted mod, the goal only has to keep half of what the equipped item gives


def want_ids(index, mod: str) -> list:
    """The trade site's stat ids for a mod type ("# to Level of all Projectile Skills"), in any rolled form."""
    if index is None:
        return []
    out = []
    for k in ("explicit", "fractured", "desecrated"):
        for t in (mod, mod.replace("#", "+#", 1)):
            for i in index.by_kind.get(k, {}).get(t, []):
                if i not in out:
                    out.append(i)
    return out


def build(item: dict, goal: str, gain: float, budget_ex: float | None, keep_res: bool, no_uniques: bool = False, index=None,
          same_type: bool = True, same_base: bool = False, keep_imp: list | None = None, want: list | None = None) -> dict:
    """The trade search for one slot. gain = 0.2 for 'at least +20%'. budget_ex = max price in exalted equivalent.
    Returns "alts": the same search in up to three forms, best first. The page uses the first and moves to the next
    only if the trade site refuses one: "bare" (strongest first, runes left out), "best" (strongest first by the
    trade site's totals, runes included), "cheap" (cheapest first)."""
    if goal not in GOALS:
        raise ValueError("unknown goal")
    label, unit, step, (kind, fid) = GOALS[goal]
    now = equipped(item)
    cur = now[goal]
    # "all" is searched by the mods' sum (the trade site's totals leave out an armour piece's base energy shield);
    # the listings are then scored with the whole energy shield, so a lower-ES base drops out there
    seek = now["allm"] if goal == "all" else cur
    target = max(seek * (1 + gain), seek + (step if gain >= 0.1 else step / 2))
    # A wanted mod (a suggestion the player chose to require) IS the upgrade: the search asks for it instead of
    # for a gain at the goal, which only has to stay at half or more. Such items rarely beat yours on life as well.
    wanted = [ids for ids in (want_ids(index, w) for w in (want or [])[:3]) if ids]
    if wanted:
        target = seek * WANT_KEEP
    target = round(target, 1) if goal == "dps" else int(-(-target // 1))
    cat = CATEGORIES.get(item["base"])
    tf: dict = {"category": {"option": cat}} if cat else {}
    if no_uniques:
        tf["rarity"] = {"option": "nonunique"}
    filters: dict = {"type_filters": {"filters": tf}}
    stats = []
    groups = []
    if kind == "weight":
        groups.append({"type": "weight", "value": {"min": target}, "filters": [
            {"id": "pseudo.pseudo_total_life", "value": {"weight": 1}, "disabled": False},
            {"id": "pseudo.pseudo_total_resistance", "value": {"weight": 1}, "disabled": False},
            {"id": "pseudo.pseudo_total_energy_shield", "value": {"weight": 1}, "disabled": False}]})
    elif kind == "stat":
        stats.append({"id": fid, "value": {"min": target}, "disabled": False})
    eq: dict = {fid: {"min": target}} if kind == "equip" else {}
    # Same armour type: an evasion helmet is only compared with evasion helmets. Other types need other attributes
    # and feed other parts of a build. Each defence the equipped item has stays at 70% or more; ones it lacks stay out.
    kept = []
    base_def = DEFENCES.get(item["base"])
    if same_type and cat and cat.startswith("armour.") and base_def and any(base_def):
        for d, b in zip(("ar", "ev", "es"), base_def):
            if b:
                kept.append(d)
                eq.setdefault(d, {"min": int(now[d] * KEEP_DEF)})
            elif d not in eq:
                eq[d] = {"max": 0}
    if eq:
        filters["equipment_filters"] = {"filters": eq}
    # Boots without movement speed are useless: boot upgrades keep at least the speed you have (10% minimum)
    if cat == "armour.boots" and goal != "ms":
        stats.append({"id": "pseudo.pseudo_increased_movement_speed", "value": {"min": int(max(now["ms"], 10))}, "disabled": False})
    # "+N to Level of all X Skills" on the equipped item: an upgrade without it would gut the build, so require at
    # least the same levels of the same skills (in any form: normal, fractured, desecrated...)
    if index is not None:
        for raw in own_lines(item):
            line = PREFIX.sub("", plain(raw))
            if BONDED.match(line) or not LEVEL_RE.search(line):
                continue
            m = index.match(line)
            if not m or not m.get("value"):
                continue
            t = template(m["line"])[0]
            ids = list(dict.fromkeys(m["ids"] + [i for k in ("explicit", "fractured", "desecrated", "implicit", "rune")
                                                 for i in index.by_kind.get(k, {}).get(t, [])]))
            groups.append({"type": "count", "value": {"min": 1}, "filters": [{"id": i, "value": {"min": int(m["value"])}, "disabled": False} for i in ids]})
    spirit_min = target if goal == "spirit" else now["spirit"]   # never suggest losing spirit: builds depend on it
    if spirit_min > 0:
        groups.append({"type": "count", "value": {"min": 1}, "filters": [{"id": i, "value": {"min": int(spirit_min)}, "disabled": False} for i in SPIRIT_IDS]})
    # An item with life is only swapped for items with life (the owner: "that's a must"): evasion boots that cost
    # 120 life were offered as upgrades. The goals that already count life (life, the combined one) are left alone.
    if goal not in ("life", "all") and now["life"] > 0:
        stats.append({"id": "pseudo.pseudo_total_life", "value": {"min": max(1, int(now["life"] * KEEP_LIFE))}, "disabled": False})
    # "Keep my items' implicits" (a setting): each implicit line the page names is required, a numbered one at the
    # equipped item's roll or better. A line the trade site doesn't list as an implicit adds nothing.
    if index is not None:
        seen = set()
        for raw in (keep_imp or [])[:6]:
            ids, v = implicit_ids(index, raw)
            if not ids or tuple(ids) in seen:
                continue
            seen.add(tuple(ids))
            val = {"value": {"min": int(v) if float(v).is_integer() else v}} if v is not None else {}
            fs = [{"id": i, **val, "disabled": False} for i in ids]
            if len(fs) == 1:
                stats.append(fs[0])
            else:
                groups.append({"type": "count", "value": {"min": 1}, "filters": fs})
    for ids in wanted:
        if len(ids) == 1:
            stats.append({"id": ids[0], "disabled": False})
        else:
            groups.append({"type": "count", "value": {"min": 1}, "filters": [{"id": i, "disabled": False} for i in ids]})
    if keep_res and not wanted and goal not in ("res", "all") and now["res"] > 0:
        stats.append({"id": "pseudo.pseudo_total_resistance", "value": {"min": int(now["res"])}, "disabled": False})
    if isinstance(item.get("req"), int) and 0 < item["req"] < 100:   # only items this character can wear
        filters["req_filters"] = {"filters": {"lvl": {"max": item["req"]}}}
    if budget_ex:
        filters["trade_filters"] = {"filters": {"price": {"max": round(budget_ex, 1)}}}   # exalted orb equivalent
    def whole_query(gs: list, ands: list) -> dict:
        q = {"status": {"option": "available"}, "filters": filters, "stats": gs + ([{"type": "and", "filters": ands}] if ands else [])}
        # same_base: the player asked to keep a ring's or amulet's base type (its implicit); other slots ignore it
        if not cat or (same_base and cat in ("accessory.ring", "accessory.amulet")):
            q["type"] = item["base"]
        return q
    query = whole_query(groups, stats)
    # strongest first; trade sort keys: a weighted group is "statgroup.<its position>", a stat "stat.<id>", a property its name
    sort = {"statgroup.0": "desc"} if kind == "weight" else {"stat." + fid: "desc"} if kind == "stat" else {fid: "desc"} if kind == "equip" else {"price": "asc"}
    alts = [{"mode": "best", "query": {"query": query, "sort": sort}}]
    if sort != {"price": "asc"}:
        alts.append({"mode": "cheap", "query": {"query": query, "sort": {"price": "asc"}}})
    bare = bare_group(index, goal, target)
    if bare:   # the goal's own group goes first ("statgroup.0"); the trade-total version of it is dropped
        rest = [g for g in groups if g.get("type") != "weight"]
        ands = [s for s in stats if not (kind == "stat" and s["id"] == fid)]
        alts.insert(0, {"mode": "bare", "query": {"query": whole_query([bare] + rest, ands), "sort": {"statgroup.0": "desc"}}})
    if wanted:   # cheapest first: every result has the mod, so the price is what tells them apart
        alts.sort(key=lambda a: a["mode"] != "cheap")
    return {"goal": goal, "label": label, "unit": unit, "current": cur, "target": target, "now": now, "kept": kept, "whole": whole(item), "wanted": len(wanted),
            "query": alts[0]["query"], "alts": alts}


def score(item: dict, goal: str, listings: list[dict]) -> list[dict]:
    """Each listing's numbers next to the equipped item's: gain at the goal and what else changes."""
    now = equipped(item)
    # An equipped item sent without its implicit lines is compared on explicit mods only, both sides. Rune lines
    # ("r") never count toward life or resistances; "n" are enchantments (permanent, e.g. from corruption).
    kinds = ("i", "e", "f", "d", "n", "c") if whole(item) else ("e", "f", "d", "c")
    out = []
    for l in listings[:30]:
        mods = l.get("mods") if isinstance(l.get("mods"), dict) else {}
        lines = [x for k in kinds for x in (mods.get(k) or [])]
        s = item_stats(str(l.get("base") or ""), lines, TRADE_Q, l.get("ext") if isinstance(l.get("ext"), dict) else None, runes=mods.get("r") or [])
        diff = {k: round(s[k] - now[k], 1) for k in ("spirit", "all", "life", "res", "esm", "esp", "fire", "cold", "lightning", "chaos", "es", "ar", "ev", "dps", "ms")
                if round(s[k] - now[k], 1)}
        diff["esp"] = round(s["esp"] - now["esp"], 1)      # always sent: the page reads the ES part of "Life + Res + ES" from it
        g = s[goal] - now[goal]
        div = l.get("div") if isinstance(l.get("div"), (int, float)) else None
        out.append({"iid": l.get("iid"), "value": s[goal], "gain": round(g, 1),
                    "pct": round(g / now[goal] * 100) if now[goal] else None,
                    "per_div": round(g / div, 1) if div and div > 0 and g > 0 else None, "diff": diff,
                    "defs": {k: int(s[k]) for k in ("ar", "ev", "es") if s[k] > 0}})
    return out
