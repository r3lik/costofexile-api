import json
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
FIXTURE = Path(__file__).parent / "stats_sample.json"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    shutil.copy(FIXTURE, tmp_path / "stats.json")
    os.utime(tmp_path / "stats.json")  # fresh: no download from GGG during tests
    monkeypatch.setenv("COST_DATA", str(tmp_path))
    monkeypatch.setenv("COST_ORIGINS", "http://localhost")
    for m in [m for m in sys.modules if m.startswith("app")]:
        del sys.modules[m]
    from fastapi.testclient import TestClient
    import app.main as main
    import app.stats as S
    S.LIVE, S.PROMOTED = S.PROMOTED, frozenset()   # the tests exercise the trial mechanism: nothing is promoted unless a test says so
    S.ALL = dict(S.EXPERIMENTS)
    S.EXPERIMENTS.pop("life", None)                # added after the tests below were written: its own test puts it back
    S.EXPERIMENTS.pop("imp", None)
    main.stats.load()
    return TestClient(main.app)


CROSSBOW = {"base": "Piercing Crossbow", "rarity": "rare", "mods": [
    "Fractured: 13% increased Critical Hit Chance", "106% increased Physical Damage", "+109 to Accuracy Rating",
    "19% increased Attack Speed", "+3 to Level of all Projectile Skills", "Desecrated: Adds 6 to 89 Lightning Damage"]}


def test_query_matches_all_crossbow_mods(client):
    r = client.post("/v1/query", json={"league": "Conquerors of Wraeclast", "item": {**CROSSBOW, "quality": 20}}).json()
    assert r["unmatched"] == []
    q = r["strict"]["query"]
    # weapons: physical DPS (base + damage mods + quality) replaces the damage mods; 85% of ours in the main search
    pd = q["filters"]["equipment_filters"]["filters"]["pdps"]["min"]
    assert r["filters"][0]["pdps"] and 100 < pd < 1000
    ids = {f["id"] for g in q["stats"] for f in g["filters"]}
    assert "explicit.stat_1509134228" not in ids          # increased Physical Damage: folded into the DPS
    # the skill-level mod is required on its own, never one of the "may miss one" mods
    lvl = q["stats"][0]
    assert lvl["type"] == "and" and lvl["filters"][0]["value"]["min"] == 3
    # fractured/desecrated mods also match the normal version of the stat on other listings
    assert {"fractured.stat_2375316951", "explicit.stat_2375316951"} <= ids or any(i.startswith("fractured.") for i in ids)
    assert any(i.startswith("desecrated.") for i in ids) and len(ids) > len(r["matched"]) - 1
    assert r["loose"]["query"]["filters"]["equipment_filters"]["filters"]["pdps"]["min"] < pd
    assert q["status"]["option"] == "available"
    assert r["url"]["strict"].startswith("https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast?q=")


def test_similar_items_share_a_key(client):
    a = client.post("/v1/query", json={"league": "L", "item": CROSSBOW}).json()["key"]
    tweaked = {**CROSSBOW, "mods": [m.replace("106%", "108%") for m in CROSSBOW["mods"]]}
    b = client.post("/v1/query", json={"league": "L", "item": tweaked}).json()["key"]
    assert a == b


def test_shared_prices_take_median_of_contributors(client):
    key = client.post("/v1/query", json={"league": "L", "item": CROSSBOW}).json()["key"]
    for ip, ps in [("visitor-a", [2, 2.2, 2.4]), ("visitor-b", [2.5, 3]), ("visitor-c", [900])]:
        assert client.post("/v1/prices", json={"key": key, "league": "L", "prices": ps}, headers={"x-real-ip": ip}).status_code == 204
    got = client.get(f"/v1/prices/{key}", params={"league": "L"}).json()
    assert got["contributors"] == 3
    assert got["div"] == pytest.approx(2.5)  # per contributor (cheapest real listing) 2, 2.5, 900; the 900 does not drag it


def test_rate_limit(client):
    codes = [client.get("/v1/prices/" + "x" * 24, params={"league": "L"}).status_code for _ in range(125)]
    assert 429 in codes


def test_batch_returns_one_entry_per_item_with_cache(client):
    key = client.post("/v1/query", json={"league": "L", "item": CROSSBOW}).json()["key"]
    client.post("/v1/prices", json={"key": key, "league": "L", "prices": [3, 3.2]}, headers={"x-real-ip": "visitor-a"})
    ring = {"base": "Iron Ring", "rarity": "rare", "mods": ["+42 to maximum Life"]}
    r = client.post("/v1/query/batch", json={"league": "L", "items": [CROSSBOW, ring]}).json()["items"]
    assert len(r) == 2
    assert r[0]["key"] == key and r[0]["cached"]["div"] == pytest.approx(3.0)
    assert r[1]["cached"] is None and r[1]["matched"] == 1


def test_shared_prices_last_a_day(tmp_path):
    import time
    from app.cache import PriceCache
    c = PriceCache(tmp_path / "p.sqlite")
    c.add("k" * 24, "L", "a", [2.0])
    assert c.get("k" * 24, "L")["div"] == 2.0
    c.db.execute("update contrib set at=?", (time.time() - 23 * 3600,)); c.db.commit()
    assert c.get("k" * 24, "L") is not None          # 23 h old: still served
    c.db.execute("update contrib set at=?", (time.time() - 25 * 3600,)); c.db.commit()
    assert c.get("k" * 24, "L") is None              # 25 h old: expired
    assert c.prune() == 0                            # kept a week on disk (trial "keep" reads flasks that long)
    c.db.execute("update contrib set at=?", (time.time() - 8 * 86400,)); c.db.commit()
    assert c.prune() == 1


def test_stat_list_falls_back_to_mirror_then_stale_copy(tmp_path, monkeypatch):
    import json as _j, os as _os, httpx
    from app.stats import StatIndex
    sample = (Path(__file__).parent / "stats_sample.json").read_text()
    calls = []

    class R:
        def __init__(self, code, text): self.status_code, self.text = code, text
        def raise_for_status(self):
            if self.status_code >= 400: raise httpx.HTTPStatusError("403", request=None, response=None)
        def json(self): return _j.loads(self.text)

    def fake_get(url, **kw):
        calls.append(url)
        return R(403, "{}") if "pathofexile" in url else R(200, sample)

    monkeypatch.setenv("COST_STATS_MIRRORS", "https://mirror.example/stats.json")
    monkeypatch.setattr(httpx, "get", fake_get)
    idx = StatIndex(tmp_path / "stats.json", "test")
    idx.load()
    assert calls == [calls[0], "https://mirror.example/stats.json"] and "pathofexile" in calls[0]
    assert idx.by_kind
    # every source down: keep serving the last good (stale) copy instead of failing
    monkeypatch.setattr(httpx, "get", lambda url, **kw: R(503, "{}"))
    _os.utime(tmp_path / "stats.json", (0, 0))
    idx.load()
    assert idx.by_kind


def test_min_values_are_whole_numbers_for_levels_and_integer_mods():
    from app.stats import min_value
    lvl = {"line": "+3 to Level of all Projectile Skills", "value": 3.0, "nums": [3.0]}
    assert min_value(lvl, 0.8) == 3 and isinstance(min_value(lvl, 0.8), int)
    assert min_value({"line": "+1 to Level of all Spell Skills", "value": 1.0, "nums": [1.0]}, 0.8) == 1
    life = {"line": "+87 to maximum Life", "value": 87.0, "nums": [87.0]}
    assert min_value(life, 0.8) == 69 and isinstance(min_value(life, 0.8), int)
    assert min_value({"line": "Adds 12 to 21 Physical Damage", "value": 16.5, "nums": [12.0, 21.0]}, 0.8) == 13
    assert min_value({"line": "Flasks gain 0.33 charges per Second", "value": 0.33, "nums": [0.33]}, 0.8) == 0.26


def test_share_round_trip_and_dedupe(client):
    payload = "rVjbbts4EP0VgkDRhwiFJV9i681xrrspGsTt9qHow0QaW1x" * 3
    a = client.post("/v1/share", json={"payload": payload}).json()["id"]
    assert len(a) == 8
    assert client.post("/v1/share", json={"payload": payload}).json()["id"] == a   # same character, same link
    assert client.get(f"/v1/share/{a}").json() == {"payload": payload, "views": 0}
    assert client.post(f"/v1/share/{a}/view").json() == {"views": 1}
    assert client.post(f"/v1/share/{a}/view").json() == {"views": 1}   # same visitor, same day: not counted again
    assert client.post("/v1/share/zzzzzzzz/view").status_code == 404
    assert client.get("/v1/share/zzzzzzzz").status_code == 404
    assert client.post("/v1/share", json={"payload": "not base64 <script>" * 3}).status_code == 400


def _packed(payload: dict) -> str:
    import base64, json, zlib
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    raw = c.compress(json.dumps(payload).encode()) + c.flush()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def test_link_preview_page_and_card(client):
    p = {"v": 1, "char": {"name": "Vexmora <b>", "cls": "Mercenary", "asc": "Witchhunter", "level": 74,
         "items": [{"slot": "weapon"}] * 15}, "league": "HC Conquerors of Wraeclast", "at": 1798070000000, "total": 60.4, "died": True}
    sid = client.post("/v1/share", json={"payload": _packed(p)}).json()["id"]
    page = client.get(f"/c/{sid}")
    assert page.status_code == 200
    assert 'property="og:title" content="Vexmora &lt;b&gt;, Lv 74 Witchhunter: 60.4 div of gear"' in page.text   # escaped
    assert f'content="https://s.costofexile.com/{sid}.png?v=4"' in page.text
    assert f"character.html?lg=hc#s={sid}" in page.text      # the league shows in the address the link forwards to
    sc = client.post("/v1/share", json={"payload": _packed({**p, "league": "Conquerors of Wraeclast", "died": False})}).json()["id"]
    assert f"character.html?lg=sc#s={sc}" in client.get(f"/c/{sc}").text
    dead = client.post("/v1/share", json={"payload": _packed({**p, "league": "Conquerors of Wraeclast"})}).json()["id"]
    assert f"character.html?lg=hc#s={dead}" in client.get(f"/c/{dead}").text   # died in Hardcore, shown at Softcore prices: still hc
    img = client.get(f"/c/{sid}.png")
    assert img.headers["content-type"] == "image/png" and img.content[:8] == b"\x89PNG\r\n\x1a\n"
    from PIL import Image
    import io
    assert Image.open(io.BytesIO(img.content)).size == (1200, 630)
    assert client.get("/c/zzzzzzzz", follow_redirects=False).status_code == 302
    # a link whose page worked out the overall price confidence: said in the description and drawn on the card
    q = {**p, "conf": {"score": 31, "word": "low", "mix": [13.3, 13.6, 73.2]}}
    s2 = client.post("/v1/share", json={"payload": _packed(q)}).json()["id"]
    assert "price confidence low (31/100)" in client.get(f"/c/{s2}").text and "price confidence" not in page.text
    card = Image.open(io.BytesIO(client.get(f"/c/{s2}.png").content)).convert("RGB")
    assert card.size == (1200, 630) and card.getpixel((1120, 108)) == (226, 74, 82) and card.getpixel((755, 108)) == (88, 196, 132)   # the bar: mostly red, green at its left
    assert Image.open(io.BytesIO(img.content)).convert("RGB").getpixel((1120, 108)) != (226, 74, 82)
    top = client.post("/v1/share", json={"payload": _packed({**p, "conf": {"score": 82, "word": "very high", "mix": [90, 10, 0]}})}).json()["id"]
    assert "price confidence very high (82/100)" in client.get(f"/c/{top}").text and client.get(f"/c/{top}.png").status_code == 200   # the four-bar word
    bad = client.post("/v1/share", json={"payload": _packed({**p, "conf": {"score": "x", "word": "<b>", "mix": [1]}})}).json()["id"]
    assert "price confidence" not in client.get(f"/c/{bad}").text and client.get(f"/c/{bad}.png").status_code == 200


def test_preview_answers_head(client):
    assert client.head("/c/zzzzzzzz", follow_redirects=False).status_code == 302


def test_category_and_pseudo_totals():
    """Rares are searched by item category (not the exact base) and resistances/life/attributes as pseudo totals."""
    from app.stats import StatIndex, build_query
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [{"id": "explicit", "entries": [
        {"id": "explicit.fire", "text": "#% to Fire Resistance", "type": "explicit"},
        {"id": "explicit.cold", "text": "#% to Cold Resistance", "type": "explicit"},
        {"id": "explicit.allres", "text": "#% to all Elemental Resistances", "type": "explicit"},
        {"id": "explicit.life", "text": "# to maximum Life", "type": "explicit"},
        {"id": "explicit.str", "text": "# to Strength", "type": "explicit"},
        {"id": "explicit.allattr", "text": "# to all Attributes", "type": "explicit"},
        {"id": "explicit.ms", "text": "#% increased Movement Speed", "type": "explicit"}]}]})
    q = build_query({"base": "Bombard Crossbow", "mods": ["+31% to Fire Resistance", "+22% to Cold Resistance",
        "+12% to all Elemental Resistances", "+84 to maximum Life", "+20 to Strength", "+9 to all Attributes",
        "15% increased Movement Speed"]}, ix)
    query = q["strict"]["query"]
    assert "type" not in query
    assert query["filters"]["type_filters"]["filters"]["category"] == {"option": "weapon.crossbow"}
    f = {x["id"]: x["value"]["min"] for g in query["stats"] for x in g["filters"]}
    assert f["pseudo.pseudo_total_elemental_resistance"] == 71    # 80% of 31 + 22 + 3x12 = 89
    assert f["pseudo.pseudo_total_life"] == 67
    assert f["pseudo.pseudo_total_strength"] == 23                 # 20 + 9 from all attributes
    assert "explicit.fire" not in f and "explicit.ms" in f
    # an unknown base falls back to the exact base type
    q2 = build_query({"base": "Made Up Base", "mods": ["+84 to maximum Life"]}, ix)
    assert q2["strict"]["query"]["type"] == "Made Up Base"


def test_price_rule_cheapest_real_listing():
    from app.cache import cheap_end
    assert cheap_end([0.257, 1, 12, 30]) == 1        # real quiver search: 5c is bait next to 1 div, so 1 div
    assert cheap_end([0.2, 0.25, 0.3]) == pytest.approx(0.2)
    assert cheap_end([9, 12, 20, 31, 46]) == 9       # the cheapest boots, not the 20 div median
    assert cheap_end([0.5, 9]) == 0.5                 # two listings: no "next" to judge bait by, take the cheaper
    assert cheap_end([]) is None

