"""Merch & sponsors (flavrbot/promos.py, the "promos" Core message, /merch and the drop post)."""

from flavrbot import config, promos
from flavrbot.bot import FlavrBot
from flavrbot.core_link import CoreLink
from flavrbot.pings import Pinger
from flavrbot.promo_link import PromoLink
from flavrbot.store import Store

COPY = {"enabled": True, "items": [
    {"id": "m1", "kind": "merch", "name": "Fridge hoodie", "line": "Cozy!", "link": "https://shop.example/h",
     "code": "", "label": "", "image_url": "https://shop.example/h.png", "starts": "2026-12-03", "ends": ""},
    {"id": "m2", "kind": "merch", "name": "Old mug", "line": "", "link": "javascript:alert(1)",
     "code": "", "label": "", "image_url": "", "starts": "2026-11-01", "ends": "2026-12-10"},
    {"id": "s1", "kind": "sponsor", "name": "GoFast VPN", "line": "Use my code for 20% off",
     "link": "https://gofast.example", "code": "FLAVR", "label": "", "image_url": "", "starts": "", "ends": "2026-12-03"},
    {"id": "s2", "kind": "sponsor", "name": "Expired", "line": "", "link": "", "code": "", "label": "Ad",
     "image_url": "", "starts": "", "ends": "2026-12-01"},
]}


def test_running_checks_dates_and_switch():
    assert [i["id"] for i in promos.running(COPY, "merch", "2026-12-03")] == ["m1", "m2"]
    assert [i["id"] for i in promos.running(COPY, "sponsor", "2026-12-03")] == ["s1"]
    assert [i["id"] for i in promos.running(COPY, "merch", "2026-12-11")] == ["m1"]   # m2 ended 12-10
    assert promos.running(COPY, "merch", "2026-12-02") == [COPY["items"][1]]          # m1 starts 12-03
    assert promos.running({**COPY, "enabled": False}, "merch", "2026-12-03") == []
    assert "switched off" in promos.empty_text("merch", {"enabled": False})
    assert "yet" in promos.empty_text("sponsor", {})


def test_sponsor_card_always_labelled_and_text_unchanged():
    c = promos.card(COPY["items"][2], "2026-12-03")
    assert c["title"] == "[AD] GoFast VPN"          # an empty label still becomes "Ad"
    assert c["description"] == "Use my code for 20% off"
    assert c["color"] == promos.SPONSOR_COLOR and c["footer"] == "Ad"
    assert ("Code", "`FLAVR`") in c["fields"] and ("Ends", "today") in c["fields"]
    m = promos.card(COPY["items"][1], "2026-12-03")
    assert m["url"] == "" and m["footer"] == "" and m["title"] == "Old mug"   # bad link dropped, no ad label


def test_new_drops_only_today_and_once():
    drops = promos.new_drops(COPY, "2026-12-03", [])
    assert [d["id"] for d in drops] == ["m1"]
    seen = promos.remember([], drops)
    assert promos.new_drops(COPY, "2026-12-03", seen) == []


async def test_core_message_is_stored_and_survives_restart():
    store = Store(":memory:")
    link = CoreLink(store, "k")
    got = []

    async def on_promos(copy):
        got.append(copy)

    link.on_promos = on_promos
    await link.handle("promos", {**COPY, "items": COPY["items"] + ["junk"]})
    assert len(link.promos["items"]) == 4 and got and link.promos_at
    assert CoreLink(store, "k").promos == link.promos


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, text, **kw):
        self.sent.append((text, kw))


async def test_drop_post_off_until_channel_set(monkeypatch):
    s = config.load({"DISCORD_TOKEN": "t", "OWNER_ID": "1", "FLAVR_CORE_KEY": "k"})
    store = Store(":memory:")
    link = CoreLink(store, "k")
    bot = FlavrBot(s, store, link, Pinger(store, None), PromoLink(None, ""))
    ch = FakeChannel()
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)
    monkeypatch.setattr(promos, "today_str", lambda tz: "2026-12-03")
    await bot.post_drops(COPY)
    assert ch.sent == []                              # no channel picked: nothing
    store.put("promo_drop_channel", "42")
    await bot.post_drops(COPY)
    await bot.post_drops(COPY)                        # the 5-minute resend posts nothing new
    assert len(ch.sent) == 1
    text, kw = ch.sent[0]
    assert [e.title for e in kw["embeds"]] == ["Fridge hoodie"]
    assert kw["allowed_mentions"].everyone is False
    await bot.close()
