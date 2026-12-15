from datetime import datetime, timedelta, timezone

from app.config import WowConfig
from app.wow import Market, buys, crafts, render, sells

G = 10000  # copper per gold
DAYS = [datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(days=i) for i in range(35)]


def row(iid, name, mkt, spd=50, cls=7, sub=6):
    return {"id": iid, "name": name, "mkt": mkt, "minp": mkt, "sold_per_day": spd, "cls": cls, "sub": sub, "bkey": ""}


def series(values):
    return [[v, v, v, 10] for v in values]


def market(rows, history, recipes=()):
    return Market({r["id"]: r for r in rows}, DAYS, {str(k): series(v) for k, v in history.items()},
                  list(recipes), DAYS[-1])


SWINGING = [30 * G, 40 * G, 35 * G] * 11 + [30 * G, 40 * G]  # bounces between 30g and 40g
SLIDING = [60 * G - i * G for i in range(35)]  # falls steadily from 60g to 26g


def test_buys_want_a_dip_in_a_swinging_market():
    m = market(
        [row(1, "Salt", 22 * G), row(2, "Sliding", 22 * G), row(3, "Illiquid", 22 * G, spd=1)],
        {1: SWINGING, 2: SLIDING, 3: SWINGING},
    )
    got = buys(m)
    assert [o["name"] for o in got] == ["Salt"]
    salt = got[0]
    assert salt["target"] == 40 * G and salt["usual"] == 35 * G
    assert salt["hold"] == 13  # 300g budget at 22g, under 2 days of sales (100)


def test_buys_skip_things_you_can_make_cheaper():
    reagent = row(10, "Ore", 1 * G, spd=500)
    m = market([row(1, "Bar", 22 * G), reagent], {1: SWINGING, 10: [G] * 35},
               [{"name": "Smelt Bar", "product": 1, "qty": 1, "reagents": [[10, 2]]}])
    assert buys(m) == []


def test_sells_flag_your_herbs_when_high():
    herb = row(5, "Dreamfoil", 75 * 100, spd=5000, cls=7, sub=9)
    other = row(6, "Not mine", 75 * 100, spd=5000, cls=7, sub=6)
    m = market([herb, other], {5: [25 * 100] * 35, 6: [25 * 100] * 35})
    got = sells(m)
    assert [o["name"] for o in got] == ["Dreamfoil"] and round(got[0]["ratio"]) == 3


def test_crafts_and_render():
    rows = [row(1, "Arcanite Bar", 26 * G, spd=80), row(2, "Thorium Bar", G // 4), row(3, "Arcane Crystal", 11 * G)]
    rec = [{"name": "Transmute: Arcanite", "product": 1, "qty": 1, "reagents": [[2, 1], [3, 1]], "skill": 275}]
    m = market(rows, {1: [26 * G] * 35, 2: [G // 4] * 35, 3: [11 * G] * 35}, rec)
    c = crafts(m)
    assert c[0]["cooldown"] and abs(c[0]["profit"] / G - 13.45) < 0.01
    title, body, summary = render(m, WowConfig(), "morning")
    assert title == "AH morning report"
    assert "Data by [Umbral Market](https://umbralmarket.com/forever)" in body
    assert "(https://umbralmarket.com/forever/item/1)" in body
    assert "Craft Transmute: Arcanite" in summary


def test_discord_card(monkeypatch):
    import json
    import httpx
    from app import discord, wow
    rows = [row(1, "Arcanite Bar", 26 * G, spd=80), row(2, "Thorium Bar", G // 4), row(3, "Arcane Crystal", 11 * G)]
    rec = [{"name": "Transmute: Arcanite", "product": 1, "qty": 1, "reagents": [[2, 1], [3, 1]], "skill": 275}]
    m = market(rows, {1: [26 * G] * 35, 2: [G // 4] * 35, 3: [11 * G] * 35}, rec)
    e = wow.embed(m, WowConfig(), "evening")
    assert e["title"] == "AH evening report" and len(e["fields"]) == 3
    assert "Umbral Market" in e["footer"]["text"]
    assert "(https://umbralmarket.com/forever/item/1)" in e["fields"][2]["value"] and "profit** each" in e["fields"][2]["value"]
    assert all(len(f["value"]) <= 1024 for f in e["fields"])
    assert discord.clip(["x" * 600, "y" * 600]) == "x" * 600

    sent = {}
    def fake_post(url, data, files, timeout):
        sent.update(url=url, payload=json.loads(data["payload_json"]), files=files)
        return httpx.Response(204, request=httpx.Request("POST", url))
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.test/hook")
    monkeypatch.setattr(discord.httpx, "post", fake_post)
    discord.post(e, image="murloc.webp")
    assert sent["payload"]["embeds"][0]["image"]["url"] == "attachment://murloc.webp"
    assert sent["payload"]["allowed_mentions"] == {"parse": []}
    assert sent["files"]["files[0]"][0] == "murloc.webp" and len(sent["files"]["files[0]"][1]) > 1000
