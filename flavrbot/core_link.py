"""
The Stream Core side door: Core (on the stream PC) sends what it knows to this bot.

  POST /core/push   Authorization: Bearer <FLAVR_CORE_KEY>
                    {"type": "hello" | "heartbeat" | "stream" | "alert" | "snapshot" | "chat" | "chat_cleared" | "moment"
                             | "promos",
                     "data": {...}, "at": unix s}
                    answer {"ok": true, "chat_since": <highest chat row id the bot has>};
                    503 {"ok": false, "error": "starting"} until Discord is ready (``accepting``)
  GET  /health      {"ok": true}  (no password; Docker's health check)

(The calendar pages moved to FlaVR Promo's own port, 3871, with the split on 2026-11-20.)

The sender is flavr-leftovers fridge-stream-core/core/companion_link.py; docs/CORE_LINK.md lists
every message and field. Keep the three in sync.

What this file does with them (``CoreLink``):
  * remembers the newest heartbeat and snapshot (also in the database, so /points and /queue
    answer after the bot restarts while the stream PC is off);
  * calls ``on_stream(change)`` for each stream start / drop / resume / end,
    ``on_alert(alert)`` for each alert (flavrbot/pings.py turns those into phone pings; the
    recap keeps them too) and ``on_moment(moment)`` for each chat moment (a sudden burst of
    chat Core noticed; flavrbot/recap.py);
  * keeps a copy of Core's saved chat ("chat" lines into the chat table, "chat_cleared" wipes
    it) for /said (flavrbot/said.py). Every answer carries ``chat_since``, so Core knows which
    lines to send next (a new or wiped copy fills itself in from Core's history);
  * keeps the newest merch & sponsors list ("promos", Core's Setup → Merch & sponsors) in kv
    core.promos for /merch and /sponsor (flavrbot/promos.py) and calls ``on_promos(copy)`` so the
    optional "new merch drop" post can go out;
  * watches the heartbeat: no heartbeat for HEARTBEAT_LATE_SEC while Core last said "live" calls
    ``on_core_lost()``; the next heartbeat after that calls ``on_core_back()``. Two things keep
    that alarm quiet after a stream that simply ended (Sen 2026-11-20: Core was closed before it
    noticed the stream end, so the bot still thought "live"): ``owner_live()`` (FlaVR Promo's go-live
    watcher, read through flavrbot/promo_link.py and set by flavrbot/__main__.py) saying the owner is offline everywhere counts as "the
    stream ended", and ``mark_done()`` (/core done) ends it by hand and stays quiet until Core's
    next heartbeat.

Only listens on the home network (LISTEN_HOST / LISTEN_PORT, default 0.0.0.0:3870). Never forward
this port on the router: the password is the only lock.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
from typing import Any, Awaitable, Callable, Dict, Optional

from aiohttp import web

from .store import Store

log = logging.getLogger("flavrbot.core_link")

Callback = Callable[[Dict[str, Any]], Awaitable[None]]
MAX_BODY = 2 * 1024 * 1024      # a 500-row points snapshot is ~50 KB; this is plenty


class CoreLink:
    def __init__(self, store: Store, key: str, late_sec: int = 90,
                 clock: Callable[[], float] = time.time):
        self.store = store
        self.key = key or ""
        self.late_sec = late_sec
        self.clock = clock
        self.on_stream: Optional[Callback] = None
        self.on_alert: Optional[Callback] = None
        self.on_moment: Optional[Callback] = None      # flavrbot/recap.py Recapper.on_moment
        self.on_promos: Optional[Callback] = None      # flavrbot/bot.py FlavrBot.post_drops (merch drop post)
        self.on_core_lost: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None
        self.on_core_back: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None
        self.lost = False                       # True after on_core_lost until a heartbeat comes
        self.quiet_back = False                 # the next heartbeat after mark_done says nothing
        # FlaVR Promo's go-live watcher's view of the owner: True live somewhere, False offline
        # everywhere, None unknown (no PROMO_URL, Promo not answering, or no owner followed there).
        # Set by flavrbot/__main__.py (PromoLink.owner_live, flavrbot/promo_link.py).
        self.owner_live: Callable[[], Optional[bool]] = lambda: None
        # False while the bot is still connecting to Discord: pushes get 503 and Core keeps them and sends
        # them again (5 s, doubling), instead of a stream start, alert or merch drop being accepted and then
        # lost because no channel or server is loaded yet (scan 2026-12-17). Set by flavrbot/__main__.py
        # to the Discord client's ready_event.is_set.
        self.accepting: Callable[[], bool] = lambda: True
        self.heartbeat: Dict[str, Any] = store.get("core.heartbeat", {}) or {}
        self.heartbeat_at: Optional[float] = store.get("core.heartbeat_at")
        self.snapshot: Dict[str, Any] = store.get("core.snapshot", {}) or {}
        self.snapshot_at: Optional[float] = store.get("core.snapshot_at")
        # Core's merch & sponsors list ({enabled, items}) and when it came; read by /merch and /sponsor
        self.promos: Dict[str, Any] = store.get("core.promos", {}) or {}
        self.promos_at: Optional[float] = store.get("core.promos_at")
        self.refused = 0                        # pushes with a wrong password (shown on /status)
        self._runner: Optional[web.AppRunner] = None
        self._watch: Optional[asyncio.Task] = None

    # ── reading ────────────────────────────────────────────────────────
    def core_online(self) -> bool:
        return bool(self.heartbeat_at and self.clock() - self.heartbeat_at < self.late_sec)

    def stream(self) -> Dict[str, Any]:
        """Core's last word on the stream (core/stream_state.py status()), {} if never heard."""
        return dict(self.heartbeat.get("stream") or {})

    def stream_live(self) -> bool:
        return bool(self.stream().get("live"))

    # ── the web side ───────────────────────────────────────────────────
    def app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BODY)
        app.router.add_post("/core/push", self._push)
        app.router.add_get("/health", self._health)
        return app

    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    def _authorized(self, request: web.Request) -> bool:
        got = request.headers.get("Authorization", "")
        want = f"Bearer {self.key}"
        return bool(self.key) and hmac.compare_digest(got.encode(), want.encode())

    async def _push(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            self.refused += 1
            log.warning("Core push refused: wrong password from %s", request.remote)
            return web.json_response({"ok": False, "error": "wrong password"}, status=401)
        if not self.accepting():
            return web.json_response({"ok": False, "error": "starting"}, status=503)
        try:
            msg = await request.json()
        except ValueError:
            return web.json_response({"ok": False, "error": "not JSON"}, status=400)
        if not isinstance(msg, dict):
            return web.json_response({"ok": False, "error": "not an object"}, status=400)
        try:
            await self.handle(str(msg.get("type") or ""), msg.get("data") or {})
        except Exception:
            log.exception("Core push %s failed", msg.get("type"))
            return web.json_response({"ok": False, "error": "bot error"}, status=500)
        return web.json_response({"ok": True, "chat_since": self.store.chat_since()})

    async def handle(self, kind: str, data: Dict[str, Any]) -> None:
        """One message from Core (also called directly by tests)."""
        now = self.clock()
        if kind in ("hello", "heartbeat"):
            if kind == "heartbeat" and isinstance(data, dict):
                self.heartbeat = data
                self.store.put("core.heartbeat", data)
            self.heartbeat_at = now
            self.store.put("core.heartbeat_at", now)
            if self.lost:
                self.lost = False
                if self.quiet_back:             # ended by hand (/core done): no "answering again" ping
                    self.quiet_back = False
                elif self.on_core_back:
                    await self.on_core_back(self.stream())
        elif kind == "snapshot" and isinstance(data, dict):
            # keep the old points / queue when one part is missing (that switch is off in Core)
            self.snapshot = {**self.snapshot, **data}
            self.snapshot_at = now
            self.store.put("core.snapshot", self.snapshot)
            self.store.put("core.snapshot_at", now)
        elif kind == "stream" and isinstance(data, dict):
            self.heartbeat = {**self.heartbeat, "stream": {**self.stream(), **data,
                                                           "state": "offline" if data.get("event") == "ended" else
                                                           "dropped" if data.get("event") == "dropped" else "live"}}
            self.store.put("core.heartbeat", self.heartbeat)
            if self.on_stream:
                await self.on_stream(data)
        elif kind == "alert" and isinstance(data, dict):
            if self.on_alert:
                await self.on_alert(data)
        elif kind == "moment" and isinstance(data, dict):
            # chat suddenly got busy (Core's core/chat_moments.py): {at, cpm, baseline, clip?, clip_error?}
            if self.on_moment and data.get("at"):
                await self.on_moment(data)
        elif kind == "promos" and isinstance(data, dict):
            # merch & sponsors running today with "Discord bots" ticked (core/promos.py companion_list):
            # {enabled, items: [{id, kind, name, line, link, code, label, image_url, starts, ends}]}
            self.promos = {"enabled": bool(data.get("enabled")),
                           "items": [i for i in (data.get("items") or []) if isinstance(i, dict)][:30]}
            self.promos_at = now
            self.store.put("core.promos", self.promos)
            self.store.put("core.promos_at", now)
            if self.on_promos:
                await self.on_promos(self.promos)
        elif kind == "chat" and isinstance(data, dict):
            # a batch of Core's saved chat lines (oldest first), for /said
            lines = [ln for ln in (data.get("lines") or []) if isinstance(ln, dict)]
            await asyncio.to_thread(self.store.add_chat, lines)
        elif kind == "chat_cleared" and isinstance(data, dict):
            # Core cleared saved chat: by age (its keep-days trim) or by hand (then it sends again)
            before = data.get("before")
            await asyncio.to_thread(self.store.clear_chat, float(before) if before else None)
        else:
            log.info("Core sent an unknown message type %r (newer Core?); ignored", kind)

    # ── heartbeat watch ────────────────────────────────────────────────
    async def check_late(self) -> None:
        """Core went quiet during a stream → on_core_lost once (called every 15 s by watch())."""
        if self.lost or not self.heartbeat_at:
            return
        if self.clock() - self.heartbeat_at >= self.late_sec and self.stream().get("state") in ("live", "dropped"):
            if self.owner_live() is False:
                # FlaVR Promo's watcher sees the owner offline on every platform: the stream ended and Core was
                # closed before it said so. Not a crash, so no alarm.
                self.mark_done(quiet=False)
                log.info("Core went quiet after the stream ended (offline everywhere); no alarm")
                return
            self.lost = True
            if self.on_core_lost:
                await self.on_core_lost({"silent_sec": int(self.clock() - self.heartbeat_at), **self.stream()})

    def mark_done(self, quiet: bool = True) -> bool:
        """The stream is over (/core done, or check_late seeing the owner offline): Core's last word
        becomes "offline", so its silence no longer alarms. ``quiet``: also skip the "answering
        again" ping when Core comes back. Returns True when it thought the stream was still on."""
        was = self.stream().get("state") in ("live", "dropped")
        self.heartbeat = {**self.heartbeat, "stream": {**self.stream(), "state": "offline", "live": False}}
        self.store.put("core.heartbeat", self.heartbeat)
        if quiet:
            self.lost = True
            self.quiet_back = True
        return was

    async def _watch_loop(self) -> None:
        while True:
            await asyncio.sleep(15)
            try:
                await self.check_late()
            except Exception:
                log.exception("heartbeat check failed")

    async def start(self, host: str, port: int) -> None:
        self._runner = web.AppRunner(self.app(), access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, host, port).start()
        self._watch = asyncio.create_task(self._watch_loop(), name="core-heartbeat-watch")
        log.info("Listening for Stream Core on %s:%s", host, port)

    async def stop(self) -> None:
        if self._watch:
            self._watch.cancel()
        if self._runner:
            await self._runner.cleanup()
