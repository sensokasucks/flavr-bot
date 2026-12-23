"""The fixes from the 2026-12-17 read-only scan (Claude Doc "Fix plan and scan of the bots, Stream Core
and the rest", FlaVR Bot rows), each against fake Discord objects. No Discord connection, no network:

  * roles the bot hands out: flavrbot/server_care.py ``hand_out_problem`` (picking and clicking)
  * /warn and /warnings clear only on people below you: flavrbot/community.py ``outranks``
  * live mode: one change at a time, state saved first (Community.live_mode)
  * starboard: posts once, never from mods-only / NSFW channels (Community.on_raw_reaction_add)
  * Core pushes wait until Discord is ready (flavrbot/core_link.py ``accepting``)
  * the recap survives a restart while it is being written (flavrbot/recap.py ``tick``)
"""

import asyncio
import time
from types import SimpleNamespace as NS

import discord
from aiohttp.test_utils import TestClient, TestServer

from flavrbot.community import Community, outranks, star_source_ok
from flavrbot.core_link import CoreLink
from flavrbot.recap import MAX_TRIES, Recapper
from flavrbot.server_care import ROLE_PREFIX, ServerCare, hand_out_problem
from flavrbot.store import Store


class Role:
    """Enough of discord.Role: a position to compare, permissions, the two "special" flags."""

    def __init__(self, rid, pos, default=False, managed=False, **perms):
        self.id, self.position, self.name, self.managed = rid, pos, f"role{rid}", managed
        self._default = default
        self.permissions = discord.Permissions(**perms)

    def is_default(self):
        return self._default

    def __lt__(self, other):
        return self.position < other.position


def member(mid, top, guild_owner=1):
    return NS(id=mid, top_role=top, guild=NS(owner_id=guild_owner), roles=[])


# ── roles the bot hands out ──────────────────────────────────────────
def test_hand_out_problem_refuses_risky_roles_and_roles_above_the_setter():
    mod_top = Role(9, 10)
    plain = Role(2, 3)
    assert hand_out_problem(plain) == "" and hand_out_problem(plain, setter=member(50, mod_top)) == ""
    for risky in ({"kick_members": True}, {"ban_members": True}, {"moderate_members": True},
                  {"administrator": True}, {"manage_roles": True}, {"mention_everyone": True}):
        assert "moderator permissions" in hand_out_problem(Role(3, 2, **risky))
    assert hand_out_problem(Role(4, 0, default=True)) and hand_out_problem(Role(5, 2, managed=True))
    high = Role(6, 12)                                       # above the manager's own top role
    assert "not below your own" in hand_out_problem(high, setter=member(50, mod_top))
    assert "not below your own" in hand_out_problem(Role(7, 10), setter=member(50, mod_top))   # equal: no
    assert hand_out_problem(high, setter=member(1, mod_top)) == ""                   # the server's owner
    assert hand_out_problem(high, setter=member(77, mod_top), bot_owner_id=77) == ""  # OWNER_ID


class Inter:
    """A component interaction (a button press) by ``user``; ``said`` collects the answers."""

    def __init__(self, guild, user, custom_id):
        self.type = discord.InteractionType.component
        self.data = {"custom_id": custom_id}
        self.guild, self.user, self.said = guild, user, []
        self.response = NS(send_message=self._send)

    async def _send(self, text, **kw):
        self.said.append(text)


async def test_role_button_checks_the_role_again_at_click_time():
    role = Role(5, 2)
    added = []
    who = NS(id=60, roles=[])

    async def add_roles(r, reason=""):
        added.append(r.id)
    who.add_roles = add_roles
    guild = NS(id=1, get_role=lambda i: role if i == 5 else None, get_member=lambda i: who)
    care = ServerCare(NS(), Store(":memory:"), "/tmp")
    care.save_panel(1, {"roles": [{"id": "5", "label": "Art"}]})
    await care.on_interaction(Inter(guild, who, f"{ROLE_PREFIX}5"))
    assert added == [5]
    role.permissions = discord.Permissions(ban_members=True)   # someone gave the role Ban Members later
    added.clear()
    who.roles = []
    i = Inter(guild, who, f"{ROLE_PREFIX}5")
    await care.on_interaction(i)
    assert added == [] and "can't be handed out" in i.said[0]


