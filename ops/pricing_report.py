#!/usr/bin/env python3
"""Daily pricing report, emailed to the owner: what the helpers' searches found in the last 24 hours.

Built only from results players' helpers already reported to our API (the `runs` table in prices.sqlite and the
`gone` table in market.sqlite). It makes no request to the trade site. Read through kubectl from the owner's Mac,
like ops/feedback_mail.py, so the server needs no mail password.

What it answers:
  - how much evidence prices rest on (how many listings matched, how many stand at the price)
  - which search decided them (main, tighter, wider, widest), and what the trials changed
  - how steady prices are: the same item priced again, hours apart
  - what left the market, and at what ask

  ~/chkm8/.venv/bin/python ~/costofexile-api/ops/pricing_report.py            # email it (nothing is sent on a day with no results)
  ~/chkm8/.venv/bin/python ~/costofexile-api/ops/pricing_report.py --print    # show it, send nothing
  ~/chkm8/.venv/bin/python ~/costofexile-api/ops/pricing_report.py --days 7   # a longer window
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time

TO = ["<redacted:owner-email>"]
ENV = {**os.environ, "KUBECONFIG": os.path.expanduser("~/.kube/r3lik-web.yaml"), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}
READ = """
import sqlite3, json, time, sys
since, wide = time.time() - float(sys.argv[1]) * 86400, time.time() - 7 * 86400
p = sqlite3.connect('/data/prices.sqlite'); m = sqlite3.connect('/data/market.sqlite')
runs = p.execute('select at, league, key, mode, total, first, n, div, wall, ceil, trial, cat from runs where at > ? order by at', (min(since, wide),)).fetchall()
try: gone = m.execute('select div, at, league from gone where at > ?', (since,)).fetchall()
except Exception: gone = []
print(json.dumps({'since': since, 'runs': runs, 'gone': gone}))
"""
NAMES = {"strict": "main search", "tight": "tighter search", "loose": "wider search", "widest": "widest search", None: "not reported (older page)"}
THIN = 8     # fewer matches than this: the price rests on a handful of sellers


def pod(code: str, *args: str) -> str:
    r = subprocess.run(["kubectl", "-n", "costofexile", "exec", "deploy/api", "--", "python", "-c", code, *args],
                       capture_output=True, text=True, timeout=90, env=ENV)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[:300])
    return r.stdout


def money(d: float) -> str:
    return f"{d:.2f} div" if d >= 0.1 else f"{d:.4f} div"


def pct(n: int, of: int) -> str:
    return f"{n} of {of} ({100 * n / of:.0f}%)" if of else "none"


def build(data: dict, days: float) -> tuple[str, str] | None:
    cols = ("at", "league", "key", "mode", "total", "first", "n", "div", "wall", "ceil", "trial", "cat")
    allruns = [dict(zip(cols, r)) for r in data["runs"]]
    runs = [r for r in allruns if r["at"] > data["since"]]
    if not runs:
        return None
    span = "24 hours" if days == 1 else f"{days:g} days"
    out = [f"Pricing results reported by helpers in the last {span}: {len(runs)}", ""]
    by = {}
    for r in runs:
        by.setdefault(r["league"], []).append(r)
    out.append("By league: " + ", ".join(f"{lg} {len(rs)}" for lg, rs in sorted(by.items(), key=lambda x: -len(x[1]))))
    out.append("")
    out.append("WHICH SEARCH DECIDED THE PRICE")
    for mode in ("strict", "tight", "loose", "widest", None):
        n = sum(1 for r in runs if r["mode"] == mode)
        if n:
            out.append(f"  {NAMES[mode]:28} {pct(n, len(runs))}")
    tr = [r for r in runs if r["trial"]]
    out.append(f"  decided by a trial rule (beta and dev only): {pct(len(tr), len(runs))}")
    out.append("")
    out.append("HOW MUCH EVIDENCE")
    known = [r for r in runs if r["total"] is not None]
    if known:
        thin = [r for r in known if r["total"] < THIN]
        deep = [r for r in known if r["total"] >= 300]
        out.append(f"  listings matched, median: {statistics.median(r['total'] for r in known):g}")
        out.append(f"  fewer than {THIN} matched (a handful of sellers): {pct(len(thin), len(known))}")
        out.append(f"  300 or more matched (look-alikes, floor prices): {pct(len(deep), len(known))}")
    lone = [r for r in runs if r["wall"] <= 1]
    out.append(f"  only one listing at the price: {pct(len(lone), len(runs))}")
    worth = [r for r in runs if r["div"] >= 0.5]
    if worth:
        out.append(f"  priced at 0.5 div or more: {len(worth)}, of which fewer than {THIN} matched: {sum(1 for r in worth if r['total'] is not None and r['total'] < THIN)}")
    out.append("")
    # trials: what the extra search changed
    tight = [r for r in runs if r["mode"] == "tight" and r["first"]]
    wide = [r for r in runs if r["mode"] == "loose" and (r["first"] or 0) >= 3]
    if tight or wide:
        out.append("WHAT THE TRIALS DID")
        if tight:
            out.append(f"  tighter search used {len(tight)} times: main search matched a median of {statistics.median(r['first'] for r in tight):g}, the tighter one {statistics.median(r['total'] for r in tight):g}")
        if wide:
            out.append(f"  wider search used {len(wide)} times where the live site would not widen: main search matched a median of {statistics.median(r['first'] for r in wide):g}, the wider one {statistics.median(r['total'] for r in wide):g}")
        out.append("")
    # steadiness: the same item (key) priced again at least an hour later, within a week
    seq = {}
    for r in allruns:
        seq.setdefault((r["league"], r["key"]), []).append(r)
    moves = []
    for (lg, key), rs in seq.items():
        if rs[-1]["at"] <= data["since"]:
            continue
        prev = next((x for x in reversed(rs[:-1]) if rs[-1]["at"] - x["at"] >= 3600), None)
        if prev and prev["div"] > 0 and rs[-1]["div"] > 0:
            f = max(rs[-1]["div"], prev["div"]) / min(rs[-1]["div"], prev["div"])
            moves.append((f, lg, prev, rs[-1]))
    out.append("HOW STEADY PRICES ARE (the same item priced again, an hour or more later)")
    if moves:
        big = [x for x in moves if x[0] >= 2]
        out.append(f"  items priced again: {len(moves)} · median change {statistics.median(f for f, *_ in moves):.2f}x · moved 2x or more: {pct(len(big), len(moves))}")
        for f, lg, a, b in sorted(moves, key=lambda x: -x[0])[:6]:
            if f < 1.5:
                break
            hours = (b["at"] - a["at"]) / 3600
            out.append(f"    {b['cat'] or 'item'} ({lg}): {money(a['div'])} -> {money(b['div'])} in {hours:.0f} h, {b['total'] if b['total'] is not None else '?'} matched now ({NAMES[b['mode']]})")
    else:
        out.append("  no item was priced twice yet")
    out.append("")
    gone = data["gone"]
    out.append("LISTINGS THAT LEFT THE MARKET (sold, taken down or re-priced)")
    out.append(f"  {len(gone)}" + (f", median ask {money(statistics.median(g[0] for g in gone))}" if gone else ""))
    out.append("")
    out.append("Read it like this: a healthy day has most prices resting on 8 to 300 matches, few with a single listing at")
    out.append("the price, and re-priced items moving well under 2x. Source: results helpers reported to our API; no trade")
    out.append("site requests were made for this report.")
    thin_share = f"{100 * len(thin) / len(known):.0f}% on fewer than {THIN} matches" if known else "no match counts yet"
    return f"CostofExile pricing report: {len(runs)} results, {thin_share}", "\n".join(out)


def main() -> int:
    days = float(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 1.0
    try:
        data = json.loads(pod(READ, str(days)))
    except Exception as e:
        print(time.strftime("%F %T"), "could not read results:", e)
        return 1
    rep = build(data, days)
    if not rep:
        if "--print" in sys.argv:
            print("no pricing results in this window")
        return 0
    if "--print" in sys.argv:
        print(rep[0] + "\n\n" + rep[1])
        return 0
    sys.path.insert(0, os.path.expanduser("~/chkm8"))
    import mailer
    ok = mailer.send_smtp(TO, rep[0], rep[1], log=lambda *a: None) == "sent"
    print(time.strftime("%F %T"), "sent" if ok else "not sent")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
