"""Link previews for shared characters.

Discord, X, iMessage and friends never see the part of a URL after "#", so a costofexile.com/character.html#s=<id>
link can't have its own preview. Share links therefore point at https://s.costofexile.com/<id>: this module answers
there with a tiny HTML page carrying Open Graph tags (title, description, a 1200x630 card image) that immediately
forwards real visitors to the character page. Link-preview bots read the tags and stop; people never notice.

The card is drawn with Pillow from the shared payload (name, class, level, league, gear value) and cached on disk,
because a shared character never changes.
"""
from __future__ import annotations

import base64
import re
import html
import json
import zlib
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ASSETS = Path(__file__).parent / "assets"
SITE = "https://costofexile.com"
W, H = 1200, 630
CARD_V = 4   # bump when the card layout changes: new image URL (preview caches refetch) and new cache file
INK, INK2, INK3 = (236, 235, 240), (169, 168, 182), (111, 110, 124)
HC, SC, DIV = (226, 74, 82), (88, 196, 132), (232, 200, 112)


def decode(packed: str) -> dict:
    """The site's share format: JSON -> raw deflate -> base64url."""
    raw = base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4))
    p = json.loads(zlib.decompress(raw, -15, bufsize=1 << 16)[: 1 << 20])
    if p.get("v") != 1 or not isinstance(p.get("char"), dict):
        raise ValueError("not a share payload")
    return p