async def test_rules_button_and_birthday_role_check_again():
    role = Role(5, 2, kick_members=True)
    added = []
    who = NS(id=60, roles=[])

    async def add_roles(r, reason=""):
        added.append(r.id)
    who.add_roles = add_roles
    sent = []

    async def send(text, **kw):
        sent.append(text)
    ch = NS(send=send)
    guild = NS(id=1, get_role=lambda i: role, get_member=lambda i: who, get_channel=lambda i: ch, members=[],
               name="FlaVR")
    c = Community(NS(guilds=[guild]), Store(":memory:"))
    c.put("welcome", 1, {"role": "5"})
    i = Inter(guild, who, "flavr-rules")
    await c.on_interaction(i)
    assert added == [] and "can't be handed out" in i.said[0]
    # the birthday post still goes out, but the risky role isn't given
    from datetime import date
    c.put("moments", 1, {"channel": "3", "role": "5"})
    c.put("birthdays", 1, {"60": "12-18"})
    who.mention = "<@60>"
    await c.moments(guild, date(2026, 12, 18))
    assert sent and added == []


# ── /warn hierarchy ──────────────────────────────────────────────────
def test_outranks():
    low, mid, high = Role(1, 1), Role(2, 5), Role(3, 9)
    mod = member(10, mid)
    assert outranks(mod, member(11, low))                   # below: yes
    assert not outranks(mod, member(12, mid))               # same level: no
    assert not outranks(mod, member(13, high))              # above: no
    assert not outranks(mod, member(1, low))                # the server's owner: never
    assert outranks(member(1, low), member(13, high))       # the server's owner: always
    assert outranks(member(77, low), member(13, high), bot_owner_id=77)   # the bot's owner: always


# ── live mode ────────────────────────────────────────────────────────
class SlowChannel:
    """A channel whose edits take a moment, like Discord's API, so two runs can overlap."""

    def __init__(self, cid, slow=0, name="chat"):
        self.id, self.slowmode_delay, self.name = cid, slow, name

    async def edit(self, **kw):
        await asyncio.sleep(0.01)
        if "slowmode_delay" in kw:
            self.slowmode_delay = kw["slowmode_delay"]
        if "name" in kw:
            self.name = kw["name"]


async def test_live_mode_reported_twice_at_once_still_puts_everything_back():
    # Stream Core and FlaVR Promo both report the start at the same moment (reproduced in the scan:
    # the second run saved the live slowmode / "🔴 LIVE" name as the values to put back)
    chat, vc = SlowChannel(10, slow=2), SlowChannel(20, name="Hangout")
    guild = NS(id=1, get_channel=lambda i: {10: chat, 20: vc}.get(i))
    c = Community(NS(guilds=[guild]), Store(":memory:"))
    c.put("live_mode", 1, {"channels": ["10"], "slowmode": 15, "voice": "20"})
    await asyncio.gather(c.live_mode(True, "Valheim"), c.live_mode(True, "Valheim"))
    assert chat.slowmode_delay == 15 and vc.name == "🔴 LIVE: Valheim"
    await asyncio.gather(c.live_mode(False), c.live_mode(False))
    assert chat.slowmode_delay == 2 and vc.name == "Hangout"


async def test_live_mode_state_is_saved_before_the_first_change():
    chat = SlowChannel(10, slow=3)
    guild = NS(id=1, get_channel=lambda i: {10: chat}.get(i))
    c = Community(NS(guilds=[guild]), Store(":memory:"))
    c.put("live_mode", 1, {"channels": ["10"], "slowmode": 15})
    run = asyncio.create_task(c.live_mode(True))
    await asyncio.sleep(0.001)                               # halfway: the edit is still going
    saved = c.get("live_mode", 1)
    assert saved["on"] is True and saved["old"] == {"10": 3}
    await run