def test_price_history_keeps_one_price_per_item_per_day(client):
    import app.main as main
    snap = {"league": "HC Test", "rates": {"exalted": 110, "chaos": 19},
            "uniques": [{"name": "Rakiata's Flow", "baseType": "Leather Vest", "primaryValue": 2.5}],
            "currency": [{"id": "divine", "div": 1}]}
    main.history.record(snap, day="2026-12-20")
    snap["uniques"][0]["primaryValue"] = 3.0
    main.history.record(snap, day="2026-12-21")
    main.history.record(snap, day="2026-12-21")          # same day again: replaced, not duplicated
    assert main.history.has("HC Test", "2026-12-21")
    r = client.get("/v1/history", params={"league": "HC Test", "keys": "u:Rakiata's Flow|Leather Vest,c:divine", "days": 400}).json()
    assert r["series"]["u:Rakiata's Flow|Leather Vest"] == {"2026-12-20": 2.5, "2026-12-21": 3.0}
    assert r["rates"]["2026-12-21"] == [110, 19] and r["days"] == ["2026-12-20", "2026-12-21"]
    assert client.get("/v1/history", params={"league": "x" * 61}).status_code == 400


def _pack(p):
    import base64, zlib
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    return base64.urlsafe_b64encode(c.compress(json.dumps(p).encode()) + c.flush()).decode().rstrip("=")


def test_graveyard_add_list_remove(client):
    import app.main as main
    L = "HC Test League"
    main.history.record({"league": L, "rates": {"exalted": 100, "chaos": 20},
                         "uniques": [{"name": "Ingenuity", "baseType": "Topaz Ring", "primaryValue": 40.0}], "currency": []}, day="2026-12-20")
    char = {"name": "Vexmora", "level": 88, "cls": "Mercenary", "asc": "Witchhunter", "league": L,
            "items": [{"slot": "ring1", "rarity": "unique", "name": "Ingenuity", "base": "Topaz Ring"},
                      {"slot": "helmet", "rarity": "rare", "name": "Doom Visor", "base": "Iron Cap"},
                      {"slot": "boots", "rarity": "rare", "name": "Fake Boots", "base": "Leather Boots"}]}
    p = {"v": 1, "char": char, "league": L, "total": 99999, "died": True, "played": 2400,
         "px": [None, {"div": 2.5}, {"div": 1e9}], "rip": {"date": "2026-12-20", "cause": "Xesht", "epitaph": "one more map"}}
    r = client.post("/v1/graveyard", json={"payload": _pack(p)})
    assert r.status_code == 200, r.text
    gid, tok = r.json()["id"], r.json()["token"]
    g = client.get("/v1/graveyard", params={"league": L}).json()
    e = g["entries"][0]
    assert g["count"] == 1 and e["name"] == "Vexmora" and e["level"] == 88 and e["killer"] == "Xesht" and e["played"] == 2400
    assert e["value"] == 40 + 2.5 + 500          # server prices: unique from history, rares capped, browser total ignored
    assert e["items"][0][0] == "Fake Boots" and e["died"] == "2026-12-20" and (e["priced"], e["nitems"]) == (3, 3)
    assert [i[3] for i in e["items"]] == ["Leather Boots", "Topaz Ring", "Iron Cap"]     # each item's type, for the list
    # the owner re-sends after re-pricing: same entry (new share link); known prices stay as at death
    p2 = {**p, "px": [None, {"div": 4.0}, None], "at": 2}
    r2 = client.post("/v1/graveyard", json={"payload": _pack(p2), "token": tok})
    assert r2.status_code == 200 and r2.json()["id"] == gid
    e2 = client.get("/v1/graveyard", params={"league": L}).json()["entries"]
    assert len(e2) == 1 and e2[0]["value"] == 542.5 and (e2[0]["priced"], e2[0]["nitems"]) == (3, 3)
    # "today": the unique at today's price, rares as at death
    main.history.record({"league": L, "rates": {}, "uniques": [{"name": "Ingenuity", "baseType": "Topaz Ring", "primaryValue": 30.0}],
                         "currency": []}, day="2099-01-01")
    assert client.get("/v1/graveyard", params={"league": L}).json()["entries"][0]["today"] == 532.5
    assert client.post("/v1/graveyard", json={"payload": _pack(p)}).status_code == 409        # someone else re-adding
    assert client.post(f"/v1/graveyard/{gid}/remove", json={"token": "x" * 20}).status_code == 404
    assert client.post(f"/v1/graveyard/{gid}/remove", json={"token": tok}).status_code == 204
    assert client.get("/v1/graveyard", params={"league": L}).json()["count"] == 0
    alive = {**p, "died": False}
    assert client.post("/v1/graveyard", json={"payload": _pack(alive)}).status_code == 400
    assert client.get("/v1/graveyard", params={"league": "Test League"}).status_code == 400


def test_filler_mods_skipped_and_widest_search():
    """The +2 melee glove that priced at one 45 div listing: filler mods leave the search, and a widest search
    keeps the skill level plus any one of the two strongest mods."""
    from app.stats import StatIndex, build_query
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [{"id": "explicit", "entries": [
        {"id": "explicit.evaes", "text": "#% increased Evasion and Energy Shield", "type": "explicit"},
        {"id": "explicit.phys", "text": "Adds # to # Physical Damage to Attacks", "type": "explicit"},
        {"id": "explicit.life", "text": "# to maximum Life", "type": "explicit"},
        {"id": "explicit.melee", "text": "# to Level of all Melee Skills", "type": "explicit"},
        {"id": "explicit.defl", "text": "Gain Deflection Rating equal to #% of Evasion Rating", "type": "explicit"},
        {"id": "explicit.lok", "text": "Gain # Life per enemy killed", "type": "explicit"}]}]})
    q = build_query({"base": "Utility Wraps", "mods": ["85% increased Evasion and Energy Shield",
        "Adds 13 to 23 Physical Damage to Attacks", "+69 to maximum Life", "+2 to Level of all Melee Skills",
        "Gain Deflection Rating equal to 20% of Evasion Rating", "Gain 26 Life per enemy killed"]}, ix)
    ids = lambda qq: {x["id"] for g in qq["query"]["stats"] for x in g["filters"]}
    assert "explicit.lok" not in ids(q["strict"]) and "explicit.defl" not in ids(q["strict"])
    assert [f["text"] for f in q["filters"] if f.get("skip")] == ["Gain Deflection Rating equal to 20% of Evasion Rating",
                                                                  "Gain 26 Life per enemy killed"]
    w = q["widest"]["query"]["stats"]
    assert w[0]["filters"][0]["id"] == "explicit.melee"                      # still required
    assert w[1]["value"]["min"] == 1 and {f["id"] for f in w[1]["filters"]} == {"pseudo.pseudo_total_life", "explicit.evaes"}
    # an item made only of filler keeps it
    q2 = build_query({"base": "Utility Wraps", "mods": ["Gain 26 Life per enemy killed", "+69 to maximum Life"]}, ix)
    assert "explicit.lok" in ids(q2["strict"]) and q2["widest"] is None


def test_boots_require_movement_speed():
    """35% MS boots priced at 1c: the wide search let 1324 boots without movement speed match."""
    from app.stats import StatIndex, build_query
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [{"id": "explicit", "entries": [
        {"id": "explicit.freeze", "text": "#% reduced Freeze Duration on you", "type": "explicit"},
        {"id": "explicit.ms", "text": "#% increased Movement Speed", "type": "explicit"},
        {"id": "explicit.eva", "text": "#% increased Evasion Rating", "type": "explicit"},
        {"id": "explicit.life", "text": "# to maximum Life", "type": "explicit"},
        {"id": "explicit.cold", "text": "#% to Cold Resistance", "type": "explicit"},
        {"id": "explicit.defl", "text": "Gain Deflection Rating equal to #% of Evasion Rating", "type": "explicit"}]}]})
    q = build_query({"base": "Drakeskin Boots", "mods": ["44% reduced Freeze Duration on you", "35% increased Movement Speed",
        "86% increased Evasion Rating", "+94 to maximum Life", "+29% to Cold Resistance",
        "Gain Deflection Rating equal to 21% of Evasion Rating"]}, ix)
    for k in ("strict", "loose", "widest"):
        g = q[k]["query"]["stats"][0]
        assert g["type"] == "and" and g["filters"][0]["id"] == "explicit.ms" and g["filters"][0]["value"]["min"] == 35, k   # its own tier, not 30%
    ids = {x["id"] for g in q["strict"]["query"]["stats"] for x in g["filters"]}
    assert "explicit.freeze" not in ids and "explicit.defl" not in ids
    assert q["loose"] == q["strict"]          # 3 other mods: never a wider search stricter than the main one
    assert [f["text"] for f in q["filters"] if f.get("key")] == ["+35% increased Movement Speed"] or \
        [f["text"] for f in q["filters"] if f.get("key")] == ["35% increased Movement Speed"]


def test_key_mods_compared_within_their_tier():
    """Twink boots (25% MS, 119 life, 41% res, level 42) priced at 19 div: every boots listing with MS >= 25 plus
    life and res had 35% MS (5-50 div). The near-twin with 25% asked 1 div. Key rolls get a ceiling."""
    from app.stats import StatIndex, build_query
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [{"id": "explicit", "entries": [
        {"id": "explicit.ms", "text": "#% increased Movement Speed", "type": "explicit"},
        {"id": "explicit.life", "text": "# to maximum Life", "type": "explicit"},
        {"id": "explicit.mana", "text": "# to maximum Mana", "type": "explicit"},
        {"id": "explicit.light", "text": "#% to Lightning Resistance", "type": "explicit"},
        {"id": "explicit.chaos", "text": "#% to Chaos Resistance", "type": "explicit"},
        {"id": "explicit.melee", "text": "# to Level of all Melee Skills", "type": "explicit"}]}]})
    q = build_query({"base": "Studded Boots", "req": 42, "mods": ["25% increased Movement Speed", "+119 to maximum Life",
        "+50 to maximum Mana", "+20% to Lightning Resistance", "+11% to Chaos Resistance"]}, ix)
    for k in ("strict", "loose", "widest"):
        v = q[k]["query"]["stats"][0]["filters"][0]["value"]
        assert v == {"min": 25, "max": 28}, (k, v)       # 30% and 35% boots are a different item
    assert all("max" not in f.get("value", {}) for g in q["ceil"]["query"]["stats"] for f in g["filters"])
    assert [f.get("max") for f in q["filters"] if f.get("key")] == [28]
    g = build_query({"base": "Utility Wraps", "mods": ["+2 to Level of all Melee Skills", "+80 to maximum Life"]}, ix)
    assert g["strict"]["query"]["stats"][0]["filters"][0]["value"] == {"min": 2, "max": 2}   # +2 is not +3


def test_market_learns_which_mods_move_prices(client):
    L = "Learn League"
    lst = lambda i, mods, div: {"iid": f"x{i}", "base": "Utility Wraps", "mods": {"e": mods}, "div": div}
    # 10 searches of gloves: +2 melee levels triples the price, "life per kill" changes nothing
    for g in range(10):
        ls = [lst(0, ["+2 to Level of all Melee Skills", "+80 to maximum Life"], 12), lst(1, ["+2 to Level of all Melee Skills", "Gain 20 Life per enemy killed"], 11),
              lst(2, ["+80 to maximum Life", "Gain 20 Life per enemy killed"], 1.0), lst(3, ["+75 to maximum Life"], 1.1),
              lst(4, ["Gain 20 Life per enemy killed", "+30% to Fire Resistance"], 0.9), lst(5, ["+30% to Fire Resistance"], 1.0)]
        assert client.post("/v1/market", json={"league": L, "base": "Utility Wraps", "grp": f"S{g}", "listings": ls}).json()["stored"] == 6
    from app import main
    main.market.learn()
    v = {m["mod"]: m for m in client.get("/v1/market/learned", params={"league": L}).json()["mods"]}
    assert v["# to Level of all Melee Skills"]["verdict"] == "key" and v["# to Level of all Melee Skills"]["lift"] > 5
    assert v["Gain # Life per enemy killed"]["verdict"] == "filler"
    # nothing about sellers is stored even if sent
    assert client.post("/v1/market", json={"league": L, "base": "Not A Base", "grp": "S", "listings": [lst(9, [], 1)]}).json()["stored"] == 0


def test_upgrade_query_and_score(client):
    glove = {"base": "Utility Wraps", "rarity": "rare", "mods": ["+69 to maximum Life", "+30% to Fire Resistance", "+20% to Cold Resistance"]}
    r = client.post("/v1/upgrades/query", json={"league": "Standard", "item": glove, "goal": "life", "gain": 0.2, "budget_ex": 500, "keep_res": True}).json()
    q = next(x for x in r["alts"] if x["mode"] == "best")["query"]["query"]     # the form that uses the trade site's totals
    assert r["current"] == 69 and r["target"] == 89
    f = {x["id"]: x["value"]["min"] for x in q["stats"][0]["filters"]}
    assert f == {"pseudo.pseudo_total_life": 89, "pseudo.pseudo_total_resistance": 50}
    assert q["filters"]["trade_filters"]["filters"]["price"]["max"] == 500
    assert q["filters"]["type_filters"]["filters"]["category"]["option"].startswith("armour.")
    s = client.post("/v1/upgrades/score", json={"item": glove, "goal": "life", "listings": [
        {"iid": "a", "base": "Utility Wraps", "div": 2, "mods": {"e": ["+110 to maximum Life", "+45% to Fire Resistance"]}, "ext": {"ev": 300, "es": 60}}]}).json()["scores"][0]
    assert s["gain"] == 41 and s["pct"] == 59 and s["per_div"] == 20.5
    assert s["diff"]["fire"] == 15 and s["diff"]["cold"] == -20
    # ES from the base, increased % and quality
    es = client.post("/v1/upgrades/query", json={"league": "Standard", "item": {**glove, "mods": ["50% increased Evasion and Energy Shield"]}, "goal": "es", "gain": 0.1}).json()
    assert es["current"] == 43   # 24 base x 1.5, at the trade site's 20% quality (x 1.2)


def test_helmet_duplicate_stat_merged_and_anchored_wider_search():
    """Beast Salvation (91% res, 120 life, fractured 37% + 54% evasion): the wider "3 of 7" search matched 748
    helmets at 1c. The two evasion rolls are one stat, and the wider search requires the two strongest mods."""
    from app.stats import StatIndex, build_query
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [{"id": "explicit", "entries": [
        {"id": "explicit.eva", "text": "#% increased Evasion Rating", "type": "explicit"},
        {"id": "explicit.mana", "text": "# to maximum Mana", "type": "explicit"},
        {"id": "explicit.fire", "text": "#% to Fire Resistance", "type": "explicit"},
        {"id": "explicit.light", "text": "#% to Lightning Resistance", "type": "explicit"},
        {"id": "explicit.life", "text": "# to maximum Life", "type": "explicit"},
        {"id": "explicit.coldchaos", "text": "#% to Cold and Chaos Resistances", "type": "explicit"}]},
        {"id": "fractured", "entries": [
        {"id": "fractured.eva", "text": "#% increased Evasion Rating", "type": "fractured"},
        {"id": "fractured.mana", "text": "# to maximum Mana", "type": "fractured"}]}]})
    q = build_query({"base": "Woven Cap", "mods": ["Fractured: 37% increased Evasion Rating", "Fractured: +32 to maximum Mana",
        "54% increased Evasion Rating", "+38% to Fire Resistance", "+37% to Lightning Resistance", "+120 to maximum Life",
        "Desecrated: +16% to Cold and Chaos Resistances"]}, ix)
    texts = [f["text"] for f in q["filters"]]
    assert sum("Evasion" in t for t in texts) == 1 and any(t.startswith("91%") for t in texts), texts
    st = q["loose"]["query"]["stats"]
    req = [g["filters"][0]["id"] for g in st if g["type"] == "and"]
    assert req == ["pseudo.pseudo_total_elemental_resistance", "pseudo.pseudo_total_life"], st
    assert st[-1]["type"] == "count" and st[-1]["value"]["min"] == 1
    assert [g["type"] for g in q["widest"]["query"]["stats"]] == ["and", "and"]


