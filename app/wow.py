"""Auction house report for WoW: Forever: what to buy and hold, what to sell now, what to craft.

Prices come from Umbral Market's free API (https://umbralmarket.com/forever), which updates about
hourly. Their terms ask for a visible "Data by Umbral Market" link and item names linked to their
item pages, so the report does both. No Claude calls: it is arithmetic on price history.
"""
from __future__ import annotations

import logging
import re
import statistics as st
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from .config import Config, WowConfig
from .discord import clip
from .db import DB

log = logging.getLogger(__name__)

API = "https://umbralmarket.com/api/forever/v1"
SITE = "https://umbralmarket.com/forever"
UA = "claude-assistant-ah-report/1.0 (personal, twice daily)"
AH_CUT = 0.05  # the auction house keeps 5% of each sale

HERB = (7, 9)  # item class Trade Goods, subclass Herb
FISH_NAME = re.compile(r"^Raw |Snapper|Eel$|Salmon|Blackmouth|Smallfish|Mackerel|Lobster|Sagefish|Mightfish|Yellowtail", re.I)


@dataclass
class Market:
    rows: dict[int, dict]          # item id -> latest listing summary (copper prices)
    days: list[datetime]           # one entry per daily history column
    history: dict[str, list]       # item id (str) -> [[minp, mkt, med, qty] | None, ...] per day
    recipes: list[dict]            # recipes for the professions you have
    updated: datetime | None = None


# ---- fetching -----------------------------------------------------------------

def fetch(cfg: WowConfig) -> Market:
    with httpx.Client(base_url=API, timeout=60, headers={"User-Agent": UA}) as c:
        houses = c.get("/houses", params={"region": cfg.region})
        houses.raise_for_status()
        hj = houses.json()
        hset = next(s for s in hj["sets"] if s["set"] == cfg.realm_set)
        house = hset["houses"][cfg.faction]
        items = c.get("/items", params={"region": cfg.region, "set": cfg.realm_set, "faction": cfg.faction})
        items.raise_for_status()
        ij = items.json()
        hist = c.get("/history", params={"region": cfg.region, "house": house})
        hist.raise_for_status()
        hj2 = hist.json()
        recipes = []
        for prof in cfg.professions:
            r = c.get("/recipes", params={"profession": prof})
            if r.status_code == 200:
                recipes.extend(r.json().get("recipes", []))
    fields = ij["fields"]
    rows = {}
    for raw in ij["rows"]:
        d = dict(zip(fields, raw))
        if not d.get("bkey"):  # skip random-suffix variants ("of the Bear")
            rows[d["id"]] = d
    return Market(
        rows=rows,
        days=[datetime.fromtimestamp(t, timezone.utc) for t in hj2["days"]],
        history=hj2["items"],
        recipes=recipes,
        updated=datetime.fromtimestamp(hj["updated"], timezone.utc) if hj.get("updated") else None,
    )


# ---- analysis -----------------------------------------------------------------

def _daily(m: Market, iid: int) -> list[float]:
    return [d[1] for d in (m.history.get(str(iid)) or []) if d and d[1]]


def _now(r: dict) -> float:
    return r.get("mkt") or r.get("minp") or 0


def craft_cost(m: Market, rc: dict) -> float | None:
    total = 0.0
    for iid, qty in rc["reagents"]:
        r = m.rows.get(iid)
        if not r or not _now(r):
            return None  # vendor-only or not listed: unknown cost
        total += _now(r) * qty
    return total / (rc.get("qty") or 1)


def yours(m: Market) -> set[int]:
    """Items you gather or make: herbs, fish, and your recipes' products."""
    ids = {i for i, r in m.rows.items() if (r["cls"], r["sub"]) == HERB or FISH_NAME.search(r["name"] or "")}
    ids |= {rc["product"] for rc in m.recipes}
    return ids


