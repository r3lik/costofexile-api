# costofexile-api

Backend for [costofexile.com](https://costofexile.com), a Path of Exile 2 gear-price site. Not affiliated with
or endorsed by Grinding Gear Games.

It does two things:

1. **Builds trade searches.** Given an item's base and mods, it returns the official trade-site search for
   similar items (strict: all mods at 80% of their rolls; loose: all but two) plus a fingerprint shared by
   similar items. Mod text is matched against GGG's public stat list, downloaded once a day.
2. **Shares prices.** Visitors' own trade searches can contribute the asking prices they saw for a
   fingerprint; everyone else gets the median across contributors instead of searching again.

It never logs in to GGG and never runs a trade search itself. No visitor IPs are stored (contributors are
counted by a salted hash) and the access log is off.

## API

| Route | |
|---|---|
| `GET /healthz`, `GET /readyz` | liveness, readiness (ready once the stat list is loaded) |
| `POST /v1/query` | `{league, item: {base, rarity, mods[]}}` -> `{key, strict, loose, url, matched, unmatched, cached}` |
| `GET /v1/prices/{key}?league=` | shared price, 404 if none in the last 24 h (`COST_TTL_H`) |
| `POST /v1/prices` | `{key, league, prices: [divine...]}` |

## Run locally

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest -q tests
COST_DATA=./data COST_ORIGINS=http://localhost:8431 .venv/bin/uvicorn app.main:app --port 8080
```

## Deploy (k3s)

`deploy/` is a Kustomize bundle: namespace (pod security "restricted"), 1 GiB volume, the API, a Cloudflare
Tunnel connector, and network policies (default deny; API reachable only from cloudflared; no egress into
the cluster). Two secrets are created by hand, never committed:

```
kubectl create namespace costofexile            # or apply deploy/namespace.yaml first
kubectl -n costofexile create secret generic api-secrets --from-literal=salt="$(openssl rand -hex 32)"
kubectl -n costofexile create secret generic cloudflared-token --from-literal=token=<tunnel token>
kubectl diff -k deploy/      # preview
kubectl apply -k deploy/
```

In the Cloudflare dashboard, the tunnel routes `api.costofexile.com` to `http://api.costofexile.svc.cluster.local`.

## Licence

[MIT](LICENSE) for the code in this repository. It does not cover Path of Exile item names, art and game data, which belong to Grinding Gear Games, or price data from poe.ninja. CostofExile is a fan-made tool, not affiliated with or endorsed by Grinding Gear Games.