# ── starboard ────────────────────────────────────────────────────────
def star_setup(nsfw=False, everyone_sees=True):
    posts = []
    msg = NS(id=500, content="lol", jump_url="https://discord.com/x", created_at=None, attachments=[],
             author=NS(display_name="Amy", display_avatar=NS(url="https://cdn/x.png")),
             reactions=[NS(emoji="⭐", count=3)])

    async def fetch_message(mid):
        await asyncio.sleep(0.01)
        return msg

    src = NS(id=7, mention="<#7>", fetch_message=fetch_message, is_nsfw=lambda: nsfw,
             permissions_for=lambda r: NS(view_channel=everyone_sees))

    async def board_send(text, **kw):
        await asyncio.sleep(0.01)
        posts.append(text)
        return NS(id=900 + len(posts))
    board = NS(id=8, send=board_send, get_partial_message=lambda i: NS(edit=lambda **kw: asyncio.sleep(0)))
    guild = NS(id=1, default_role=NS(), get_channel_or_thread=lambda i: src, get_channel=lambda i: board)
    c = Community(NS(guilds=[guild], get_guild=lambda i: guild), Store(":memory:"))
    c.put("starboard", 1, {"channel": "8", "count": 3})
    p = NS(guild_id=1, channel_id=7, message_id=500, emoji="⭐")
    return c, p, posts


async def test_starboard_posts_once_when_reactions_land_together():
    c, p, posts = star_setup()
    await asyncio.gather(c.on_raw_reaction_add(p), c.on_raw_reaction_add(p))
    assert len(posts) == 1


async def test_starboard_skips_mod_only_and_nsfw_channels():
    for kw in ({"nsfw": True}, {"everyone_sees": False}):
        c, p, posts = star_setup(**kw)
        await c.on_raw_reaction_add(p)
        assert posts == []
    assert not star_source_ok(NS(permissions_for=lambda r: 1 / 0), NS(default_role=None))   # can't tell: no


# ── Core pushes wait for Discord ─────────────────────────────────────
async def test_core_pushes_get_503_until_discord_is_ready():
    store = Store(":memory:")
    link = CoreLink(store, "k")
    ready = {"on": False}
    link.accepting = lambda: ready["on"]
    seen = []

    async def on_stream(change):
        seen.append(change.get("event"))
    link.on_stream = on_stream
    body = {"type": "stream", "data": {"event": "started", "live": True}}
    async with TestClient(TestServer(link.app())) as client:
        r = await client.post("/core/push", json=body, headers={"Authorization": "Bearer k"})
        assert r.status == 503 and seen == []               # Core keeps it and sends it again
        r = await client.post("/core/push", json=body, headers={"Authorization": "Bearer nope"})
        assert r.status == 401                              # the password is still checked first
        ready["on"] = True
        r = await client.post("/core/push", json=body, headers={"Authorization": "Bearer k"})
        assert r.status == 200 and seen == ["started"]
        assert (await client.get("/health")).status == 200


# ── the recap survives a restart ─────────────────────────────────────
async def test_recap_is_kept_until_sent_and_given_up_after_max_tries():
    T = time.time() - 7200
    store = Store(":memory:")
    sent = []

    async def ping(kind, text, urgent=False):
        sent.append(kind)

    async def post_text(channel, text):
        sent.append("post")

    now = [T]
    r = Recapper(store, post_text, ping, dict, clock=lambda: now[0])
    await r.on_stream({"event": "started", "started_at": T})
    await r.on_stream({"event": "ended", "started_at": T, "ended_at": T + 3600})
    now[0] = T + 3600 + 10_000

    async def crash(p):                    # the bot stops while the recap is being written
        raise asyncio.CancelledError
    r.build = crash
    try:
        await r.tick()
    except asyncio.CancelledError:
        pass
    assert store.get("recap_pending")["tries"] == 1          # still there after the "restart"
    r2 = Recapper(store, post_text, ping, dict, clock=lambda: now[0])
    assert await r2.tick() and sent == ["recap"] and store.get("recap_pending") is None

    # a recap that fails every time is dropped after MAX_TRIES
    await r.on_stream({"event": "started", "started_at": T})
    await r.on_stream({"event": "ended", "started_at": T, "ended_at": T + 3600})

    async def broken(p):
        raise RuntimeError("AI gone")
    r.build = broken
    for _ in range(MAX_TRIES):
        try:
            await r.tick()
        except RuntimeError:
            pass
    assert store.get("recap_pending")["tries"] == MAX_TRIES
    assert await r.tick() is None and store.get("recap_pending") is None
