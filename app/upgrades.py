"""Upgrades: trade searches for items that beat an equipped item at one goal (life, resistances, a defence, weapon
physical DPS, movement speed) within a budget, and scoring of the listings those searches return.

The player's helper runs the search with their own login; this module only builds it and scores what comes back.
Numbers are for the ITEM (what it adds), not the whole character: whole-character damage needs Path of Building.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .stats import CATEGORIES, LEVEL_RE, PSEUDO_PARTS, template, weapon_pdps

DEFENCES: dict[str, list[float]] = json.loads((Path(__file__).parent / "assets" / "defences.json").read_text())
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
INC = {  # "% increased ..." mod -> which defences it raises
    "#% increased Armour": ["ar"], "#% increased Evasion Rating": ["ev"], "#% increased Energy Shield": ["es"],
    "#% increased maximum Energy Shield": ["es"], "#% increased Armour and Evasion": ["ar", "ev"],
    "#% increased Armour and Energy Shield": ["ar", "es"], "#% increased Evasion and Energy Shield": ["ev", "es"],
    "#% increased Armour, Evasion and Energy Shield": ["ar", "ev", "es"],
}
FLAT = {"# to Armour": "ar", "# to Evasion Rating": "ev", "# to maximum Energy Shield": "es"}
PREFIX = re.compile(r"^(?:Fractured|Desecrated|Crafted|Enchanted|Implicit):\s*", re.I)
# Trade listings write mods with tags: "+30% to [Resistances|Fire Resistance]", "[EnergyShield|Energy Shield]",
# "[Life]". Strip them to the plain text the game shows, or no mod would match.
TAG2, TAG1 = re.compile(r"\[[^\]|]*\|([^\]]*)\]"), re.compile(r"\[([^\]|]*)\]")


def plain(line) -> str:
    if isinstance(line, dict):      # trade2 mod object {description, hash, mods}: its text is the description
        line = line.get("description") or ""
    return TAG1.sub(r"\1", TAG2.sub(r"\1", str(line)))


def item_stats(base: str, lines: list[str], quality: float = 0, ext: dict | None = None) -> dict:
    """What one item gives: life, total resistances (chaos included; 'all elemental' counts three times),
    armour/evasion/ES, movement speed, physical DPS. ext = the trade site's own numbers for a listing (exact)."""
    out = {"spirit": 0.0, "all": 0.0, "esm": 0.0, "life": 0.0, "res": 0.0, "ms": 0.0, "ar": 0.0, "ev": 0.0, "es": 0.0, "dps": 0.0, "fire": 0.0, "cold": 0.0,
           "lightning": 0.0, "chaos": 0.0}
    inc = {"ar": 0.0, "ev": 0.0, "es": 0.0}
    flat = {"ar": 0.0, "ev": 0.0, "es": 0.0}
    matched = []
    for raw in lines:
        line = PREFIX.sub("", plain(raw))
        t, nums = template(line)
        v = nums[0] if nums else 0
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
            out[d] = round((b + flat[d]) * (1 + (inc[d] + (quality or 0)) / 100))
    out["dps"] = weapon_pdps(base, matched, quality or 0) or 0.0
    out["all"] = out["life"] + out["res"] + out["esm"]
    for k in ("ar", "ev", "es"):
        if ext and isinstance(ext.get(k), (int, float)):
            out[k] = float(ext[k])
    if ext and isinstance(ext.get("pdps"), (int, float)):
        out["dps"] = float(ext["pdps"])
    return out


def build(item: dict, goal: str, gain: float, budget_ex: float | None, keep_res: bool, no_uniques: bool = False, index=None) -> dict:
    """The trade search for one slot. gain = 0.2 for 'at least +20%'. budget_ex = max price in exalted equivalent."""
    if goal not in GOALS:
        raise ValueError("unknown goal")
    label, unit, step, (kind, fid) = GOALS[goal]
    now = item_stats(item["base"], item.get("mods") or [], item.get("quality") or 0)
    cur = now[goal]
    target = max(cur * (1 + gain), cur + (step if gain >= 0.1 else step / 2))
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
    else:
        filters["equipment_filters"] = {"filters": {fid: {"min": target}}}
    # Boots without movement speed are useless: boot upgrades keep at least the speed you have (10% minimum)
    if cat == "armour.boots" and goal != "ms":
        stats.append({"id": "pseudo.pseudo_increased_movement_speed", "value": {"min": int(max(now["ms"], 10))}, "disabled": False})
    # "+N to Level of all X Skills" on the equipped item: an upgrade without it would gut the build, so require at
    # least the same levels of the same skills (in any form: normal, fractured, desecrated...)
    if index is not None:
        for raw in item.get("mods") or []:
            line = PREFIX.sub("", plain(raw))
            if not LEVEL_RE.search(line):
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
    if keep_res and goal not in ("res", "all") and now["res"] > 0:
        stats.append({"id": "pseudo.pseudo_total_resistance", "value": {"min": int(now["res"])}, "disabled": False})
    if isinstance(item.get("req"), int) and 0 < item["req"] < 100:   # only items this character can wear
        filters["req_filters"] = {"filters": {"lvl": {"max": item["req"]}}}
    if budget_ex:
        filters["trade_filters"] = {"filters": {"price": {"max": round(budget_ex, 1)}}}   # exalted orb equivalent
    query = {"status": {"option": "available"}, "filters": filters, "stats": groups + ([{"type": "and", "filters": stats}] if stats else [])}
    if not cat:
        query["type"] = item["base"]
    return {"goal": goal, "label": label, "unit": unit, "current": cur, "target": target, "now": now,
            "query": {"query": query, "sort": {"price": "asc"}}}


def score(item: dict, goal: str, listings: list[dict]) -> list[dict]:
    """Each listing's numbers next to the equipped item's: gain at the goal and what else changes."""
    now = item_stats(item["base"], item.get("mods") or [], item.get("quality") or 0)
    out = []
    for l in listings[:20]:
        mods = l.get("mods") if isinstance(l.get("mods"), dict) else {}
        lines = [x for k in ("i", "e", "f", "d", "r", "n", "c") for x in (mods.get(k) or [])]
        s = item_stats(str(l.get("base") or ""), lines, 0, l.get("ext") if isinstance(l.get("ext"), dict) else None)
        diff = {k: round(s[k] - now[k], 1) for k in ("spirit", "all", "life", "res", "esm", "fire", "cold", "lightning", "chaos", "es", "ar", "ev", "dps", "ms")
                if round(s[k] - now[k], 1)}
        g = s[goal] - now[goal]
        div = l.get("div") if isinstance(l.get("div"), (int, float)) else None
        out.append({"iid": l.get("iid"), "value": s[goal], "gain": round(g, 1),
                    "pct": round(g / now[goal] * 100) if now[goal] else None,
                    "per_div": round(g / div, 1) if div and div > 0 and g > 0 else None, "diff": diff})
    return out