def _clip(s, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def summary(p: dict) -> dict:
    c = p["char"]
    league = _clip(p.get("league") or c.get("league") or "", 40)
    level = int(c["level"]) if str(c.get("level") or "").isdigit() else None
    asc = c.get("asc") if c.get("asc") not in (None, "", "—") else None
    cls = _clip(asc or c.get("cls") or "", 24)                  # the ascendancy when there is one, else the class
    base_cls = _clip(c.get("cls") or "", 24) if asc and c.get("cls") and c.get("cls") != asc else ""
    bits = [f"Level {level}" if level else "", cls + (f" ({base_cls})" if base_cls else "")]
    total = p.get("total")
    value = None
    if isinstance(total, (int, float)) and total >= 0:
        # no comma grouping (commas read as decimals in much of Europe); thin space for thousands
        value = f"{total:.1f} div" if total < 100 else f"{total:,.0f} div".replace(",", "\u202f")
    when = ""
    if isinstance(p.get("at"), (int, float)):
        when = datetime.fromtimestamp(p["at"] / 1000, timezone.utc).strftime("%-d %b %Y")
    name = _clip(c.get("name") or "", 28)
    # unnamed characters carry the site's fallback name ("Witchhunter · Lv 88"): don't repeat it next to the build
    fallback = not name or bool(re.fullmatch(r".+ · Lv \d+", name))
    conf = None      # overall price confidence, worked out by the page: {score 0-100, word, mix [high%, fair%, low%]}
    k = p.get("conf")
    if (isinstance(k, dict) and isinstance(k.get("score"), (int, float)) and 0 <= k["score"] <= 100 and k.get("word") in ("low", "fair", "good", "high", "very high")
            and isinstance(k.get("mix"), list) and len(k["mix"]) == 3 and all(isinstance(x, (int, float)) and 0 <= x <= 100 for x in k["mix"])):
        conf = {"score": int(round(k["score"])), "word": "high" if k["word"] == "good" else k["word"],   # links made before the tiers became high / fair / low say "good"
                "mix": [float(x) for x in k["mix"]]}
    return {"name": name if not fallback else (cls or "A character"), "fallback": fallback, "conf": conf,
            "meta": " · ".join(b for b in bits if b),
            "level": level, "cls": cls, "base_cls": base_cls,
            "league": league, "hc": league.startswith("HC "), "value": value, "when": when,
            "items": len(c.get("items") or []), "died": bool(p.get("died") or c.get("diedInHC"))}


SLOTS = {"weapon": "Weapon", "offhand": "Off-hand", "helmet": "Helmet", "body": "Body armour", "gloves": "Gloves", "boots": "Boots",
         "amulet": "Amulet", "belt": "Belt"}
MARKS = {"corrupted": "corrupted", "fractured": "has a fractured mod", "desecrated": "has a desecrated mod", "sanctified": "sanctified", "mirrored": "mirrored"}


def _div(v) -> str:
    return f"{v:.0f} div" if v >= 100 else f"{v:.1f} div" if v >= 10 else f"{v:.2f} div" if v >= 0.1 else f"{v:.3f} div"


def text(p: dict) -> dict:
    """The shared character in plain words, for readers that don't run the page's scripts (AI assistants above all):
    {head: [lines], items: [{title, price, lines}]}. Everything here was typed by whoever made the link, so it is
    clipped, and the caller escapes it."""
    s, c = summary(p), p["char"]
    day = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%-d %b %Y") if isinstance(ms, (int, float)) and ms > 0 else ""
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    head = [" · ".join(x for x in [s["meta"], _clip(c.get("stage") or "", 20), s["league"]] if x)]
    if s["died"]:
        head.append("This character died in Hardcore.")
    if s["value"]:
        head.append(f"Gear value: {s['value']} (Divine Orbs) at {s['league'] or 'league'} prices" + (f", as priced on {s['when']}" if s["when"] else "") + ".")
    if s["conf"]:
        g, f, l = s["conf"]["mix"]
        head.append(f"Price confidence overall: {s['conf']['word']} ({s['conf']['score']}/100). By share of value: {g:g}% high, {f:g}% fair, {l:g}% low.")
    st = c.get("stats") if isinstance(c.get("stats"), dict) else {}
    bits = [f"{k} {int(st[key])}" for key, k in (("life", "Life"), ("es", "Energy Shield"), ("mana", "Mana"), ("spirit", "Spirit")) if num(st.get(key))]
    res = st.get("res") if isinstance(st.get("res"), dict) else {}
    rs = [f"{k} {int(res[k][0])}%" for k in ("fire", "cold", "lightning", "chaos") if isinstance(res.get(k), list) and res[k] and num(res[k][0])]
    if bits or rs:
        head.append("Stats from the build: " + ", ".join(bits) + ("; resistances " + ", ".join(rs) if rs else "") + ".")
    px, upx = (p.get("px") if isinstance(p.get("px"), list) else []), (p.get("upx") if isinstance(p.get("upx"), list) else [])
    items = []
    for i, it in enumerate((c.get("items") or [])[:60]):
        if not isinstance(it, dict):
            continue
        slot = str(it.get("slot") or "")
        kind = SLOTS.get(slot) or re.sub(r"\d+$", "", slot).capitalize() or "Item"
        name, base, rarity = _clip(it.get("name") or "", 80), _clip(it.get("base") or "", 60), _clip(it.get("rarity") or "", 10)
        title = f"{kind}: {name}" + (f" ({rarity} {base})" if base and base != name else f" ({rarity})" if rarity else "")
        q, u = (px[i] if i < len(px) else None), (upx[i] if i < len(upx) else None)
        if isinstance(q, dict) and num(q.get("div")):
            n = q.get("total") if num(q.get("total")) else q.get("listings")
            price = _div(q["div"]) + ", from a trade search" + (f" with {int(n)} similar listing{'' if n == 1 else 's'}" if num(n) else "") + (f" on {day(q.get('at'))}" if day(q.get("at")) else "")
        elif num(u):
            price = _div(u) + ", the market price for this " + ("unique" if rarity == "unique" else "kind of item")
        else:
            price = "not priced"
        facts = [f"item level {int(it['ilvl'])}" if num(it.get("ilvl")) and it["ilvl"] else "", f"quality {int(it['quality'])}%" if num(it.get("quality")) and it["quality"] else ""]
        facts += [MARKS[m] for m in (it.get("markers") or []) if isinstance(m, str) and m in MARKS]
        lines = [", ".join(x for x in facts if x)]
        for label, key in (("Implicit", "imp"), ("Rune", "rmods")):
            lines += [f"{label}: {_clip(m, 160)}" for m in (it.get(key) or [])[:6] if isinstance(m, str)]
        lines += [_clip(m, 160) for m in (it.get("mods") or [])[:16] if isinstance(m, str)]
        items.append({"title": title, "price": price, "lines": [x for x in lines if x]})
    return {"head": head, "items": items}


def page(sid: str, p: dict, base: str, full: bool = False, script_fwd: bool = False) -> str:
    """full: also say the character in plain text (see text()); every share link is served this way.
    script_fwd: forward people on with a script, which browsers run and page fetchers (AI assistants) don't.
    ?text=1 turns it off, for a page that stays put."""
    s = summary(p)
    t = None
    if full:
        try:
            t = text(p)
        except Exception:        # a payload shaped in a way text() didn't expect still gets its preview and its forward
            t = None
    who = " ".join(x for x in [f"Lv {s['level']}" if s["level"] else "", s["cls"]] if x)
    title = who if s["fallback"] and who else f"{s['name']}, {who}" if who else s["name"]
    title += f": {s['value']} of gear" if s["value"] else " on CostofExile"
    desc = " · ".join(x for x in [s["meta"], s["league"], f"{s['items']} items priced at market value"] if x)
    if s["conf"]:
        desc += f" · price confidence {s['conf']['word']} ({s['conf']['score']}/100)"
    if s["died"]:
        desc = "☠ Died in Hardcore · " + desc
    # the league shows in the address ("?lg=hc" / "?lg=sc"; one that died in Hardcore stays hc). A label only: the
    # page takes the league from the character, and a link without it opens the same.
    lg = "hc" if s["hc"] or s["died"] else "sc" if s["league"] else ""
    target = f"{SITE}/character.html{'?lg=' + lg if lg else ''}#s={sid}"
    e = lambda x: html.escape(x, quote=True)
    # The text version does not forward: a fetcher that follows the forward lands on the script-drawn character
    # page and reads nothing (Google's AI mode did exactly that).
    # Google's AI mode read the text with the script forward in place, and lost it to the meta refresh.
    fwd = (f'<link rel="canonical" href="{e(base)}/{sid}">' + (f'\n<script>location.replace({json.dumps(target)})</script>' if script_fwd else "") if t else
           f'<meta http-equiv="refresh" content="0;url={e(target)}">\n<link rel="canonical" href="{e(target)}">\n<script>location.replace({json.dumps(target)})</script>')
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>{e(title)} · CostofExile</title>
<meta name="robots" content="noindex">
<meta property="og:site_name" content="CostofExile">
<meta property="og:type" content="website">
<meta property="og:title" content="{e(title)}">
<meta property="og:description" content="{e(desc)}">
<meta property="og:url" content="{e(base)}/{sid}">
<meta property="og:image" content="{e(base)}/{sid}.png?v={CARD_V}">
<meta property="og:image:width" content="{W}"><meta property="og:image:height" content="{H}">
<meta name="twitter:card" content="summary_large_image">
<meta name="theme-color" content="{'#e24a52' if s['hc'] else '#58c484'}">
{fwd}
</head><body style="background:#09090b;color:#ecebf0;font-family:Georgia,serif">
<p>{"Open" if t else "Opening"} <a style="color:#ecebf0" href="{e(target)}">{e(s['name'])} on CostofExile</a>{"" if t else "…"}</p>
{"" if not t else f'''<main>
<h1>{e(title)}</h1>
{"".join(f"<p>{e(x)}</p>" + chr(10) for x in t["head"])}<p>A Path of Exile 2 character shared from CostofExile (costofexile.com), which prices a character's gear from the trade market. Prices are estimates from what sellers were asking when the link was made, not sale prices. The full page, with each item's price evidence, is at {e(target)}</p>
<h2>Gear, {len(t["items"])} items</h2>
{"".join(f"<section><h3>{e(i['title'])}</h3>{chr(10)}<p>Price: {e(i['price'])}</p>{chr(10)}<ul>" + "".join(f"<li>{e(x)}</li>" for x in i["lines"]) + "</ul></section>" + chr(10) for i in t["items"])}</main>
'''}</body></html>"""


def _font(name: str, size: int, weight: int | None = None) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(ASSETS / name), size)
    if weight:
        try:
            f.set_variation_by_axes([weight])
        except Exception:
            pass
    return f


def _fit(draw, text, name, size, weight, max_w):
    while size > 20:
        f = _font(name, size, weight)
        if draw.textlength(text, font=f) <= max_w:
            return f
        size -= 4
    return _font(name, size, weight)


def card(p: dict) -> bytes:
    s = summary(p)
    acc = HC if s["hc"] else SC
    # background: near-black with a soft glow in the league colour behind the sigil
    img = Image.new("RGB", (W, H), (9, 9, 11))
    glow = Image.new("RGB", (W, H), (0, 0, 0))
    ImageDraw.Draw(glow).ellipse((40, 90, 480, 530), fill=tuple(int(c * 0.22) for c in acc))
    img = Image.blend(img, glow.filter(ImageFilter.GaussianBlur(90)), 0.9)
    d = ImageDraw.Draw(img)
    d.rectangle((24, 24, W - 25, H - 25), outline=(42, 42, 51), width=2)
    sig = Image.open(ASSETS / "sigil.png").convert("RGBA")
    img.paste(sig, (130, (H - sig.height) // 2 - 10), sig)

    x, max_w = 470, W - 470 - 70
    d.text((x, 70), "costofexile.com", font=_font("IBMPlexMono-Medium.ttf", 22), fill=INK3, spacing=4)
    y = 128
    f_name = _fit(d, s["name"], "MarcellusSC-Regular.ttf", 84, None, max_w)
    d.text((x, y), s["name"], font=f_name, fill=INK)
    y += f_name.size + 26
    # build line: [LEVEL 74]  Witchhunter  Mercenary
    if s["level"] or s["cls"]:
        bx = x
        if s["level"]:
            f_l, f_n = _font("MarcellusSC-Regular.ttf", 26), _font("MarcellusSC-Regular.ttf", 44)
            lw, nw = d.textlength("Level", font=f_l), d.textlength(str(s["level"]), font=f_n)
            box = (bx, y - 4, bx + lw + nw + 44, y + 54)
            d.rectangle(box, fill=tuple(int(c * 0.16) for c in acc), outline=tuple(int(c * 0.7) for c in acc), width=2)
            d.text((bx + 16, y + 17), "Level", font=f_l, fill=INK2)
            d.text((bx + 28 + lw, y + 2), str(s["level"]), font=f_n, fill=acc)
            bx = box[2] + 22
        if s["cls"] and not s["fallback"]:   # an unnamed character already shows its ascendancy as the name
            f_c = _fit(d, s["cls"], "MarcellusSC-Regular.ttf", 48, None, x + max_w - bx)
            d.text((bx, y + 2), s["cls"], font=f_c, fill=INK)
            bx += d.textlength(s["cls"], font=f_c) + 16
        if s["base_cls"] and s["fallback"]:
            d.text((bx, y + 17), s["base_cls"], font=_font("MarcellusSC-Regular.ttf", 30), fill=INK3)
        elif s["cls"] and not s["fallback"]:
            if s["base_cls"] and bx + d.textlength(s["base_cls"], font=_font("MarcellusSC-Regular.ttf", 30)) < x + max_w:
                d.text((bx, y + 17), s["base_cls"], font=_font("MarcellusSC-Regular.ttf", 30), fill=INK3)
        y += 72
    if s["value"]:
        d.text((x, y + 18), "GEAR VALUE", font=_font("IBMPlexMono-Medium.ttf", 20), fill=INK3)
        f_val = _fit(d, s["value"], "IBMPlexMono-Medium.ttf", 92, None, max_w)
        d.text((x, y + 46), s["value"], font=f_val, fill=acc)
        y += 46 + f_val.size + 26
    # league badge (+ death mark)
    f_b = _font("IBMPlexMono-Medium.ttf", 22)
    badge = s["league"].upper()
    if badge:
        bw = d.textlength(badge, font=f_b)
        by = min(y + 10, H - 120)
        d.rectangle((x, by, x + bw + 28, by + 42), outline=acc, width=2)
        d.text((x + 14, by + 8), badge, font=f_b, fill=acc)
        if s["died"]:
            d.text((x + bw + 48, by + 8), "DIED IN HC", font=f_b, fill=HC)
    foot = f"{s['items']} items · shared {s['when']}" if s["when"] else f"{s['items']} items"
    f_f = _font("IBMPlexMono-Medium.ttf", 20)
    d.text((x, H - 70), foot, font=f_f, fill=INK3)
    if s["conf"]:    # price confidence, top right: the word and score, over a bar of the value that is good / fair / low
        k, cw = s["conf"], 380
        cx = x + max_w - cw
        col = {"low": HC, "fair": DIV, "good": SC, "high": SC, "very high": SC}[k["word"]]
        d.text((cx, 70), "PRICE CONFIDENCE", font=f_f, fill=INK3)
        lab = f"{k['word'].upper()} {k['score']}/100"
        d.text((cx + cw - d.textlength(lab, font=f_f), 70), lab, font=f_f, fill=col)
        tot, bx = sum(k["mix"]) or 1, cx
        for share, c in zip(k["mix"], (SC, DIV, HC)):
            w = round(cw * share / tot)
            if w > 0:
                d.rectangle((bx, 104, min(bx + w, cx + cw) - 1, 113), fill=c)
            bx += w
    buf = BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
