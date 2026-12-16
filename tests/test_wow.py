from datetime import datetime, timedelta, timezone

from app.config import WowConfig
from app.wow import Market, crafts, gathers, render, sells

G = 10000  # copper per gold
DAYS = [datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(days=i) for i in range(35)]


def row(iid, name, mkt, spd=50, cls=7, sub=6):
    return {"id": iid, "name": name, "mkt": mkt, "minp": mkt, "sold_per_day": spd, "cls": cls, "sub": sub, "bkey": ""}


def series(values):
    return [[v, v, v, 10] for v in values]


def market(rows, history, recipes=()):
    return Market({r["id"]: r for r in rows}, DAYS, {str(k): series(v) for k, v in history.items()},
                  list(recipes), DAYS[-1])


def test_gathers_lists_fast_selling_herbs_and_raw_fish_at_a_cautious_price():
    rows = [row(1, "Dreamfoil", 80 * 100, spd=3000, sub=9), row(2, "Slow Herb", 5 * G, spd=10, sub=9),
            row(3, "Raw Salmon", 20 * 100, spd=500, cls=0, sub=5), row(4, "Baked Salmon", 90 * 100, spd=500, cls=0, sub=5),
            row(5, "Leather", 2 * G, spd=900)]
    m = market(rows, {1: [60 * 100] * 35, 2: [5 * G] * 35, 3: [20 * 100] * 35, 4: [90 * 100] * 35, 5: [2 * G] * 35})
    got = gathers(m, ["herbalism", "fishing"])
    assert [(o["name"], o["price"]) for o in got] == [("Dreamfoil", 60 * 100), ("Raw Salmon", 20 * 100)]
    assert [o["name"] for o in gathers(m, ["fishing"])] == ["Raw Salmon"]


def craft_market(now, history, cost=G, name="Potion", spd=100):
    return market([row(1, "Potion", now, spd=spd), row(2, "Herb", cost)], {1: history, 2: [cost] * 35},
                  [{"name": name, "product": 1, "qty": 1, "reagents": [[2, 1]], "skill": 200}])


def test_crafts_stay_small_and_ignore_price_spikes():
    good = crafts(craft_market(2 * G, [2 * G] * 35), max_gold=5)[0]
    assert good["make"] == 5 and round(good["profit"]) == 9000  # 5g of materials; 2g less the 5% cut
    assert crafts(craft_market(2 * G, [2 * G] * 35, spd=30))[0]["make"] == 3  # a tenth of a day's sales
    assert crafts(craft_market(3 * G, [G] * 34 + [3 * G])) == []  # only today's price is high
    assert crafts(craft_market(20 * G, [20 * G] * 35, cost=6 * G), max_gold=5) == []  # over budget
    assert crafts(craft_market(2 * G, [2 * G] * 35, spd=5)) == []  # too slow to sell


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
    c = crafts(m, max_gold=20)
    assert c[0]["cooldown"] and abs(c[0]["profit"] / G - 13.45) < 0.01
    title, body, summary = render(m, WowConfig(max_craft_gold=20), "morning")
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
    e = wow.embed(m, WowConfig(max_craft_gold=20), "evening")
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
