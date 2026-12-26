# beta.costofexile.com

The public testing copy of the site: the `beta` branch of `r3lik/costofexile`, served the same way as dev
(one pod: git-sync pulls the branch every 60 s, nginx serves it), but with no password.

| | dev | beta | live |
|---|---|---|---|
| Address | dev.costofexile.com | beta.costofexile.com | costofexile.com |
| Branch | `dev` | `beta` | `main` |
| Who sees it | password only | anyone with the link | everyone |
| Served by | this cluster | this cluster | GitHub Pages |
| Beta features (Upgrades) | always on | always on | off until switched on |
| Trial search changes (API `EXPERIMENTS`) | yes | yes | no |

Publish to it: `git push origin main:beta` from `~/poe2-cost` (after dev looks right).

Apply / change: `kubectl diff -k deploy-beta/` then `kubectl apply -k deploy-beta/`.
Needs a DNS record `beta` pointing at the same address as `dev`; until it exists Traefik can't get the
certificate and the address won't load.

Check: `kubectl -n costofexile-beta get pods` (READY 2/2), `kubectl -n costofexile-beta logs deploy/site -c git-sync --tail=20`.