def test_market_recent_searches_weigh_more():
    from app.market import wmedian
    # 3 old searches say the mod doubles the price, 2 fresh ones say it adds nothing: the fresh ones win
    old, new = 0.5 ** (40 / 14), 1.0
    assert wmedian([(0.69, old)] * 3 + [(0.0, new)] * 2) == 0.0
    assert wmedian([(1, 1), (2, 1), (3, 1)]) == 2


def test_upgrades_read_trade_mod_tags_and_combined_goal(client):
    glove = {"base": "Utility Wraps", "rarity": "rare", "mods": ["+69 to maximum Life", "+30% to Fire Resistance", "+20% to Cold Resistance"]}
    # trade listings tag their mods: "[Resistances|Fire Resistance]"
    lst = {"iid": "a", "base": "Utility Wraps", "div": 2, "mods": {"e": ["+80 to maximum [Life]", "+40% to [Resistances|Fire Resistance]",
           "+25% to [Resistances|Cold Resistance]", "+30 to maximum [EnergyShield|Energy Shield]"]}}
    s = client.post("/v1/upgrades/score", json={"item": glove, "goal": "life", "listings": [lst]}).json()["scores"][0]
    assert s["gain"] == 11 and s["diff"]["fire"] == 10
    a = client.post("/v1/upgrades/score", json={"item": glove, "goal": "all", "listings": [lst]}).json()["scores"][0]
    assert a["gain"] == 11 + 15 + 36          # life + res + the wraps' own ES (+30 on an ES base, at 20% quality), one point each
    q = client.post("/v1/upgrades/query", json={"league": "Standard", "item": glove, "goal": "all", "gain": 0.05}).json()
    g = next(x for x in q["alts"] if x["mode"] == "best")["query"]["query"]["stats"][0]
    assert q["current"] == 148 and g["type"] == "weight" and g["value"]["min"] == 125   # 119 from mods (what is searched) + the wraps' own 29 ES
    assert {f["id"] for f in g["filters"]} == {"pseudo.pseudo_total_life", "pseudo.pseudo_total_resistance", "pseudo.pseudo_total_energy_shield"}
    from app.market import tmpl
    assert tmpl("+30% to [Resistances|Fire Resistance]") == "#% to Fire Resistance"


def test_low_level_gear_is_priced_against_items_of_any_level(client):
    """No level cap in price searches (it left a handful of comparables); Upgrades keeps it: what the character can wear."""
    glove = {"base": "Utility Wraps", "rarity": "rare", "mods": ["+69 to maximum Life", "+30% to Fire Resistance", "+20% to Cold Resistance"]}
    r = client.post("/v1/query", json={"league": "Standard", "item": {**glove, "req": 33}}).json()
    plain = client.post("/v1/query", json={"league": "Standard", "item": glove}).json()
    assert "req_filters" not in r["strict"]["query"]["filters"] and not any(f.get("req") for f in r["filters"])
    assert r["key"] == plain["key"] and r["strict"] == plain["strict"]          # one price, whatever level the wearer is
    u = client.post("/v1/upgrades/query", json={"league": "Standard", "item": {**glove, "req": 33}, "goal": "life", "gain": 0.1}).json()
    assert u["query"]["query"]["filters"]["req_filters"]["filters"]["lvl"]["max"] == 33


def test_upgrade_score_reads_trade_mod_objects():
    """trade2 sends mods as {description: ...}; helpers before 1.0.2 sent "[object Object]" and nothing scored."""
    from app import upgrades
    item = {"base": "Utility Wraps", "mods": ["+69 to maximum Life"]}
    l = {"iid": "a", "base": "Utility Wraps", "div": 1, "mods": {"e": [{"description": "+128 to maximum Life"},
         "+11% to [Resistances|Cold Resistance]"]}}
    s = upgrades.score(item, "all", [l])[0]
    assert s["gain"] == 70 and s["diff"]["res"] == 11


def test_upgrades_can_exclude_uniques(client):
    glove = {"base": "Utility Wraps", "rarity": "rare", "mods": ["+69 to maximum Life"]}
    q = lambda **k: client.post("/v1/upgrades/query", json={"league": "Standard", "item": glove, "goal": "life", **k}).json()["query"]["query"]["filters"]["type_filters"]["filters"]
    assert "rarity" not in q()
    assert q(no_uniques=True)["rarity"] == {"option": "nonunique"}


def test_spirit_is_kept_and_searchable(client):
    amu = {"base": "Bloodstone Amulet", "rarity": "rare", "mods": ["Desecrated: +33 to Spirit", "+60 to maximum Life", "+23% to Lightning Resistance"]}
    # pricing: spirit is a key mod (always required)
    r = client.post("/v1/query", json={"league": "Standard", "item": amu}).json()
    assert any("Spirit" in f["text"] and f.get("key") for f in r["filters"])
    # upgrades for life never drop the spirit you have
    q = client.post("/v1/upgrades/query", json={"league": "Standard", "item": amu, "goal": "all", "gain": 0.05}).json()
    sp = [g for g in q["query"]["query"]["stats"] if g["type"] == "count"]
    assert sp and sp[0]["filters"][0]["value"]["min"] == 33 and q["now"]["spirit"] == 33
    # and spirit is a goal of its own
    q2 = client.post("/v1/upgrades/query", json={"league": "Standard", "item": amu, "goal": "spirit", "gain": 0.1}).json()
    assert q2["current"] == 33 and q2["target"] == 38
    s = client.post("/v1/upgrades/score", json={"item": amu, "goal": "all", "listings": [{"iid": "a", "base": "Bloodstone Amulet", "div": 1,
        "mods": {"e": ["+90 to maximum Life", "+20 to [Spirit]"]}}]}).json()["scores"][0]
    assert s["diff"]["spirit"] == -13


def test_boot_upgrades_keep_movement_speed(client):
    boots = {"base": "Studded Boots", "rarity": "rare", "mods": ["25% increased Movement Speed", "+119 to maximum Life"]}
    q = client.post("/v1/upgrades/query", json={"league": "Standard", "item": boots, "goal": "all", "gain": 0.05}).json()["query"]["query"]
    f = {x["id"]: x["value"]["min"] for g in q["stats"] if g["type"] == "and" for x in g["filters"]}
    assert f["pseudo.pseudo_increased_movement_speed"] == 25
    slow = client.post("/v1/upgrades/query", json={"league": "Standard", "item": {**boots, "mods": ["+119 to maximum Life"]}, "goal": "life", "gain": 0.05}).json()["query"]["query"]
    f2 = {x["id"]: x["value"]["min"] for g in slow["stats"] if g["type"] == "and" for x in g["filters"]}
    assert f2["pseudo.pseudo_increased_movement_speed"] == 10


def test_upgrades_keep_skill_levels():
    from app import main
    bow = {"base": "Bloodstone Amulet", "rarity": "rare", "mods": ["+2 to Level of all Projectile Skills", "+60 to maximum Life"]}
    q = main.upgrades.build(bow, "all", 0.05, None, True, index=main.stats)["query"]["query"]
    lv = [g for g in q["stats"] if g["type"] == "count" and any("Level" in str(f) or f["value"]["min"] == 2 for f in g["filters"])]
    assert lv and all(f["value"]["min"] == 2 for f in lv[0]["filters"])
    plain = main.upgrades.build({**bow, "mods": ["+60 to maximum Life"]}, "all", 0.05, None, True, index=main.stats)["query"]["query"]
    assert not [g for g in plain["stats"] if g["type"] == "count"]


def test_quality_multiplies_like_the_game():
    """Checked against Path of Building and real trade listings: quality is its own multiplier, not part of
    "% increased". Adding it put armour up to 8% and weapon DPS up to 15% under the real figure."""
    from app import upgrades
    from app.stats import weapon_pdps
    # Beast Salvation, Woven Cap (296 evasion): 37% + 54% increased, 20% quality -> Path of Building says 678
    cap = upgrades.item_stats("Woven Cap", ["Fractured: 37% increased Evasion Rating", "54% increased Evasion Rating"], 20)
    assert cap["ev"] == 678
    # Trarthan Cannon (53-123, 1.4 attacks/s) with 388% increased + a 36% rune at 20% quality lists 333-773 = 774 DPS
    line = lambda s, *n: {"line": s, "nums": list(n), "value": n[0]}
    assert abs(weapon_pdps("Trarthan Cannon", [line("388% increased Physical Damage", 388), line("36% increased Physical Damage", 36)], 20) - 774.2) < 3


def test_weapon_search_counts_rune_damage(client):
    xbow = {"base": "Piercing Crossbow", "rarity": "rare", "quality": 20, "mods": ["106% increased Physical Damage", "19% increased Attack Speed"]}
    pd = lambda it: client.post("/v1/query", json={"league": "Standard", "item": it}).json()["strict"]["query"]["filters"]["equipment_filters"]["filters"]["pdps"]["min"]
    plain, runed = pd(xbow), pd({**xbow, "rmods": ["36% increased Physical Damage", "Bonded: 40% increased effect of Fully Broken Armour"]})
    assert runed > plain * 1.1


def test_upgrades_search_strongest_of_the_same_armour_type(client):
    """Vexmora's evasion helmet (84 life, 25% res): the cheapest-first search returned ten 1 ex helmets out of
    10 000, most of them energy shield tiaras and armour helms. Now: evasion only, strongest first, within budget."""
    hood = {"base": "Leatherbound Hood", "rarity": "rare", "quality": 20, "mods": ["Fractured: +41 to Evasion Rating", "51% increased Evasion Rating",
            "+84 to maximum Life", "+25% to Fire Resistance"]}
    r = client.post("/v1/upgrades/query", json={"league": "Standard", "item": hood, "goal": "all", "gain": 0.05, "budget_ex": 1500}).json()
    eq = r["query"]["query"]["filters"]["equipment_filters"]["filters"]
    assert eq["ar"] == {"max": 0} and eq["es"] == {"max": 0} and eq["ev"]["min"] == int(r["now"]["ev"] * 0.7) and r["kept"] == ["ev"]
    assert r["query"]["sort"] == {"statgroup.0": "desc"} and r["query"]["query"]["stats"][0]["type"] == "weight"
    # three forms of the search, best first: runes left out, the trade site's totals, cheapest first
    assert [x["mode"] for x in r["alts"]] == ["bare", "best", "cheap"] and r["alts"][0]["query"] == r["query"]
    ids = [f["id"] for f in r["query"]["query"]["stats"][0]["filters"]]
    assert "explicit.stat_3299347043" in ids and not any(i.startswith(("pseudo.", "rune.")) for i in ids)
    best, cheap = r["alts"][1]["query"], r["alts"][2]["query"]
    assert best["sort"] == {"statgroup.0": "desc"} and best["query"]["stats"][0]["filters"][0]["id"] == "pseudo.pseudo_total_life"
    assert cheap["sort"] == {"price": "asc"} and cheap["query"] == best["query"]
    life = client.post("/v1/upgrades/query", json={"league": "Standard", "item": hood, "goal": "life", "gain": 0.05}).json()
    assert life["alts"][1]["query"]["sort"] == {"stat.pseudo.pseudo_total_life": "desc"}
    lq = life["query"]["query"]["stats"]
    assert lq[0]["type"] == "weight" and lq[0]["value"]["min"] == life["target"] and life["query"]["sort"] == {"statgroup.0": "desc"}
    assert all(f["id"] != "pseudo.pseudo_total_life" for g in lq for f in g["filters"])                    # replaced, not doubled
    assert any(f["id"] == "pseudo.pseudo_total_resistance" for g in lq for f in g["filters"])              # keep-res stays
    ev = client.post("/v1/upgrades/query", json={"league": "Standard", "item": hood, "goal": "ev", "gain": 0.1}).json()
    f = ev["query"]["query"]["filters"]["equipment_filters"]["filters"]
    assert ev["query"]["sort"] == {"ev": "desc"} and f["ev"]["min"] == ev["target"] > ev["current"] and f["ar"] == {"max": 0}
    # any armour type on request; rings have no armour type
    free = client.post("/v1/upgrades/query", json={"league": "Standard", "item": hood, "goal": "all", "same_type": False}).json()
    assert "equipment_filters" not in free["query"]["query"]["filters"]
    ring = client.post("/v1/upgrades/query", json={"league": "Standard", "item": {"base": "Gold Ring", "mods": ["+120 to maximum Life"]}, "goal": "all"}).json()
    assert "equipment_filters" not in ring["query"]["query"]["filters"] and ring["kept"] == []


def test_upgrades_count_implicits_but_never_rune_life_or_res(client):
    """A Sapphire Ring's +25% cold implicit was left off the equipped item but counted on every listing, so equal
    items looked like upgrades. Runes are the opposite case: +75 life or +18% res per socket that the buyer can
    socket into their own item, so they count on neither side."""
    ring = {"base": "Sapphire Ring", "rarity": "rare", "mods": ["+60 to maximum Life"]}
    twin = {"iid": "a", "base": "Sapphire Ring", "div": 1, "mods": {"i": ["+25% to [Resistances|Cold Resistance]"], "e": ["+60 to maximum [Life]"],
            "r": ["+150 to maximum [Life]", "+18% to [Resistances|Fire Resistance]", "[ShamanOnlyMods|Bonded]: +20 to maximum [Life]"]}}
    sc = lambda it: client.post("/v1/upgrades/score", json={"item": it, "goal": "all", "listings": [twin]}).json()["scores"][0]
    assert sc(ring)["gain"] == 0                                                   # old import: explicit mods only, both sides
    assert sc({**ring, "imp": ["+25% to Cold Resistance"]})["gain"] == 0           # same item: no gain, whatever its runes
    assert sc({**ring, "imp": []})["gain"] == 25                                   # a ring base without the implicit: the listing's counts
    assert sc({**ring, "imp": ["+25% to Cold Resistance"], "rmods": ["+18% to Fire Resistance"]})["gain"] == 0
    q = client.post("/v1/upgrades/query", json={"league": "Standard", "item": {**ring, "imp": ["+25% to Cold Resistance"], "rmods": ["+18% to Fire Resistance"]}, "goal": "all", "gain": 0.1}).json()
    assert q["current"] == 85 and q["whole"] is True
    # runes do count where the trade site's own figures include them: an Iron Rune's "% increased" evasion
    hood = {"base": "Woven Cap", "rarity": "rare", "quality": 20, "mods": ["54% increased Evasion Rating"], "imp": []}
    from app import upgrades
    assert upgrades.equipped({**hood, "rmods": ["18% increased Armour, Evasion and Energy Shield"]})["ev"] > upgrades.equipped(hood)["ev"]


