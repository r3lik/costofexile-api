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
    main.stats.load()
    return TestClient(main.app)


CROSSBOW = {"base": "Piercing Crossbow", "rarity": "rare", "mods": [
    "Fractured: 13% increased Critical Hit Chance", "106% increased Physical Damage", "+109 to Accuracy Rating",
    "19% increased Attack Speed", "+3 to Level of all Projectile Skills", "Desecrated: Adds 6 to 89 Lightning Damage"]}


def test_query_matches_all_crossbow_mods(client):
    r = client.post("/v1/query", json={"league": "Conquerors of Wraeclast", "item": CROSSBOW}).json()
    assert r["unmatched"] == []
    assert len(r["matched"]) == 6
    stats = r["strict"]["query"]["stats"]
    ids = {f["id"] for g in stats for f in g["filters"]}
    assert "explicit.stat_1509134228" in ids  # increased Physical Damage
    phys = next(f for g in stats for f in g["filters"] if f["id"] == "explicit.stat_1509134228")
    assert phys["value"]["min"] == pytest.approx(84.8)  # 80% of 106
    assert r["strict"]["query"]["status"]["option"] == "securable"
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
    assert got["div"] == pytest.approx(2.75)  # one absurd contributor (900) doesn't drag it


def test_rate_limit(client):
    codes = [client.get("/v1/prices/" + "x" * 24, params={"league": "L"}).status_code for _ in range(125)]
    assert 429 in codes


def test_batch_returns_one_entry_per_item_with_cache(client):
    key = client.post("/v1/query", json={"league": "L", "item": CROSSBOW}).json()["key"]
    client.post("/v1/prices", json={"key": key, "league": "L", "prices": [3, 3.2]}, headers={"x-real-ip": "visitor-a"})
    ring = {"base": "Iron Ring", "rarity": "rare", "mods": ["+42 to maximum Life"]}
    r = client.post("/v1/query/batch", json={"league": "L", "items": [CROSSBOW, ring]}).json()["items"]
    assert len(r) == 2
    assert r[0]["key"] == key and r[0]["cached"]["div"] == pytest.approx(3.1)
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
