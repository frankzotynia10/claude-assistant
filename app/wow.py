"""Auction house report for WoW: Forever: what to gather, what to sell now, what to craft cheaply.

It never suggests buying things to resell: checked against past prices, that mostly lost money on
anything over about 10 silver. Crafts use a cautious sale price and a small materials budget.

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


COOKED = re.compile(r"Baked|Boiled|Broiled|Cooked|Filet|Grilled|Poached|Smoked|Steak|Stew|Bisque|Chowder", re.I)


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


def steady(m: Market, iid: int) -> float | None:
    """A cautious sale price: today's, or the past week's middle price if that's lower."""
    r = m.rows.get(iid)
    week = _daily(m, iid)[-7:]
    if not r or not _now(r) or len(week) < 4:
        return None
    return min(_now(r), st.median(week))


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


def gathers(m: Market, professions: list[str], limit: int = 5) -> list[dict]:
    """The best-paying herbs and raw fish that sell quickly. Costs nothing but time."""
    out = []
    for iid, r in m.rows.items():
        name = r["name"] or ""
        herb = "herbalism" in professions and (r["cls"], r["sub"]) == HERB
        fish = "fishing" in professions and FISH_NAME.search(name) and not COOKED.search(name)
        spd, price = r.get("sold_per_day") or 0, steady(m, iid)
        if (herb or fish) and price and spd >= 200:
            out.append({"id": iid, "name": name, "price": price, "spd": spd})
    out.sort(key=lambda o: -o["price"])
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


def crafts(m: Market, max_gold: int = 5, limit: int = 5) -> list[dict]:
    """Recipes that still pay at a cautious sale price, with at most max_gold of materials tied up."""
    out, cooldowns = [], []
    for rc in m.recipes:
        prod = m.rows.get(rc["product"])
        cost, price = craft_cost(m, rc), steady(m, rc["product"])
        if not prod or not cost or not price or cost > max_gold * 10000:
            continue
        sell, spd = price * (1 - AH_CUT), prod.get("sold_per_day") or 0
        profit = sell - cost
        if profit < max(1000, 0.2 * cost) or spd < 20:  # at least 10 silver and 20%
            continue
        cooldown = rc["name"].startswith("Transmute")
        # Stay inside the budget, and under a tenth of a day's sales so they don't sit unsold.
        make = 1 if cooldown else max(1, min(int(max_gold * 10000 // cost), int(spd // 10)))
        (cooldowns if cooldown else out).append(
            {"id": rc["product"], "name": rc["name"], "cost": cost, "sell": sell, "profit": profit, "make": make,
             "spd": spd, "cooldown": cooldown, "skill": rc.get("skill")})
    out.sort(key=lambda o: -o["profit"] * o["make"])
    cooldowns.sort(key=lambda o: -o["profit"])
    return (cooldowns[:2] + out)[:limit]


# ---- report -------------------------------------------------------------------

def gold(c: float) -> str:
    g = c / 10000
    return f"{g:,.0f}g" if g >= 100 else f"{g:,.1f}g" if g >= 1 else f"{c / 100:.0f}s"


def link(iid: int, name: str) -> str:
    return f"[{name}]({SITE}/item/{iid})"


def _craft_note(o: dict) -> str:
    if o["cooldown"]:
        return "Has a cooldown, so pick one transmute."
    return f"Make up to {o['make']} ({gold(o['make'] * o['cost'])} of materials)."


def render(m: Market, cfg: WowConfig, when: str) -> tuple[str, str, str]:
    """Returns (title, markdown, one-line summary for the push)."""
    g, s, c = gathers(m, cfg.professions), sells(m), crafts(m, cfg.max_craft_gold)
    lines = ["## Worth gathering"]
    if g:
        for o in g:
            lines.append(f"- **{link(o['id'], o['name'])}** about {gold(o['price'])} each. Sells {o['spd']:,.0f}/day.")
    else:
        lines.append("- Nothing you gather stands out right now.")
    lines.append("\n## Sell now (yours, priced high)")
    if s:
        for o in s:
            lines.append(f"- **{link(o['id'], o['name'])}** {gold(o['now'])}, {o['ratio']:.1f}x usual "
                         f"({gold(o['usual'])}). Sells {o['spd']:.0f}/day.")
    else:
        lines.append("- Your herbs, fish and potions are at normal prices.")
    lines.append("\n## Small crafts")
    if c:
        for o in c:
            skill = f" Needs skill {o['skill']}." if o["skill"] else ""
            lines.append(f"- **{link(o['id'], o['name'])}**: materials {gold(o['cost'])}, sells {gold(o['sell'])} "
                         f"after the cut, **+{gold(o['profit'])}** each. {_craft_note(o)}{skill}")
    else:
        lines.append(f"- No recipe is a safe profit on {cfg.max_craft_gold}g of materials right now.")
    stamp = f"Prices from {m.updated:%b %d %H:%M} UTC. " if m.updated else ""
    lines.append(f"\n{stamp}Gathering and craft prices are cautious: today's, or the past week's middle price if "
                 f"that's lower. Usual = median of the price history (up to 90 days). "
                 f"Data by [Umbral Market]({SITE}).")
    bits = []
    if s:
        bits.append("Sell " + ", ".join(o["name"] for o in s[:2]))
    if c:
        bits.append(f"Craft {c[0]['name']} +{gold(c[0]['profit'])}")
    if g:
        bits.append("Gather " + ", ".join(o["name"] for o in g[:2]))
    return f"AH {when} report", "\n".join(lines), " · ".join(bits) or "Nothing stands out today."


def embed(m: Market, cfg: WowConfig, when: str) -> dict:
    """The same report as a compact Discord card."""
    g, s, c = gathers(m, cfg.professions), sells(m), crafts(m, cfg.max_craft_gold)
    fields = [
        {"name": "🌿 Worth gathering", "value": clip([
            f"**{link(o['id'], o['name'])}**: about {gold(o['price'])} each."
            for o in g] or ["Nothing you gather stands out right now."])},
        {"name": "💰 Sell yours now", "value": clip([
            f"**{link(o['id'], o['name'])}**: going for {gold(o['now'])}, usually {gold(o['usual'])}."
            for o in s] or ["Your herbs, fish and potions are at normal prices."])},
        {"name": "⚗️ Small crafts", "value": clip([
            f"**{link(o['id'], o['name'])}**: costs {gold(o['cost'])} to make, sells for {gold(o['sell'])}, "
            f"**{gold(o['profit'])} profit** each. {_craft_note(o)}"
            for o in c] or [f"No recipe is a safe profit on {cfg.max_craft_gold}g of materials right now."])},
    ]
    stamp = f"Prices {m.updated:%b %d %H:%M} UTC · " if m.updated else ""
    return {
        "title": f"AH {when} report", "url": SITE, "color": 0xE8B44C,
        "description": f"{cfg.faction.title()} · {', '.join(p.title() for p in cfg.professions)}",
        "fields": fields,
        "footer": {"text": f"{stamp}Cautious prices, after the 5% AH cut on crafts. At most {cfg.max_craft_gold}g of "
                           f"materials per recipe. Data by Umbral Market (umbralmarket.com)"},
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