HOOD = {"base": "Woven Cap", "rarity": "rare", "quality": 20, "mods": ["Fractured: 37% increased Evasion Rating", "54% increased Evasion Rating",
        "+38% to Fire Resistance", "+37% to Lightning Resistance", "+120 to maximum Life"]}
# the same mods on a ring: no armour type, so the armour trial ("defs") leaves it alone
BAND = {**HOOD, "base": "Gold Ring"}


def test_armour_mods_use_the_local_stat(client):
    """An evasion helmet's "% increased Evasion Rating" is the trade site's "(Local)" stat. Searched as the global
    one (jewellery only) it matched nothing and used up the search's one allowed miss."""
    r = client.post("/v1/query", json={"league": "Standard", "item": HOOD}).json()
    ids = [f["id"] for g in r["strict"]["query"]["stats"] for f in g["filters"]]
    assert "explicit.stat_124859000" in ids and "fractured.stat_124859000" in ids and "explicit.stat_2106365538" not in ids
    # jewellery keeps the global stat
    ring = client.post("/v1/query", json={"league": "Standard", "item": {"base": "Gold Ring", "mods": ["24% increased Evasion Rating", "+60 to maximum Life"]}}).json()
    rid = [f["id"] for g in ring["strict"]["query"]["stats"] for f in g["filters"]]
    assert "explicit.stat_2106365538" in rid and "explicit.stat_124859000" not in rid


def test_rares_are_compared_within_their_armour_type(client):
    r = client.post("/v1/query", json={"league": "Standard", "item": HOOD}).json()
    for name in ("strict", "loose", "ceil"):
        assert r[name]["query"]["filters"]["equipment_filters"]["filters"] == {"ar": {"max": 0}, "ev": {"min": 1}, "es": {"max": 0}}, name
    assert r["filters"][0]["type"] and "evasion" in r["filters"][0]["text"]
    # the armour type is part of the price key: an evasion helmet's price isn't shared with an energy shield one's
    tiara = client.post("/v1/query", json={"league": "Standard", "item": {**HOOD, "base": "Sorcerous Tiara", "mods": HOOD["mods"][2:]}}).json()
    cap = client.post("/v1/query", json={"league": "Standard", "item": {**HOOD, "mods": HOOD["mods"][2:]}}).json()
    assert tiara["key"] != cap["key"] and tiara["strict"]["query"]["filters"]["equipment_filters"]["filters"]["es"] == {"min": 1}
    # rings and weapons have no armour type
    ring = client.post("/v1/query", json={"league": "Standard", "item": {"base": "Gold Ring", "mods": ["+60 to maximum Life"]}}).json()
    assert "equipment_filters" not in ring["strict"]["query"]["filters"]
    xbow = client.post("/v1/query", json={"league": "Standard", "item": {**CROSSBOW, "quality": 20}}).json()
    assert list(xbow["strict"]["query"]["filters"]["equipment_filters"]["filters"]) == ["pdps"]


def test_as_good_as_yours_search(client):
    """The top of the price range: every searched mod required at its full roll."""
    r = client.post("/v1/query", json={"league": "Standard", "item": HOOD}).json()
    c = r["ceil"]["query"]["stats"]
    assert all(g["type"] in ("and", "count") and (g["type"] == "and" or g["value"]["min"] == 1) for g in c)
    mins = {f["id"]: f["value"]["min"] for g in c for f in g["filters"]}
    assert mins["pseudo.pseudo_total_life"] == 120 and mins["pseudo.pseudo_total_elemental_resistance"] == 75 and mins["explicit.stat_124859000"] == 91
    strict = {f["id"]: f["value"]["min"] for g in r["strict"]["query"]["stats"] for f in g["filters"]}
    assert strict["pseudo.pseudo_total_life"] == 96
    xbow = client.post("/v1/query", json={"league": "Standard", "item": {**CROSSBOW, "quality": 20}}).json()
    assert xbow["ceil"]["query"]["filters"]["equipment_filters"]["filters"]["pdps"]["min"] > xbow["strict"]["query"]["filters"]["equipment_filters"]["filters"]["pdps"]["min"]


def test_shared_price_carries_its_evidence(client):
    """Confidence needs more than a count: how many listings stand at the price, how many matched in all, and
    what an item at least as good costs."""
    key = client.post("/v1/query", json={"league": "Standard", "item": HOOD}).json()["key"]
    client.post("/v1/prices", json={"key": key, "league": "Standard", "prices": [0.2, 1, 1, 1.2, 1.4, 3, 5], "total": 240, "ceil": [4, 6], "ctotal": 2})
    c = client.post("/v1/query", json={"league": "Standard", "item": HOOD}).json()["cached"]
    assert c["div"] == 1 and c["wall"] == 4 and c["seen"] == 7 and c["total"] == 240 and c["ceil"] == {"div": 4, "total": 2}
    # an old helper sends prices only: no ceiling claimed
    k2 = client.post("/v1/query", json={"league": "Standard", "item": {**HOOD, "mods": HOOD["mods"][2:]}}).json()["key"]
    client.post("/v1/prices", json={"key": k2, "league": "Standard", "prices": [1, 2]})
    c2 = client.get(f"/v1/prices/{k2}", params={"league": "Standard"}).json()
    assert "ceil" not in c2 and c2["total"] is None and c2["wall"] == 1
    # the search ran and found nothing as good
    client.post("/v1/prices", json={"key": k2, "league": "Standard", "prices": [1, 2], "ceil": [], "ctotal": 0})
    assert client.get(f"/v1/prices/{k2}", params={"league": "Standard"}).json()["ceil"] == {"div": None, "total": 0}


def test_listings_that_leave_are_counted(client):
    """Seen in one pricing search, missing from the next although cheap enough to still be in it: bought, taken
    down or re-priced. Listings merely pushed out by cheaper ones don't count."""
    key = client.post("/v1/query", json={"league": "Standard", "item": HOOD}).json()["key"]
    L = lambda i, d: {"iid": f"id{i}", "base": "Woven Cap", "div": d, "mods": {"e": ["+120 to maximum [Life]"]}}
    post = lambda ls, mode="strict": client.post("/v1/market", json={"league": "Standard", "base": "Woven Cap", "grp": "S" + str(len(ls)), "key": key, "mode": mode, "listings": ls}).json()
    assert post([L(1, 1), L(2, 1.2), L(3, 2), L(4, 5)])["gone"] == 0
    # 1 and 3 left; 4 (5 div) is above this run's dearest listing (3 div): it may just have been pushed out
    assert post([L(2, 1.2), L(5, 1.5), L(6, 3)])["gone"] == 2
    left = client.post("/v1/query", json={"league": "Standard", "item": HOOD}).json()["left"]
    assert left["n"] == 2 and left["div"] == 1.5
    # another search form for the same item keeps its own list
    assert post([L(9, 1)], mode="loose")["gone"] == 0
    # without a key (upgrade searches aren't cheapest-first) nothing is tracked
    assert client.post("/v1/market", json={"league": "Standard", "base": "Woven Cap", "grp": "U", "listings": [L(7, 1)]}).json()["gone"] == 0


def test_demand_is_learned_from_worn_gear_against_a_plain_sample_of_listings(client, monkeypatch):
    """A mod far more common on gear players wear than on gear for sale is wanted; the reverse is unwanted.
    Recording worn gear is off unless COST_LEARN_WORN=1 (it waits for the privacy page that describes it)."""
    import app.main as main
    Lg = "Standard"
    boots = lambda i, extra: {"base": "Drakeskin Boots", "rarity": "rare", "mods": [f"+{60 + i} to maximum Life", f"+{20 + i % 9}% to Fire Resistance"] + extra}
    q = lambda it: client.post("/v1/query", json={"league": Lg, "item": it}).json()
    q(boots(0, ["30% increased Movement Speed"]))
    assert main.market.db.execute("select count(*) from worn").fetchone()[0] == 0          # off by default
    monkeypatch.setattr(main, "LEARN_WORN", True)
    for i in range(30):          # 30 worn boots: 27 have movement speed, 3 have light radius
        q(boots(i, ["30% increased Movement Speed"] if i < 27 else ["15% increased Light Radius"]))
    q(boots(0, ["30% increased Movement Speed"]))                                           # the same item again: not counted twice
    client.post("/v1/query/batch", json={"league": Lg, "items": [boots(1, ["30% increased Movement Speed"]), {"base": "Drakeskin Boots", "rarity": "unique", "name": "X", "mods": ["a", "b"]}]})
    assert main.market.db.execute("select count(*) from worn").fetchone()[0] == 30
    assert json.loads(main.market.db.execute("select mods from worn limit 1").fetchone()[0])[0].count("#") >= 1   # mod types only: no rolls
    # for sale (a plain sample, grp "sample-..."): 50 boots, 10 with movement speed, 30 with light radius
    ls = lambda a, b: [{"iid": f"s{i}", "base": "Drakeskin Boots", "div": 1 + i, "mods": {"e": ["+70 to maximum [Life]"] + (["25% increased [MovementSpeed|Movement Speed]"] if i < 10 else []) + (["12% increased Light Radius"] if i >= 20 else [])}} for i in range(a, b)]
    for a in (0, 25):
        client.post("/v1/market", json={"league": Lg, "base": "Drakeskin Boots", "grp": f"sample-{a}", "listings": ls(a, a + 25)})
    # listings a pricing search returned don't count as "for sale" here: they were chosen for sharing the item's mods
    client.post("/v1/market", json={"league": Lg, "base": "Drakeskin Boots", "grp": "S1", "listings": [{**x, "iid": "p" + x["iid"]} for x in ls(0, 10)]})
    main.market.learn()
    d = {x["mod"]: x for x in client.get("/v1/market/learned", params={"league": Lg}).json()["demand"]}
    ms, lr = d["#% increased Movement Speed"], d["#% increased Light Radius"]
    assert ms["worn"] == 0.9 and ms["listed"] == 0.2 and ms["verdict"] == "wanted" and ms["n_listed"] == 50
    assert lr["worn"] == 0.1 and lr["listed"] == 0.6 and lr["verdict"] == "unwanted"
    assert d["# to maximum Life"]["verdict"] == "normal"                                    # on everything, worn or not
    assert main.market.demand(Lg, "armour.boots", "#% increased Movement Speed") == "wanted"
    assert main.market.demand(Lg, "armour.gloves", "#% increased Movement Speed") is None   # nothing known about gloves


def test_wanted_mods_are_searched_first_and_never_dropped_as_filler(client, monkeypatch):
    import app.main as main
    Lg = "Standard"
    it = {"base": "Drakeskin Boots", "rarity": "rare", "mods": ["+80 to maximum Life", "+30% to Fire Resistance", "30% increased Movement Speed", "15% increased Light Radius"]}
    before = client.post("/v1/query", json={"league": Lg, "item": it}).json()
    assert any("Light Radius" in f["text"] and f.get("skip") for f in before["filters"])    # hand-made list: filler
    main.market.dem = {Lg: {"armour.boots": {"#% increased Light Radius": (0.6, 0.1, 5.5)}}}
    after = client.post("/v1/query", json={"league": Lg, "item": it}).json()
    lr = next(f for f in after["filters"] if "Light Radius" in f["text"])
    assert not lr.get("skip")                                                               # players wear it: searched
    main.market.dem = {Lg: {"armour.boots": {"#% increased Light Radius": (0.02, 0.3, 0.1)}}}
    assert any("Light Radius" in f["text"] and f.get("skip") for f in client.post("/v1/query", json={"league": Lg, "item": it}).json()["filters"])


def test_trial_search_changes_only_reach_the_testing_sites(client, monkeypatch):
    """costofexile.com keeps the proven search; beta. and dev. get the changes being tried, with a second key for
    the prices a trial rule decides."""
    import app.main as main, app.stats as S
    ask = lambda origin: client.post("/v1/query", json={"league": "Standard", "item": BAND}, headers={"Origin": origin} if origin else {}).json()
    live = ask("https://costofexile.com")
    monkeypatch.setattr(S, "EXPERIMENTS", {})
    assert ask("https://beta.costofexile.com")["key"] == live["key"]            # nothing on trial: same search, same key
    assert client.get("/v1/experiments", headers={"Origin": "https://beta.costofexile.com"}).json() == {"on": False, "trials": {}, "live": []}
    assert ask("https://beta.costofexile.com")["key_trial"] is None
    monkeypatch.setitem(S.EXPERIMENTS, "tight", "example trial")
    assert ask("https://costofexile.com")["key_trial"] is None and ask(None)["key_trial"] is None
    for origin in ("https://beta.costofexile.com", "https://dev.costofexile.com", "http://127.0.0.1:8431"):
        a = ask(origin)
        assert a["key"] == live["key"] and a["key_trial"] not in (None, live["key"]) and a["tight"], origin   # the item's key is the same everywhere
    evil = ask("https://beta.costofexile.com.evil.example")
    assert evil["key_trial"] is None and evil["tight"] is None
    assert client.get("/v1/experiments", headers={"Origin": "https://beta.costofexile.com"}).json()["on"] is True


def test_tight_search_is_a_trial_for_deep_markets(client):
    """Every searched mod required at 90% of its roll: offered only to the testing sites, with the listing count
    from which to use it. costofexile.com doesn't get it."""
    ask = lambda origin, item=BAND: client.post("/v1/query", json={"league": "Standard", "item": item}, headers={"Origin": origin}).json()
    live, beta = ask("https://costofexile.com"), ask("https://beta.costofexile.com")
    assert live["tight"] is None and live["tight_from"] is None
    assert beta["tight_from"] == 300 and beta["strict"] == live["strict"] and beta["key"] == live["key"] and beta["key_trial"]
    groups = beta["tight"]["query"]["stats"]
    assert all(g["type"] == "and" or g["value"]["min"] == 1 for g in groups)            # nothing may be missed
    mins = {f["id"]: f["value"]["min"] for g in groups for f in g["filters"]}
    assert mins["pseudo.pseudo_total_life"] == 108 and mins["pseudo.pseudo_total_elemental_resistance"] == 67   # 90% of 120 and 75
    assert beta["tight"]["query"]["filters"].get("equipment_filters") == beta["strict"]["query"]["filters"].get("equipment_filters")
    # a key mod keeps its tier cap; a weapon asks for 93% of its DPS
    boots = ask("https://beta.costofexile.com", {"base": "Drakeskin Boots", "rarity": "rare", "mods": ["25% increased Movement Speed", "+80 to maximum Life", "+30% to Fire Resistance"]})
    ms = next(f["value"] for g in boots["tight"]["query"]["stats"] for f in g["filters"] if f["value"].get("max"))
    assert ms == {"min": 25, "max": 28}
    xbow = ask("https://beta.costofexile.com", {**CROSSBOW, "quality": 20})
    p = lambda q: q["query"]["filters"]["equipment_filters"]["filters"]["pdps"]["min"]
    assert p(xbow["strict"]) < p(xbow["tight"]) < p(xbow["ceil"])
    batch = client.post("/v1/query/batch", json={"league": "Standard", "items": [BAND]}, headers={"Origin": "https://beta.costofexile.com"}).json()["items"][0]
    assert batch["tight"] and batch["tight_from"] == 300