def buys(m: Market, min_unit: int = 10000, max_hold_gold: int = 300, limit: int = 6) -> list[dict]:
    """Liquid items whose price swings around a stable level and sits near the bottom now."""
    cheaper_to_make = {rc["product"]: c for rc in m.recipes if (c := craft_cost(m, rc))}
    out = []
    for iid, r in m.rows.items():
        prices = _daily(m, iid)
        now, spd = _now(r), r.get("sold_per_day") or 0
        if len(prices) < 25 or spd < 5 or now < min_unit:
            continue
        if iid in cheaper_to_make and cheaper_to_make[iid] < now:
            continue  # you can make it for less than buying it
        med = st.median(prices)
        hi = sorted(prices)[int(len(prices) * 0.8)]  # a level it reaches regularly
        drift = st.median(prices[-10:]) / st.median(prices[:10]) - 1
        crosses = sum(1 for a, b in zip(prices, prices[1:]) if (a - med) * (b - med) < 0)
        swing = (hi - min(prices)) / med
        target = hi * (1 - AH_CUT)
        if drift < -0.25 or crosses < 4 or swing < 0.25 or now > 0.85 * med or target <= now:
            continue
        # No more than ~2 days of sales (so you can get out) and no more than max_hold_gold.
        hold = max(1, min(int(2 * spd), int(max_hold_gold * 10000 // now)))
        out.append({"id": iid, "name": r["name"], "now": now, "usual": med, "target": hi, "low": min(prices),
                    "per_unit": target - now, "pct": (target - now) / now, "spd": spd, "hold": hold,
                    "potential": (target - now) * hold})
    out.sort(key=lambda o: -o["potential"])
    return out[:limit]


def sells(m: Market, limit: int = 8) -> list[dict]:
    """Things you gather or make that are selling well above their usual price right now."""
    out = []
    for iid in yours(m):
        r = m.rows.get(iid)
        if not r:
            continue
        prices = _daily(m, iid)
        now, spd = _now(r), r.get("sold_per_day") or 0
        if len(prices) < 14 or spd < 5 or now < 2000:  # ignore sub-20-silver items
            continue
        med = st.median(prices)
        if now >= 1.3 * med:
            out.append({"id": iid, "name": r["name"], "now": now, "usual": med, "ratio": now / med, "spd": spd})
    out.sort(key=lambda o: -(o["now"] - o["usual"]) * min(o["spd"], 50))
    return out[:limit]


def crafts(m: Market, limit: int = 6) -> list[dict]:
    out = []
    for rc in m.recipes:
        prod = m.rows.get(rc["product"])
        cost = craft_cost(m, rc)
        if not prod or not cost or not _now(prod):
            continue
        cooldown = rc["name"].startswith("Transmute")
        spd = prod.get("sold_per_day") or 0
        profit = _now(prod) * (1 - AH_CUT) - cost
        if profit < 2 * 10000 or spd < (1 if cooldown else 5):
            continue
        out.append({"id": rc["product"], "name": rc["name"], "cost": cost, "sell": _now(prod) * (1 - AH_CUT),
                    "profit": profit, "spd": spd, "cooldown": cooldown, "skill": rc.get("skill")})
    out.sort(key=lambda o: -o["profit"] * min(o["spd"], 20))
    return out[:limit]


# ---- report -------------------------------------------------------------------

def gold(c: float) -> str:
    g = c / 10000
    return f"{g:,.0f}g" if g >= 100 else f"{g:,.1f}g" if g >= 1 else f"{c / 100:.0f}s"


def link(iid: int, name: str) -> str:
    return f"[{name}]({SITE}/item/{iid})"


def render(m: Market, cfg: WowConfig, when: str) -> tuple[str, str, str]:
    """Returns (title, markdown, one-line summary for the push)."""
    b, s, c = buys(m, cfg.min_buy_copper, cfg.max_hold_gold), sells(m), crafts(m)
    lines = []
    lines.append("## Buy and hold")
    if b:
        for o in b:
            lines.append(f"- **{link(o['id'], o['name'])}** {gold(o['now'])} (usual {gold(o['usual'])}, often "
                         f"{gold(o['target'])}): +{o['pct'] * 100:.0f}% after the cut. Sells {o['spd']:.0f}/day; "
                         f"hold up to {o['hold']} ({gold(o['hold'] * o['now'])}). Low {gold(o['low'])}.")
    else:
        lines.append("- Nothing liquid is unusually cheap right now.")
    lines.append("\n## Sell now (yours, priced high)")
    if s:
        for o in s:
            lines.append(f"- **{link(o['id'], o['name'])}** {gold(o['now'])}, {o['ratio']:.1f}x usual "
                         f"({gold(o['usual'])}). Sells {o['spd']:.0f}/day.")
    else:
        lines.append("- Your herbs, fish and potions are at normal prices.")
    lines.append("\n## Worth crafting")
    if c:
        for o in c:
            cd = " (cooldown: use it every time it's up)" if o["cooldown"] else ""
            lines.append(f"- **{link(o['id'], o['name'])}**: materials {gold(o['cost'])}, sells {gold(o['sell'])} "
                         f"after the cut, **+{gold(o['profit'])}** each. Sells {o['spd']:.0f}/day.{cd}")
    else:
        lines.append("- No recipe of yours clears 2g profit right now.")
    stamp = f"Prices from {m.updated:%b %d %H:%M} UTC. " if m.updated else ""
    lines.append(f"\n{stamp}Usual = median of the price history (up to 90 days); materials priced at market (what you'd get selling them). "
                 f"Data by [Umbral Market]({SITE}).")
    title = f"AH {when} report"
    bits = []
    if b:
        bits.append("Buy " + ", ".join(o["name"] for o in b[:2]))
    if s:
        bits.append("Sell " + ", ".join(o["name"] for o in s[:2]))
    if c:
        bits.append(f"Craft {c[0]['name']} +{gold(c[0]['profit'])}")
    return title, "\n".join(lines), " · ".join(bits) or "Nothing stands out today."


def embed(m: Market, cfg: WowConfig, when: str) -> dict:
    """The same report as a compact Discord card."""
    b, s, c = buys(m, cfg.min_buy_copper, cfg.max_hold_gold), sells(m), crafts(m)
    fields = [
        {"name": "🛒 Buy now, sell later", "value": clip([
            f"**{link(o['id'], o['name'])}**\nBuy up to {o['hold']} at {gold(o['now'])}. List them at {gold(o['target'])} "
            f"and make about **{gold(o['per_unit'])} each** (total {gold(o['per_unit'] * o['hold'])})."
            for o in b] or ["Nothing is unusually cheap right now."])},
        {"name": "💰 Sell yours now", "value": clip([
            f"**{link(o['id'], o['name'])}**: going for {gold(o['now'])}, usually {gold(o['usual'])}."
            for o in s] or ["Your herbs, fish and potions are at normal prices."])},
        {"name": "⚗️ Craft and sell", "value": clip([
            f"**{link(o['id'], o['name'])}**: costs {gold(o['cost'])} to make, sells for {gold(o['sell'])}, "
            f"**{gold(o['profit'])} profit** each." + (" Daily cooldown, so do it every time." if o["cooldown"] else "")
            for o in c] or ["Nothing is worth crafting right now."])},
    ]
    stamp = f"Prices {m.updated:%b %d %H:%M} UTC · " if m.updated else ""
    return {
        "title": f"AH {when} report", "url": SITE, "color": 0xE8B44C,
        "description": f"Alliance PvE · {', '.join(p.title() for p in cfg.professions)}",
        "fields": fields,
        "footer": {"text": f"{stamp}Profits are after the 5% AH cut. Buy amounts are about 2 days of sales, max "
                           f"{cfg.max_hold_gold}g per item. Data by Umbral Market (umbralmarket.com)"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def run_report(cfg: Config, db: DB, when: str | None = None) -> dict:
    from . import discord, notify

    if when is None:
        from zoneinfo import ZoneInfo
        when = "morning" if datetime.now(ZoneInfo(cfg.timezone)).hour < 12 else "evening"
    m = fetch(cfg.wow)
    if discord.wanted(cfg.wow.deliver):
        try:
            discord.post(embed(m, cfg.wow, when), image="murloc.webp")
            log.info("AH %s report posted to Discord", when)
            return {"discord": True}
        except Exception as e:  # the channel or webhook is gone: keep the report in the app
            log.warning("posting to Discord failed (%s); using Reports", type(e).__name__)
    title, content, summary = render(m, cfg.wow, when)
    rid = db.add_report("WoW auction house", title, content)
    notify.send(cfg, db, title, summary, priority=3, click=f"/?tab=brief&report={rid}",
                tags=["moneybag"], tag=f"report-{rid}")
    log.info("AH report %s: %s", rid, summary)
    return {"id": rid, "summary": summary}