def test_feedback_is_stored_for_the_owner_and_never_readable_back(client):
    import app.main as main
    send = lambda **k: client.post("/v1/feedback", json={"message": "The boots price looks far too high.", **k})
    assert send(page="/character.html", contact="player@example.com", context="HC · helper 1.0.4").json() == {"ok": True}
    row = main.feedback.db.execute("select page, message, contact, context, sent from feedback").fetchall()
    assert row == [("/character.html", "The boots price looks far too high.", "player@example.com", "HC · helper 1.0.4", None)]
    assert [c[1] for c in main.feedback.db.execute("pragma table_info(feedback)")] == ["id", "at", "page", "message", "contact", "context", "sent"]   # nothing about the sender
    assert send(website="http://spam.example").json() == {"ok": True}            # bots fill the hidden field: thanked, not kept
    assert send(contact="not an address").status_code == 400
    assert client.post("/v1/feedback", json={"message": "hi"}).status_code == 422   # too short to be feedback
    assert client.post("/v1/feedback", json={"message": "line one\nline two\x00\x07 end"}).status_code == 200
    assert main.feedback.db.execute("select count(*), max(message) from feedback").fetchone() == (2, "line one\nline two end")
    assert client.get("/v1/feedback").status_code == 405                           # no way to read messages over the internet
    assert send().status_code == 200 and send().status_code == 429                 # 5 an hour per visitor


def test_a_trial_price_stays_on_the_testing_sites_and_a_plain_one_is_shared(client):
    """A price the plain main search decided is the same everywhere: stored under the item's key from any site.
    One a trial rule decided (tighter or wider search) goes under key_trial, which costofexile.com never reads.
    A testing site doesn't reuse a shared price that a trial rule would have changed."""
    import app.main as main
    B, Lv = {"Origin": "https://beta.costofexile.com"}, {"Origin": "https://costofexile.com"}
    ask = lambda h: client.post("/v1/query", json={"league": "Standard", "item": BAND}, headers=h).json()
    post = lambda h, **k: client.post("/v1/prices", json={"league": "Standard", **k}, headers=h)
    q = ask(B)
    assert ask(Lv)["widen_below"] is None
    # the main search matched 40 on beta: a plain result, shared with the live site
    assert post(B, key=q["key"], prices=[1.0, 1.1, 1.2], total=40, mode="strict", first=40, cat="armour.helmet").status_code == 204
    assert main.prices.db.execute("select cat from runs").fetchall() == [("armour.helmet",)]
    assert ask(Lv)["cached"]["div"] == 1.0 and ask(B)["cached"]["div"] == 1.0
    # the tighter search decided a price on beta: beta sees it, live keeps the shared one
    assert post(B, key=q["key_trial"], prices=[3.0, 3.1, 3.2], total=25, mode="tight", first=5000, trial=True).status_code == 204
    assert ask(B)["cached"]["div"] == 3.0 and ask(Lv)["cached"]["div"] == 1.0
    # a shared price a trial rule would have changed (5000 matches: tighten) isn't reused on beta
    main.prices.db.execute("delete from contrib"); main.prices.db.commit()
    for total in (5000,):
        post(Lv, key=q["key"], prices=[2.0, 2.1, 2.2], total=total, mode="strict", first=total)
        assert ask(Lv)["cached"]["div"] == 2.0 and ask(B)["cached"] is None, total
    post(Lv, key=q["key"], prices=[2.0, 2.1, 2.2])                          # an older page: no count, so not reused either
    assert ask(B)["cached"] is None
    rows = main.prices.db.execute("select mode, total, first, n, div, wall, trial from runs order by at").fetchall()
    assert rows[0] == ("strict", 40, 40, 3, 1.0, 3, 0) and rows[1] == ("tight", 25, 5000, 3, 3.0, 3, 1) and len(rows) == 4   # the record behind the report
    assert post(B, key=q["key"], prices=[1.0], mode="made-up").status_code == 422


def test_jewels_match_every_mod_on_the_testing_sites(client):
    """A jewel is its exact combination of mods: all of them, then all but one, and no widest search."""
    jewel = {"base": "Emerald", "rarity": "rare", "mods": ["+120 to maximum Life", "+38% to Fire Resistance", "54% increased Evasion Rating", "+30% to Cold Resistance"]}
    ask = lambda o, it=jewel: client.post("/v1/query", json={"league": "Standard", "item": it}, headers={"Origin": o}).json()
    live, beta = ask("https://costofexile.com"), ask("https://beta.costofexile.com")
    if live["category"] != "jewel":
        import pytest; pytest.skip("the sample data has no jewel base")
    count = lambda q: next(g for g in q["query"]["stats"] if g["type"] == "count")
    n = len(count(live["strict"])["filters"])
    assert count(live["strict"])["value"]["min"] == n - 1                      # live: may miss one
    assert count(beta["strict"])["value"]["min"] == n                          # beta: every mod
    assert count(beta["loose"])["value"]["min"] == n - 1 and beta["widest"] is None
    assert beta["key"] != live["key"]
    hood = ask("https://beta.costofexile.com", BAND), ask("https://costofexile.com", BAND)
    assert hood[0]["strict"] == hood[1]["strict"]                              # other items: unchanged


def test_fair_price_rule_is_a_trial():
    """Cheapest when it sits within the market, the median when it is far below it."""
    from app.cache import cheap_end, wall
    assert cheap_end([1, 6, 9]) == 6 == cheap_end([1, 6, 9], fair=True)       # one bait listing: both rules skip it
    assert cheap_end([0.0346, 1, 6, 9]) == 1                                   # the old rule skips only one
    assert cheap_end([0.0346, 1, 6, 9], fair=True) == 3.5
    assert cheap_end([2, 2, 15], fair=True) == 2                               # the cheapest is the market
    assert cheap_end([0.44, 0.44, 0.45, 0.53, 1, 1, 1], fair=True) == 0.44
    assert cheap_end([0.0085, 0.0085, 0.0141, 0.0141, 0.0141, 0.0254], fair=True) == 0.0085   # a deep market's floor stays the price
    assert cheap_end([0.22, 1, 1, 1.55, 2], fair=True) == 1 == cheap_end([0.22, 1, 1, 1.55, 2])
    assert cheap_end([1, 1.2, 6, 9, 10], fair=True) == 1                       # two agreeing cheap listings are the market
    assert cheap_end([1, 1.6, 6, 9, 10], fair=True) == 6                       # 1.6 doesn't agree with 1: a lone listing
    assert cheap_end([0.03, 1, 1.1, 6, 9], fair=True) == 1.1
    assert cheap_end([0.007, 0.03], fair=True) == 0.007                        # two listings: no market to compare with
    assert wall([1, 6, 9], fair=True) == 2


def test_cached_price_follows_the_asking_sites_rule(client):
    B, Lv = {"Origin": "https://beta.costofexile.com"}, {"Origin": "https://costofexile.com"}
    ask = lambda h: client.post("/v1/query", json={"league": "Standard", "item": BAND}, headers=h).json()
    q = ask(Lv)
    client.post("/v1/prices", json={"league": "Standard", "key": q["key"], "prices": [0.03, 1, 6, 9], "total": 40, "mode": "strict", "first": 40}, headers=Lv)
    assert ask(Lv)["cached"]["div"] == 1 and ask(Lv)["fair"] is False
    assert ask(B)["cached"]["div"] == 3.5 and ask(B)["fair"] is True


def test_widen_trial_loosens_by_one_mod_only(client):
    """Fewer than 8 matches: the testing sites try a search that may miss one more mod (never half of them).
    Items with 4+ searched mods; key mods stay required; jewels and 3-mod items are left alone."""
    it = {"base": "Gold Ring", "rarity": "rare", "mods": ["54% increased Evasion Rating", "+38% to Fire Resistance", "+120 to maximum Life", "+150 to Accuracy Rating", "+60 to maximum Energy Shield"]}
    ask = lambda o, item=it: client.post("/v1/query", json={"league": "Standard", "item": item}, headers={"Origin": o}).json()
    live, beta = ask("https://costofexile.com"), ask("https://beta.costofexile.com")
    count = lambda q: next(g for g in q["query"]["stats"] if g["type"] == "count")
    n = len(count(beta["strict"])["filters"])
    assert n >= 4 and beta["strict"] == live["strict"] and beta["key"] == live["key"]
    assert count(beta["strict"])["value"]["min"] == n - 1 and count(beta["loose"])["value"]["min"] == n - 2
    assert len(count(beta["loose"])["filters"]) == n                             # the same mods, one more may be missing
    assert (beta["widen_below"], beta["widen_max"]) == (8, 300) and live["widen_below"] is None and live["loose"] != beta["loose"]
    boots = ask("https://beta.costofexile.com", {"base": "Drakeskin Boots", "rarity": "rare", "mods": ["25% increased Movement Speed", "+80 to maximum Life", "+30% to Fire Resistance", "+150 to Accuracy Rating", "+60 to maximum Energy Shield", "30% increased Evasion Rating"]})
    assert any(g["type"] == "and" and g["filters"][0]["value"].get("max") == 28 for g in boots["loose"]["query"]["stats"])   # movement speed still required
    assert ask("https://beta.costofexile.com", BAND)["widen_below"] is None       # 3 searched mods: no step to take


def test_keep_trial_holds_a_flask_price_for_a_week(client):
    """Trial "keep": on a testing site a flask or charm priced in the last 7 days isn't searched again; the live
    site, and every other kind of item, still wants a price from the last day."""
    import time
    import app.main as main
    B, Lv = {"Origin": "https://beta.costofexile.com"}, {"Origin": "https://costofexile.com"}
    FLASK = {"base": "Ultimate Life Flask", "rarity": "magic", "mods": []}
    ask = lambda h, item: client.post("/v1/query", json={"league": "Standard", "item": item}, headers=h).json()
    post = lambda key, cat: client.post("/v1/prices", json={"league": "Standard", "key": key, "prices": [1.0, 1.1, 1.2], "total": 40, "mode": "strict", "first": 40, "cat": cat}, headers=Lv)
    f, h = ask(Lv, FLASK), ask(Lv, BAND)
    assert f["category"] == "flask.life"
    assert post(f["key"], "flask.life").status_code == 204 and post(h["key"], "armour.helmet").status_code == 204
    assert ask(Lv, FLASK)["cached"] and ask(B, FLASK)["cached"] and ask(Lv, BAND)["cached"]
    main.prices.db.execute("update contrib set at = ?", (time.time() - 3 * 86400,))      # three days pass
    assert ask(B, FLASK)["cached"]["div"] == 1.0
    assert ask(Lv, FLASK)["cached"] is None and ask(Lv, BAND)["cached"] is None and ask(B, BAND)["cached"] is None
    assert main.prices.prune() == 0                                                      # and upkeep keeps the week
    main.prices.db.execute("update contrib set at = ?", (time.time() - 8 * 86400,))
    assert ask(B, FLASK)["cached"] is None and main.prices.prune() == 2


def test_armour_is_searched_by_its_defences_on_the_testing_sites(client):
    """Trial "defs": armour is searched by how much armour / evasion / energy shield it has (as weapons are by DPS),
    and its defence mods drop out of the mod filters. Every site is told the item's own figures, to show them."""
    ask = lambda o, it=HOOD: client.post("/v1/query", json={"league": "Standard", "item": it}, headers={"Origin": o}).json()
    live, beta = ask("https://costofexile.com"), ask("https://beta.costofexile.com")
    eq = lambda r, name: r[name]["query"]["filters"]["equipment_filters"]["filters"]
    ids = lambda r, name: {f["id"] for g in r[name]["query"]["stats"] for f in g["filters"]}
    # a 296-evasion cap with 91% increased evasion and 20% quality: 678
    assert live["own"] == beta["own"] == {"ev": 678}
    assert eq(live, "strict") == {"ar": {"max": 0}, "ev": {"min": 1}, "es": {"max": 0}} and "explicit.stat_124859000" in ids(live, "strict")
    assert eq(beta, "strict") == {"ar": {"max": 0}, "ev": {"min": 576}, "es": {"max": 0}}          # 85%
    assert eq(beta, "loose")["ev"] == {"min": 508} and eq(beta, "ceil")["ev"] == {"min": 678}      # 75%, and all of it
    assert "explicit.stat_124859000" not in ids(beta, "strict") | ids(beta, "ceil")                # the evasion mod is in the total
    assert ids(beta, "strict") == {"pseudo.pseudo_total_life", "pseudo.pseudo_total_elemental_resistance"}
    shown = [f for f in beta["filters"] if f.get("def")]
    assert shown == [{"text": "678 evasion (at 20% quality)", "min": 576, "pseudo": False, "level": False, "def": True}] and not [f for f in live["filters"] if f.get("def")]
    assert beta["key"] != live["key"]
    # the same mods on a base with less evasion is a different item: its price isn't shared
    low = ask("https://beta.costofexile.com", {**HOOD, "mods": HOOD["mods"][1:]})
    assert low["own"]["ev"] < 678 and low["key"] != beta["key"]
    batch = client.post("/v1/query/batch", json={"league": "Standard", "items": [HOOD, BAND]}, headers={"Origin": "https://costofexile.com"}).json()["items"]
    assert batch[0]["own"] == {"ev": 678} and batch[1]["own"] is None
    # an item at lower quality shows its own figure, and is searched as the trade site lists it (at 20%)
    raw = ask("https://beta.costofexile.com", {**HOOD, "quality": 0})
    assert raw["own"] == {"ev": 565} and eq(raw, "strict")["ev"] == {"min": 576}
    # upgrade cards are told each listing's defences
    s = client.post("/v1/upgrades/score", json={"item": HOOD, "goal": "life", "listings": [{"iid": "a", "base": "Woven Cap", "div": 1, "mods": {"e": ["+130 to maximum Life"]}, "ext": {"ev": 900}}]}).json()["scores"][0]
    assert s["defs"] == {"ev": 900}


def test_own_defences_for_items_without_a_search(client):
    """Uniques aren't searched, so the page asks for their armour / evasion / energy shield on its own."""
    tiara = {"base": "Sorcerous Tiara", "rarity": "unique", "name": "Some Crown", "quality": 20, "mods": ["+40 to maximum Energy Shield", "100% increased Energy Shield"]}
    r = client.post("/v1/own", json={"items": [HOOD, BAND, tiara]}).json()["own"]
    from app.stats import DEFENCES
    base = DEFENCES["Sorcerous Tiara"][2]
    assert r[0] == {"ev": 678} and r[1] is None and r[2] == {"es": round((base + 40) * 2 * 1.2)}


def test_life_res_es_counts_an_armour_pieces_whole_energy_shield(client):
    """"Life + Res + ES": a 300 ES coat with more life is no upgrade over a 1500 ES one. The search still goes by
    the mods' sum (what the trade site's totals hold); the score counts all the energy shield."""
    coat = {"base": "Sorcerous Tiara", "rarity": "rare", "quality": 20, "imp": [], "mods": ["+60 to maximum Life", "+40 to maximum Energy Shield", "150% increased Energy Shield"]}
    import app.main as main
    now = main.upgrades.equipped(coat)
    assert now["es"] > 100 and now["esp"] == now["es"] and now["all"] == 60 + now["es"] and now["allm"] == 100
    q = client.post("/v1/upgrades/query", json={"league": "Standard", "item": coat, "goal": "all", "gain": 0.05}).json()
    assert q["current"] == now["all"] and q["target"] == 105                      # searched by the mods: 100 + 5%
    lst = lambda iid, life, es: {"iid": iid, "base": "Sorcerous Tiara", "div": 1, "mods": {"e": [f"+{life} to maximum Life"]}, "ext": {"es": es}}
    low, high = client.post("/v1/upgrades/score", json={"item": coat, "goal": "all", "listings": [lst("a", 120, now["es"] - 150), lst("b", 70, now["es"] + 200)]}).json()["scores"]
    assert low["gain"] == 60 - 150 and low["diff"]["esp"] == -150                 # +60 life, -150 ES: worse
    assert high["gain"] == 10 + 200 and high["diff"]["esp"] == 200
    # a ring has no energy shield of its own: only its mod counts
    ring = main.upgrades.equipped({"base": "Gold Ring", "rarity": "rare", "mods": ["+60 to maximum Life", "+40 to maximum Energy Shield"]})
    assert ring["esp"] == 40 and ring["all"] == 100


def test_promoted_trials_apply_on_the_live_site(client):
    """Every trial is promoted (2026-12-27): costofexile.com searches and prices exactly as the testing sites do."""
    import app.stats as S
    S.EXPERIMENTS["life"] = S.ALL["life"]          # (the fixture holds it back for the older tests)
    S.EXPERIMENTS["imp"] = S.ALL["imp"]
    assert S.LIVE == set(S.ALL) == {"tight", "widen", "jewel", "fair", "keep", "defs", "agree", "chaos", "charms", "life", "imp"}   # chaos, charms: promoted 2026-12-31
    ask = lambda o, it: client.post("/v1/query", json={"league": "Standard", "item": it}, headers={"Origin": o} if o else {}).json()
    before = ask("https://costofexile.com", HOOD)
    S.PROMOTED = S.LIVE
    jewel = {"base": "Emerald", "rarity": "rare", "mods": ["+120 to maximum Life", "+38% to Fire Resistance", "54% increased Evasion Rating", "+30% to Cold Resistance"]}
    flask = {"base": "Ultimate Life Flask", "rarity": "magic", "mods": []}
    for it in (HOOD, BAND, jewel, flask):
        live, beta, bare = ask("https://costofexile.com", it), ask("https://beta.costofexile.com", it), ask(None, it)
        assert live == beta == bare, it["base"]
    live = ask("https://costofexile.com", HOOD)
    assert live != before and live["fair"] is True and live["tight"] and live["key_trial"]
    assert live["strict"]["query"]["filters"]["equipment_filters"]["filters"]["ev"] == {"min": 576}
    e = client.get("/v1/experiments", headers={"Origin": "https://costofexile.com"}).json()
    assert e["on"] is True and e["live"] == sorted(S.LIVE)


def test_pobb_in_link_gives_its_build_code(client, monkeypatch):
    import app.main as main
    asked = []
    monkeypatch.setattr(main, "pobb_fetch", lambda pid: (asked.append(pid), (200, "eNrt" + "A" * 80 + "\n") if pid == "vM8fJGX8uuM5" else (404, "{}"))[1])
    for u in ("https://pobb.in/vM8fJGX8uuM5", "pobb.in/vM8fJGX8uuM5/raw", " https://pobb.in/pob/vM8fJGX8uuM5 "):
        assert client.get("/v1/pob", params={"u": u}).json() == {"code": "eNrt" + "A" * 80}
    assert client.get("/v1/pob", params={"u": "https://pobb.in/nothere1"}).status_code == 404
    n = len(asked)
    # nothing but pobb.in, and nothing that could steer the request elsewhere
    for u in ("https://evil.example/pobb.in/abcdefgh", "https://pobb.in.evil.example/abcdefgh", "https://pobb.in/a/../../x", "https://pobb.in/abc%40evil", "http://127.0.0.1/abcdefgh", "https://pob.codes/b/abcdefgh"):
        assert client.get("/v1/pob", params={"u": u}).status_code == 400, u
    assert len(asked) == n
    monkeypatch.setattr(main, "pobb_fetch", lambda pid: (200, "<html>not a code</html>"))
    assert client.get("/v1/pob", params={"u": "pobb.in/abcdefgh"}).status_code == 502


def test_agree_rule_takes_the_first_price_two_listings_share(client):
    """Trial 'agree' (testing sites only): a lone lowball is skipped, and the price is the first one a second listing
    agrees with, not the median."""
    from app.cache import cheap_end
    for prices, fair, agree in (([1, 2, 2, 6, 7, 9, 9, 10], 6.5, 2), ([6, 10, 10, 12, 13, 19, 19, 20, 20, 20], 16, 10),
                                ([0.4155, 0.6784, 0.6784, 1, 1, 1.3569, 2, 2, 3], 1, 0.6784),
                                ([0.0346, 1, 6, 9], 3.5, 3.5),            # 6 and 9 agree, but never above the median
                                ([1, 2, 4, 8, 8], 4, 4),                  # never above the median
                                ([1, 1.2, 6, 9, 10], 1, 1), ([2, 2.5, 3], 2, 2), ([0.1, 1], 0.1, 0.1)):
        assert cheap_end(prices, True) == fair and cheap_end(prices, "agree") == agree, prices
    ask = lambda o: client.post("/v1/query", json={"league": "Standard", "item": HOOD}, headers={"Origin": o}).json()
    assert ask("https://beta.costofexile.com")["agree"] is True and ask("https://costofexile.com")["agree"] is False   # (the tests run with nothing promoted)
    import app.stats as S
    assert "agree" in S.LIVE


def test_a_characters_view_count_carries_over_to_its_next_link(client):
    """Re-pricing or updating a character makes a new link; the count is the character's, not the link's."""
    mk = lambda n, prev=None: client.post("/v1/share", json={"payload": "eJx" + str(n) * 40, **({"prev": prev} if prev else {})}).json()["id"]
    a = mk(1)
    assert client.post(f"/v1/share/{a}/view").json() == {"views": 1}
    b = mk(2, a)
    assert b != a and client.get(f"/v1/share/{b}").json()["views"] == 1          # starts where the old link was
    c = mk(3, b)
    assert client.post(f"/v1/share/{c}/view").json() == {"views": 2}
    assert [client.get(f"/v1/share/{i}").json()["views"] for i in (a, b, c)] == [2, 2, 2]
    other = mk(4)                                                                # no prev: its own count
    assert client.get(f"/v1/share/{other}").json()["views"] == 0
    assert client.get(f"/v1/share/{mk(5, 'nothere1')}").json()["views"] == 0     # an unknown prev is ignored


def test_share_page_says_the_character_in_plain_text(client):
    """AI assistants fetch a share link without running scripts: the page itself lists the gear, mods and prices."""
    import base64, json, zlib
    from app import preview
    p = {"v": 1, "league": "HC Test", "at": 1798431472697, "total": 12.4, "conf": {"score": 39, "word": "fair", "mix": [37, 6.3, 56.7]},
         "char": {"name": "Tester", "cls": "Ranger", "asc": "Pathfinder", "level": 60, "stats": {"life": 1775, "es": 360, "res": {"fire": [75, 26]}},
                  "items": [{"slot": "boots", "name": "Dusk Spark", "base": "Covered Sabatons", "rarity": "rare", "ilvl": 65, "markers": ["fractured", "runes2"],
                             "rmods": ["+18% to Lightning Resistance"], "mods": ["30% increased Movement Speed", "<script>alert(1)</script>"]},
                            {"slot": "gloves", "name": "Plaguefinger", "base": "Gauze Wraps", "rarity": "unique", "mods": ["6% increased Attack Speed"]},
                            {"slot": "ring1", "name": "Bare Ring", "base": "Iron Ring", "rarity": "rare", "mods": []}]},
         "px": [{"div": 2, "listings": 8, "total": 19, "at": 1798426408731}, None, None], "upx": [None, 0.1369, None]}
    h = preview.page("abcd1234", p, "https://s.example", full=True)
    assert "Dusk Spark" not in preview.page("abcd1234", p, "https://s.example")     # on trial: only when asked for
    for want in ("Level 60 · Pathfinder (Ranger) · HC Test", "Gear value: 12.4 div", "Price confidence overall: fair (39/100)", "Life 1775", "fire 75%",
                 "Boots: Dusk Spark (rare Covered Sabatons)", "Price: 2.00 div, from a trade search with 19 similar listings on 28 Dec 2026", "has a fractured mod",
                 "Rune: +18% to Lightning Resistance", "30% increased Movement Speed", "Price: 0.14 div, the market price for this unique", "Ring: Bare Ring", "Price: not priced"):
        assert want in h, want
    assert "<script>alert(1)" not in h and "&lt;script&gt;alert(1)" in h           # what the sharer typed is escaped
    assert "location.replace" not in h and 'http-equiv="refresh"' not in h          # the text version stays put: a forward loses the reader
    two = preview.page("abcd1234", p, "https://s.example", full=True, script_fwd=True)
    assert "Boots: Dusk Spark" in two and "location.replace" in two and 'http-equiv="refresh"' not in two
    plain = preview.page("abcd1234", p, "https://s.example")
    assert plain.index("location.replace") < plain.index("<body") and 'http-equiv="refresh"' in plain
    packed = base64.urlsafe_b64encode(zlib.compress(json.dumps(p).encode())[2:-4]).decode().rstrip("=")
    sid = client.post("/v1/share", json={"payload": packed}).json()["id"]
    r = client.get(f"/c/{sid}?text=1")
    assert r.status_code == 200 and "Boots: Dusk Spark" in r.text and "location.replace" not in r.text
    d = client.get(f"/c/{sid}").text                    # the link as shared: the text, and a script forward for people
    assert "Boots: Dusk Spark" in d and "location.replace" in d and 'http-equiv="refresh"' not in d and 'property="og:image"' in d
    assert "Opening" in preview.page("abcd1234", {"v": 1, "char": {"items": [7, {"mods": 3}], "stats": []}, "px": 5}, "https://s.example")
    assert "Opening" in preview.page("abcd1234", {"v": 1, "char": {"items": [7, {"mods": 3}], "stats": []}, "px": 5}, "https://s.example", full=True)   # odd shapes don't break it


def _pack(obj):
    import base64, zlib
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    return base64.urlsafe_b64encode(c.compress(json.dumps(obj).encode()) + c.flush()).decode().rstrip("=")


def test_admin_recent_needs_the_token_and_leaves_names_out(client, monkeypatch):
    import hashlib
    import app.main as main
    char = {"name": "SecretName", "cls": "Mercenary", "asc": "Witchhunter", "level": 88,
            "items": [{"slot": "ring1", "base": "Sapphire Ring", "rarity": "rare"}, {"slot": "belt", "base": "Heavy Belt", "rarity": "unique"}, {"slot": "boots", "base": "Boots", "rarity": "rare"}]}
    first = client.post("/v1/share", json={"payload": _pack({"v": 1, "char": char, "league": "Conquerors of Wraeclast", "total": 1.5, "px": [{"div": 1}], "upx": [None, 0.5]})}).json()["id"]
    later = client.post("/v1/share", json={"prev": first, "payload": _pack({"v": 1, "char": char, "league": "Conquerors of Wraeclast", "total": 2.5, "px": [{"div": 2}], "upx": [None, 0.5]})}).json()["id"]
    # switched off (no hash configured): the path answers like one that doesn't exist, token or not
    assert client.get("/v1/admin/recent", headers={"Authorization": "Bearer anything"}).status_code == 404
    monkeypatch.setattr(main, "ADMIN_SHA", hashlib.sha256(b"right-token").hexdigest())
    assert client.get("/v1/admin/recent").status_code == 404
    assert client.get("/v1/admin/recent", headers={"Authorization": "Bearer wrong"}).status_code == 404
    r = client.get("/v1/admin/recent", headers={"Authorization": "Bearer right-token"})
    assert r.status_code == 200 and "SecretName" not in r.text
    d = r.json()
    assert d["shown"] == 1
    assert d["characters"] == 1 and d["by_league"] == {"Conquerors of Wraeclast": 1}       # two links, one character
    row = d["rows"][0]
    assert (row["id"], row["cls"], row["level"], row["total"], row["items"], row["priced"], row["links"]) == (later, "Witchhunter", 88, 2.5, 3, 2, 2)


def test_a_handful_of_asks_that_disagree_is_priced_at_the_cheapest():
    from app.cache import cheap_end, wall
    assert cheap_end([3, 15, 30], "agree") == 3          # the ring: three tight matches, priced 15 div before
    assert cheap_end([1, 6, 20], "agree") == 1           # the jewel
    assert cheap_end([1, 10, 11, 40], "agree") == 10     # two that agree still beat a lone lowball
    assert cheap_end([1, 2, 2, 6, 7, 9], "agree") == 2   # unchanged
    assert cheap_end([0.03, 1, 6, 20], "agree") == 1      # 3 c beside 1 div is bait at any count
    assert cheap_end([1, 10, 20, 40, 80], "agree") == 20  # five or more: a lone lowball under a real spread is still skipped
    assert wall([3, 15, 30], "agree") == 1


def test_middle_search_between_main_and_tight(client, monkeypatch):
    import app.stats as S
    monkeypatch.setitem(S.EXPERIMENTS, "tight", "example trial")
    ring = {"base": "Amethyst Ring", "rarity": "rare", "mods": ["Adds 8 to 14 Physical Damage to Attacks", "+85 to maximum Life",
            "18% increased Rarity of Items found", "+18 to Intelligence", "+23% to Cold Resistance", "+12% to Lightning Resistance"]}
    a = client.post("/v1/query", json={"league": "Standard", "item": ring}, headers={"Origin": "https://beta.costofexile.com"}).json()
    if a["tight"]:
        s, m = a["strict"]["query"]["stats"][-1], (a["mid"] or a["strict"])["query"]["stats"][-1]
        assert m["filters"] == s["filters"]                                          # the main search's mods and rolls...
        if a["mid"]:
            assert a["mid_below"] == 8 and m["value"]["min"] == len(m["filters"]) == s["value"]["min"] + 1   # ...none may be missing
    # a price says which search it came from, so the page can link to that search
    client.post("/v1/prices", json={"key": a["key"], "league": "Standard", "prices": [1, 1.2, 1.3], "total": 20, "mode": "mid", "first": 400})
    assert client.post("/v1/query", json={"league": "Standard", "item": ring}).json()["cached"]["mode"] == "mid"


def test_chaos_resistance_is_required_in_every_search_on_trial():
    """A belt with 22% chaos resistance was priced from belts without any: the total was one of the mods a listing
    could miss. Trial "chaos": required in every search, at the usual share of the roll and with no upper limit."""
    from app.stats import StatIndex, build_query
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [{"id": "explicit", "entries": [
        {"id": "explicit.chaos", "text": "#% to Chaos Resistance", "type": "explicit"},
        {"id": "explicit.fire", "text": "#% to Fire Resistance", "type": "explicit"},
        {"id": "explicit.life", "text": "# to maximum Life", "type": "explicit"},
        {"id": "explicit.str", "text": "# to Strength", "type": "explicit"},
        {"id": "explicit.ar", "text": "# to Armour", "type": "explicit"},
        {"id": "explicit.flask", "text": "#% increased Flask Life Recovery rate", "type": "explicit"}]}]})
    belt = {"base": "Ornate Belt", "mods": ["+22% to Chaos Resistance", "+126 to Armour", "+166 to maximum Life",
                                            "20% increased Flask Life Recovery rate", "+33 to Strength", "+24% to Fire Resistance"]}
    CH = "pseudo.pseudo_total_chaos_resistance"
    live, q = build_query(belt, ix), build_query(belt, ix, trying=frozenset({"chaos", "tight"}))
    assert live["strict"]["query"]["stats"][0]["type"] == "count"                  # before: one group, may miss one
    for k in ("strict", "loose", "widest", "tight", "mid", "ceil"):
        ands = [g["filters"][0] for g in q[k]["query"]["stats"] if g["type"] == "and"]
        mine = [f for f in ands if f["id"] == CH]
        assert len(mine) == 1 and "max" not in mine[0]["value"], k
        assert mine[0]["value"]["min"] == {"tight": 19, "ceil": 22}.get(k, 17), k
        pooled = [f["id"] for g in q[k]["query"]["stats"] if g["type"] == "count" for f in g["filters"]]
        assert CH not in pooled, k
    assert [f["text"] for f in q["filters"] if f.get("key")] == ["+22% total Chaos Resistance"]
    assert q["matched"] != live["matched"]                                          # its prices get their own key
    plain = {**belt, "mods": belt["mods"][1:]}                                      # no chaos resistance: nothing changes
    assert build_query(plain, ix, trying=frozenset({"chaos"})) == build_query(plain, ix)


def test_a_belt_is_compared_with_belts_that_have_as_many_charm_slots_on_trial():
    """Charm slots make or break a belt and were not searched at all. Trial "charms": from 2 slots up, the total
    (implicit plus a "+1 Charm Slot" mod) is required in every search."""
    from app.stats import StatIndex, build_query
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [{"id": "explicit", "entries": [
        {"id": "explicit.slot", "text": "# Charm Slot (Global)", "type": "explicit"},
        {"id": "explicit.life", "text": "# to maximum Life", "type": "explicit"},
        {"id": "explicit.fire", "text": "#% to Fire Resistance", "type": "explicit"},
        {"id": "explicit.str", "text": "# to Strength", "type": "explicit"},
        {"id": "explicit.flask", "text": "#% increased Flask Life Recovery rate", "type": "explicit"}]},
        {"id": "implicit", "entries": [{"id": "implicit.slots", "text": "Has # Charm Slot", "type": "implicit"}]}]})
    mods = ["+166 to maximum Life", "20% increased Flask Life Recovery rate", "+33 to Strength", "+24% to Fire Resistance"]
    belt = {"base": "Ornate Belt", "mods": mods, "imp": ["Has 2 Charm Slots", "10% reduced Charm Charges used"]}
    T = frozenset({"charms", "tight"})
    q = build_query(belt, ix, trying=T)
    want = {"type": "weight", "value": {"min": 2}, "filters": [{"id": "explicit.slot", "value": {"weight": 1}, "disabled": False},
                                                              {"id": "implicit.slots", "value": {"weight": 1}, "disabled": False}]}
    for k in ("strict", "loose", "widest", "tight", "mid", "ceil"):
        assert [g for g in q[k]["query"]["stats"] if g["type"] == "weight"] == [want], k
    assert q["filters"][0]["text"] == "2 Charm Slots or more" and q["filters"][0]["key"] is True
    assert q["matched"] != build_query(belt, ix, trying=frozenset({"tight"}))["matched"]      # its prices get their own key
    three = build_query({**belt, "mods": mods + ["+1 Charm Slot"]}, ix, trying=T)            # the mod counts toward the total
    assert three["filters"][0]["text"] == "3 Charm Slots or more" and three["unmatched"] == []
    one = {**belt, "imp": ["Has 1 Charm Slot"]}                                              # every belt has one: nothing changes
    assert build_query(one, ix, trying=T) == build_query(one, ix, trying=frozenset({"tight"}))
    ring = {"base": "Amethyst Ring", "mods": mods, "imp": ["Has 2 Charm Slots"]}             # belts only
    assert build_query(ring, ix, trying=T) == build_query(ring, ix, trying=frozenset({"tight"}))


def test_recently_priced_list_is_opt_in_dev_only_and_can_be_moderated(client, monkeypatch):
    """Only characters whose page asked to be listed appear; the list answers the dev site alone while it is tried
    out; names are cut to the game's limit; the operator can take one off with a token."""
    import hashlib, app.main as main
    DEV = {"Origin": "https://dev.costofexile.com"}
    char = lambda name, n=10: {"v": 1, "league": "HC Conquerors of Wraeclast", "at": 1798070000000, "total": 12.5,
                               "conf": {"score": 61, "word": "high", "mix": [70, 20, 10]}, "upx": [1.25] * n,
                               "char": {"name": name, "cls": "Ranger", "asc": "Pathfinder", "level": 88, "items": [{"slot": "ring"}] * n}}
    post = lambda p, **kw: client.post("/v1/share", json={"payload": _packed(p), **kw}).json()["id"]
    rows = lambda: (main._recent.update(at=0.0), client.get("/v1/recent", headers=DEV).json()["rows"])[1]
    old = post(char("Before The List"))                                  # no flag (a page from before the list): never shown
    a = post(char("X" * 40), list=True)
    post(char("One Item", n=1), list=True)                               # a single pasted item: not a character
    quiet = post(char("Keeps To Herself"), list=False)
    assert client.get("/v1/recent", headers={"Origin": "https://costofexile.com"}).status_code == 200   # public
    monkeypatch.setattr(main, "RECENT_PUBLIC", False)                                      # the switch: dev only
    assert client.get("/v1/recent", headers={"Origin": "https://costofexile.com"}).status_code == 404
    assert client.get("/v1/recent", headers=DEV).status_code == 200
    monkeypatch.setattr(main, "RECENT_PUBLIC", True)
    got = rows()
    assert [r["id"] for r in got] == [a] and got[0]["name"] == "X" * 23                    # the game's name limit
    assert {k: got[0][k] for k in ("cls", "base", "level", "hc", "total", "conf")} == {"cls": "Pathfinder", "base": "Ranger", "level": 88, "hc": True, "total": 12.5, "conf": {"word": "high", "score": 61}}
    a2 = post({**char("X" * 40), "total": 14}, prev=a, list=True)                          # re-priced: one row, the newest link
    assert [r["id"] for r in rows()] == [a2]
    post({**char("X" * 40), "total": 15}, prev=a2, list=False)                             # the box ticked later: off the list
    assert rows() == []
    b = post(char("Rude Name"), list=True)
    assert [r["id"] for r in rows()] == [b]
    assert client.post(f"/v1/recent/{b}/hide", headers={"Authorization": "Bearer nope"}).status_code == 404   # off until a token is set
    monkeypatch.setattr(main, "MOD_SHA", hashlib.sha256(b"s3cret-token").hexdigest())
    assert client.post(f"/v1/recent/{b}/hide", headers={"Authorization": "Bearer wrong"}).status_code == 404
    assert client.post(f"/v1/recent/{b}/hide", headers={"Authorization": "Bearer s3cret-token"}).json() == {"ok": True}
    assert rows() == []
    post({**char("Rude Name"), "total": 13}, prev=b, list=True)                            # its later links stay off
    assert rows() == []
    assert client.get(f"/v1/share/{b}").status_code == 200 and old and quiet               # the links themselves still work


def test_recently_priced_list_ignores_unpriced_flasks_and_charms(client):
    """The site leaves flasks and charms out of its automatic pricing run, so they do not hold a character back."""
    import app.main as main
    items = [{"slot": "ring"}] * 8 + [{"slot": "flask1"}, {"slot": "charm1"}, {"slot": "charm2"}]
    p = {"v": 1, "league": "Conquerors of Wraeclast", "at": 1798070000000, "total": 3.5, "upx": [1.0] * 8,
         "char": {"name": "Unpriced Flasks", "cls": "Ranger", "asc": "Deadeye", "level": 80, "items": items}}
    sid = client.post("/v1/share", json={"payload": _packed(p), "list": True}).json()["id"]
    main._recent["at"] = 0.0
    assert sid in [r["id"] for r in client.get("/v1/recent", headers={"Origin": "https://dev.costofexile.com"}).json()["rows"]]


def test_query_peek_leaves_worn_gear_counts_alone(client, monkeypatch):
    """The site asks for a listing's searches (to open exactly it on the trade site): that is not worn gear."""
    import app.main as main
    seen = []
    monkeypatch.setattr(main, "worn", lambda *a: seen.append(a))
    item = {"base": "Sapphire Ring", "rarity": "rare", "mods": ["+85 to maximum Life", "+30% to Fire Resistance", "+25% to Cold Resistance"]}
    r = client.post("/v1/query", json={"league": "Standard", "item": item, "peek": True})
    assert r.status_code == 200 and seen == []
    assert client.post("/v1/query", json={"league": "Standard", "item": item}).status_code == 200 and len(seen) == 1


def test_life_is_required_in_every_search_on_trial():
    """An item with life was compared with items without it: the life total was one of the mods a listing could
    miss. Trial "life": required in every search, at the usual share of the roll and with no upper limit."""
    from app.stats import StatIndex, build_query
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [{"id": "explicit", "entries": [
        {"id": "explicit.chaos", "text": "#% to Chaos Resistance", "type": "explicit"},
        {"id": "explicit.fire", "text": "#% to Fire Resistance", "type": "explicit"},
        {"id": "explicit.life", "text": "# to maximum Life", "type": "explicit"},
        {"id": "explicit.str", "text": "# to Strength", "type": "explicit"},
        {"id": "explicit.ar", "text": "# to Armour", "type": "explicit"},
        {"id": "explicit.flask", "text": "#% increased Flask Life Recovery rate", "type": "explicit"}]}]})
    belt = {"base": "Ornate Belt", "mods": ["+22% to Chaos Resistance", "+126 to Armour", "+166 to maximum Life",
                                            "20% increased Flask Life Recovery rate", "+33 to Strength", "+24% to Fire Resistance"]}
    LF, CH = "pseudo.pseudo_total_life", "pseudo.pseudo_total_chaos_resistance"
    before, q = build_query(belt, ix, trying=frozenset({"chaos", "tight"})), build_query(belt, ix, trying=frozenset({"chaos", "tight", "life"}))
    for k in ("strict", "loose", "widest", "tight", "mid", "ceil"):
        ands = [g["filters"][0] for g in q[k]["query"]["stats"] if g["type"] == "and"]
        mine = [f for f in ands if f["id"] == LF]
        assert len(mine) == 1 and "max" not in mine[0]["value"] and 0 < mine[0]["value"]["min"] <= 166, k
        assert len([f for f in ands if f["id"] == CH]) == 1, k                      # chaos stays required beside it
        pooled = [f["id"] for g in q[k]["query"]["stats"] if g["type"] == "count" for f in g["filters"]]
        assert LF not in pooled, k
    assert q["ceil"]["query"]["stats"] and [f for g in q["ceil"]["query"]["stats"] for f in g["filters"] if f["id"] == LF][0]["value"]["min"] == 166
    ids = lambda r: [m["ids"] for m in r["matched"]]
    assert ["need-life"] in ids(q) and ["need-life"] not in ids(before) and ["need-chaos"] in ids(q)   # its prices get their own key
    nolife = {**belt, "mods": [m for m in belt["mods"] if "maximum Life" not in m]}   # no life: nothing changes
    assert build_query(nolife, ix, trying=frozenset({"chaos", "life"})) == build_query(nolife, ix, trying=frozenset({"chaos"}))


def test_life_trial_reaches_the_testing_sites_only(client):
    import app.stats as S
    S.EXPERIMENTS["life"] = S.ALL["life"]
    ask = lambda origin: client.post("/v1/query", json={"league": "Standard", "item": BAND}, headers={"Origin": origin}).json()
    live, beta = ask("https://costofexile.com"), ask("https://beta.costofexile.com")
    has = lambda r, k: any(g["type"] == "and" and g["filters"][0]["id"] == "pseudo.pseudo_total_life" for g in r[k]["query"]["stats"])
    assert has(beta, "strict") and has(beta, "loose") and has(beta, "widest") and has(beta, "ceil")
    assert not has(live, "strict") and beta["key_trial"] != live["key"]


def test_upgrades_for_other_goals_keep_life(client):
    """Evasion boots without any life were offered to replace boots with 120 life: an item with life is only
    swapped for items with life (half of it or more), whatever the goal. Life goals already count it."""
    boots = {"base": "Drakeskin Boots", "rarity": "rare", "mods": ["25% increased Movement Speed", "+120 to maximum Life", "+96 to Evasion Rating", "+30% to Fire Resistance"]}
    ask = lambda goal, item=boots: client.post("/v1/upgrades/query", json={"league": "Standard", "item": item, "goal": goal, "gain": 0.1, "budget_ex": 500, "keep_res": True}).json()
    life = lambda q: [f["value"] for g in q["query"]["stats"] if g["type"] == "and" for f in g["filters"] if f["id"] == "pseudo.pseudo_total_life"]
    for goal in ("ev", "res", "ms"):
        r = ask(goal)
        for alt in r["alts"]:
            assert life(alt["query"]) == [{"min": 60}], (goal, alt["mode"])
    assert all(v != {"min": 60} for v in life(ask("life")["query"]))               # the life goal asks for more, not for half
    nolife = {**boots, "mods": [m for m in boots["mods"] if "Life" not in m]}
    assert life(ask("ev", nolife)["query"]) == []                                  # nothing to keep


def test_an_endgame_items_implicits_are_required_in_every_search():
    """Issue 1: a greatsword wanted for its implicit was priced from every two-handed sword. The implicits are
    required in every search, but only on endgame weapons and armour (level requirement or character level 65+).
    Rings, amulets and belts are left out: their stats matter, their base little."""
    from app.stats import StatIndex, build_query
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [
        {"id": "implicit", "entries": [{"id": "implicit.mark", "text": "#% increased Effect of your Mark Skills", "type": "implicit"},
                                       {"id": "implicit.cold", "text": "#% to Cold Resistance", "type": "implicit"},
                                       {"id": "implicit.slot", "text": "Grants 1 additional Skill Slot", "type": "implicit"}]},
        {"id": "explicit", "entries": [
            {"id": "explicit.cold", "text": "#% to Cold Resistance", "type": "explicit"},
            {"id": "explicit.fire", "text": "#% to Fire Resistance", "type": "explicit"},
            {"id": "explicit.life", "text": "# to maximum Life", "type": "explicit"},
            {"id": "explicit.str", "text": "# to Strength", "type": "explicit"},
            {"id": "explicit.ev", "text": "#% increased Evasion Rating", "type": "explicit"},
            {"id": "explicit.ld", "text": "#% increased Lightning Damage", "type": "explicit"}]}]})
    vest = {"base": "Strider Vest", "clvl": 90, "imp": ["20% increased Effect of your Mark Skills", "Mark Skills have +1 to Limit"],
            "mods": ["90% increased Evasion Rating", "+129 to maximum Life", "+30 to Strength", "+24% to Fire Resistance", "+33% to Cold Resistance"]}
    T = frozenset({"tight", "widen", "imp"})
    q, off = build_query(vest, ix, trying=T), build_query(vest, ix, trying=T - {"imp"})
    for k, lo in (("strict", 16), ("loose", 16), ("widest", 16), ("mid", 16), ("tight", 18), ("ceil", 20)):
        if off[k] is None:
            assert q[k] is None, k
            continue
        mine = [g["filters"][0] for g in q[k]["query"]["stats"] if g["type"] == "and" and g["filters"][0]["id"] == "implicit.mark"]
        assert mine == [{"id": "implicit.mark", "value": {"min": lo}, "disabled": False}], k
        assert len(q[k]["query"]["stats"]) == len(off[k]["query"]["stats"]) + 1, k     # the unlisted line adds nothing
    assert q["strict"] is not None and q["ceil"] is not None
    assert [f["text"] for f in q["filters"] if f.get("imp")] == ["Implicit: 20% increased Effect of your Mark Skills"]
    assert q["matched"] != off["matched"]                                               # its prices get their own key
    # not an endgame item: nothing changes. Either the item's requirement or the wearer's level makes it one.
    assert build_query({**vest, "clvl": 40}, ix, trying=T) == build_query({**vest, "clvl": 40}, ix, trying=T - {"imp"})
    assert build_query({**vest, "clvl": None}, ix, trying=T)["matched"] == off["matched"]
    assert build_query({**vest, "clvl": None, "req": 65}, ix, trying=T)["matched"] == q["matched"]
    # rings, amulets, belts and jewels are left alone
    for base, imp in (("Sapphire Ring", "+30% to Cold Resistance"), ("Unset Ring", "Grants 1 additional Skill Slot"), ("Jade Amulet", "+30% to Cold Resistance"),
                      ("Ornate Belt", "+30% to Cold Resistance"), ("Emerald", "+30% to Cold Resistance")):
        it = {**vest, "base": base, "imp": [imp], "mods": vest["mods"][1:]}
        assert build_query(it, ix, trying=T) == build_query(it, ix, trying=T - {"imp"}), base


def test_upgrades_can_keep_a_ring_or_amulets_base_type(client):
    ring = {"base": "Sapphire Ring", "rarity": "rare", "mods": ["+85 to maximum Life", "+30% to Fire Resistance"]}
    ask = lambda item, **kw: client.post("/v1/upgrades/query", json={"league": "Standard", "item": item, "goal": "life", "gain": 0.1, **kw}).json()
    assert "type" not in ask(ring)["query"]["query"]
    r = ask(ring, same_base=True)
    assert all(a["query"]["query"]["type"] == "Sapphire Ring" for a in r["alts"])
    assert r["query"]["query"]["filters"]["type_filters"]["filters"]["category"] == {"option": "accessory.ring"}
    assert ask({**ring, "base": "Jade Amulet"}, same_base=True)["query"]["query"]["type"] == "Jade Amulet"
    boots = {"base": "Drakeskin Boots", "rarity": "rare", "mods": ["25% increased Movement Speed", "+80 to maximum Life"]}
    assert "type" not in ask(boots, same_base=True)["query"]["query"]          # only rings and amulets


def test_upgrades_can_keep_the_equipped_items_implicits():
    from app.stats import StatIndex
    from app import upgrades as U
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [
        {"id": "implicit", "entries": [{"id": "implicit.cold", "text": "#% to Cold Resistance", "type": "implicit"},
                                       {"id": "implicit.slot", "text": "Grants 1 additional Skill Slot", "type": "implicit"}]},
        {"id": "explicit", "entries": [{"id": "explicit.life", "text": "# to maximum Life", "type": "explicit"}]}]})
    ring = {"base": "Sapphire Ring", "rarity": "rare", "mods": ["+85 to maximum Life"], "imp": ["+30% to Cold Resistance"]}
    ands = lambda r: [f for a in [r["alts"][0]] for g in a["query"]["query"]["stats"] if g["type"] == "and" for f in g["filters"]]
    off = U.build(ring, "life", 0.1, None, True, index=ix)
    on = U.build(ring, "life", 0.1, None, True, index=ix, keep_imp=["+30% to Cold Resistance", "Mark Skills have +1 to Limit"])
    assert not [f for f in ands(off) if f["id"].startswith("implicit")]
    for alt in on["alts"]:                                                           # in every form of the search
        got = [f for g in alt["query"]["query"]["stats"] if g["type"] == "and" for f in g["filters"] if f["id"].startswith("implicit")]
        assert got == [{"id": "implicit.cold", "value": {"min": 30}, "disabled": False}], alt["mode"]
    assert "type" not in on["query"]["query"]                                        # the implicit, not the base type
    unset = U.build({**ring, "base": "Unset Ring"}, "life", 0.1, None, True, index=ix, keep_imp=["Grants 1 additional Skill Slot"])
    assert [f for f in ands(unset) if f["id"] == "implicit.slot"] == [{"id": "implicit.slot", "disabled": False}]


def test_which_implicits_can_be_searched(client):
    import app.main as main
    imp = main.stats.by_kind.setdefault("implicit", {})
    imp["#% to Cold Resistance"] = ["implicit.cold"]
    r = client.post("/v1/upgrades/implicits", json={"lines": ["+30% to Cold Resistance", "Mark Skills have +1 to Limit"]})
    assert r.status_code == 200 and r.json() == {"ok": [True, False]}


def test_mod_tiers_are_learned_from_listings_and_told_for_worn_gear(client):
    """A build code carries no tiers. Helpers send each listed mod's tier and roll range; the tier of a worn mod is
    the one whose range holds its value, for the same kind of item."""
    import app.main as main
    sid = "stat_" + main.stats.match("+85 to maximum Life")["ids"][0].split("stat_")[-1]
    ask = lambda base="Gold Ring": client.post("/v1/tiers", json={"items": [{"base": base, "mods": ["+85 to maximum Life", "+129 to maximum Life", "Some unknown line"]}]}).json()["tiers"][0]
    assert ask() == [None, None, None]                                              # nothing learned yet
    listing = {"iid": "a1", "base": "Gold Ring", "div": 1, "mods": {"e": ["+90 to maximum Life"]},
               "tm": {"e": [{"t": "S3", "h": sid, "l": 38, "m": [[80, 99]]}, {"t": "bogus", "h": sid, "m": [[1, 2]]}, {"t": "S1", "h": sid, "l": 65, "m": [[120, 139]]},
                            {"t": "S9", "h": "not-a-stat", "m": [[1, 2]]}, {"t": "S8", "h": sid, "m": [[5, 1]]}]}}
    r = client.post("/v1/market", json={"league": "Standard", "base": "Gold Ring", "grp": "g1", "listings": [listing]})
    assert r.status_code == 200
    assert ask() == [{"t": "S3", "m": [[80, 99]], "l": 38}, {"t": "S1", "m": [[120, 139]], "l": 65}, None]
    assert ask("Drakeskin Boots") == [None, None, None]                             # tiers are kept per kind of item
    assert len(main.market.tiers[("accessory.ring", sid)]) == 2                     # the malformed entries were dropped


def test_a_stat_text_with_a_plus_before_its_number_is_matched():
    from app.stats import StatIndex
    ix = StatIndex(Path("/nonexistent"), "t")
    ix._build({"result": [{"id": "implicit", "entries": [{"id": "implicit.mark", "text": "Mark Skills have +# to Limit", "type": "implicit"}]}]})
    from app.upgrades import implicit_ids
    assert implicit_ids(ix, "Mark Skills have +1 to Limit") == (["implicit.mark"], 1.0)


def test_an_upgrade_scan_teaches_tiers_too(client):
    import app.main as main
    sid = "stat_" + main.stats.match("+85 to maximum Life")["ids"][0].split("stat_")[-1]
    l = {"iid": "u1", "base": "Gold Ring", "div": 1, "mods": {"e": ["+130 to maximum Life"]}, "tm": {"e": [{"t": "S1", "h": sid, "l": 65, "m": [[120, 139]]}]}}
    r = client.post("/v1/upgrades/score", json={"goal": "life", "item": {"base": "Gold Ring", "rarity": "rare", "mods": ["+85 to maximum Life"]}, "listings": [l]})
    assert r.status_code == 200
    got = client.post("/v1/tiers", json={"items": [{"base": "Gold Ring", "mods": ["+125 to maximum Life"]}]}).json()["tiers"][0]
    assert got == [{"t": "S1", "m": [[120, 139]], "l": 65}]


def test_a_market_report_that_is_a_little_off_is_trimmed_not_refused(client):
    l = {"iid": "m1", "base": "Gold Ring", "div": 1, "mods": {"e": ["+90 to maximum Life"]}}
    many = [dict(l, iid=f"m{i}") for i in range(45)] + [None, "x"]
    r = client.post("/v1/market", json={"league": "Standard", "base": "Gold Ring", "grp": "g" * 600, "listings": many, "key": "short", "mode": "strict"})
    assert r.status_code == 200 and r.json()["stored"] == 30


def test_long_search_ids_stay_apart(client):
    import app.main as main
    l = {"iid": "s1", "base": "Gold Ring", "div": 1, "mods": {"e": ["+90 to maximum Life"]}}
    for tail in ("a", "b"):
        assert client.post("/v1/market", json={"league": "Standard", "base": "Gold Ring", "grp": "x" * 400 + tail, "listings": [dict(l, iid="s" + tail)]}).json()["stored"] == 1
    grps = {r[0] for r in main.market.db.execute("SELECT grp FROM obs WHERE iid IN ('sa', 'sb')")}
    assert len(grps) == 2 and all(len(g) <= 80 for g in grps)


def test_mod_suggestions_come_from_players_like_you(client, monkeypatch):
    """What players with the same ascendancy / class / weapon wear in a slot and this item lacks. Worn gear with
    its build is only recorded from the testing sites (until the privacy line is live); without enough peers the
    plain worn-gear counts answer, with skill-level mods picked by the weapon."""
    import app.main as main
    monkeypatch.setattr(main, "LEARN_WORN", True)
    ex = main.stats.by_kind.setdefault("explicit", {})
    for text in ("#% to Fire Resistance", "# to maximum Life", "# to Level of all Projectile Skills", "# to Level of all Melee Skills"):
        ex.setdefault(text, ["explicit.t" + str(abs(hash(text)) % 10**8)])
    ring = lambda i, extra: {"base": "Gold Ring", "rarity": "rare", "mods": [f"+{60 + i} to maximum Life", f"+{20 + i}% to Fire Resistance"] + extra}
    bow = {"base": "Heavy Bow", "rarity": "rare", "mods": ["93% increased Physical Damage", "13% increased Attack Speed"]}
    send = lambda i, extra, origin, **b: client.post("/v1/query/batch", headers={"Origin": origin},
                                                    json={"league": "Standard", "items": [ring(i, extra), bow], **b})
    # the live site: the build is not recorded
    for i in range(9):
        assert send(i, ["+2 to Level of all Melee Skills"], "https://costofexile.com", cls="Ranger", asc="Pathfinder").status_code == 200
    assert main.market.db.execute("SELECT count(*) FROM peers").fetchone()[0] == 0
    mine = {"league": "Standard", "cls": "Ranger", "asc": "Pathfinder", "weapon": "Heavy Bow", "items": [{"base": "Gold Ring", "mods": ["+70 to maximum Life"]}]}
    got = client.post("/v1/upgrades/suggest", json=mine).json()["items"][0]
    # everyone's rings: fire resistance is common and missing here; melee levels are no use to a bow
    assert [s["mod"] for s in got] == ["#% to Fire Resistance"] and got[0]["group"] == "all" and got[0]["of"] == 9
    # a testing site: recorded with class, ascendancy and the weapon's type
    for i in range(10, 18):
        assert send(i, ["+2 to Level of all Projectile Skills"] if i % 2 else [], "https://beta.costofexile.com", cls="Ranger", asc="Pathfinder").status_code == 200
    assert main.market.db.execute("SELECT DISTINCT cls, asc, wcat FROM peers").fetchall() == [("Ranger", "Pathfinder", "weapon.bow")]
    got = client.post("/v1/upgrades/suggest", json=mine).json()["items"][0]
    assert got[0]["group"] == "asc" and got[0]["who"] == "Pathfinder"
    assert {"mod": "# to Level of all Projectile Skills", "n": 4, "of": 8, "share": 0.5, "group": "asc", "who": "Pathfinder"} in got
    assert all(s["mod"] != "# to maximum Life" for s in got)                     # the item has it already


def test_a_wanted_mod_is_required_and_replaces_the_gain(client):
    body = {"league": "Standard", "goal": "life", "gain": 0.2, "item": {"base": "Gold Ring", "rarity": "rare", "mods": ["+80 to maximum Life", "+30% to Fire Resistance"]}}
    import app.main as main
    main.stats.by_kind.setdefault("explicit", {}).setdefault("# to Level of all Projectile Skills", ["explicit.projlvl"])
    plain = client.post("/v1/upgrades/query", json=body).json()
    q = client.post("/v1/upgrades/query", json={**body, "want": ["# to Level of all Projectile Skills", "no such mod at all"]}).json()
    text = json.dumps(q["query"])
    import app.main as main
    sid = main.stats.by_kind["explicit"]["# to Level of all Projectile Skills"][0]
    assert q["wanted"] == 1 and sid in text and sid not in json.dumps(plain["query"])
    assert q["target"] == 40 and plain["target"] > 80                            # half the life is enough now
    assert q["query"]["sort"] == {"price": "asc"}
    assert "pseudo.pseudo_total_resistance" not in text                          # "keep resistances" would rule most of them out


def test_recently_priced_shows_a_character_once_whichever_browser_priced_it(client):
    """The same character priced in a second browser or on a testing site starts its own family of links: it
    showed twice, with two totals. One row per name and league, the newest."""
    import app.main as main
    char = lambda name, total, league="HC Conquerors of Wraeclast": {"v": 1, "league": league, "at": 1798070000000, "total": total, "upx": [1.25] * 10,
                                 "char": {"name": name, "cls": "Ranger", "asc": "Pathfinder", "level": 64, "items": [{"slot": "ring"}] * 10}}
    post = lambda p: client.post("/v1/share", json={"payload": _packed(p), "list": True}).json()["id"]
    rows = lambda: (main._recent.update(at=0.0), client.get("/v1/recent", headers={"Origin": "https://costofexile.com"}).json()["rows"])[1]
    post(char("Oriana", 8.5))                                            # one browser
    b = post(char("oriana", 10.6))                                       # another, later: no "prev", so a second family
    sc = post(char("Oriana", 3, league="Conquerors of Wraeclast"))       # the same name in the other league is another character
    assert [(r["id"], r["total"]) for r in rows()] == [(sc, 3), (b, 10.6)]
