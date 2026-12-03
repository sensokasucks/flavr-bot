"""
Merch & sponsors in Discord: what /merch and /sponsor show, and the optional "new merch drop" post.

Where the list comes from: Stream Core's Setup → Merch & sponsors page (flavr-leftovers
fridge-stream-core/core/promos.py). Core sends the promos that have "Discord bots" ticked and run
today in a "promos" message (core/companion_link.py; docs/CORE_LINK.md): after every save, and
every 5 minutes while Core runs. flavrbot/core_link.py stores the newest copy in kv "core.promos"
(with its time in "core.promos_at"), so the commands still answer while the stream PC is off.

Because that copy can be days old by then, this file checks each promo's own dates again
(``starts`` / ``ends``, YYYY-MM-DD, in the bot's TZ) before showing it.

Rules that must match Core and the plan (/mnt/project-files/merch-sponsors/MERCH_SPONSORS_PLAN.md):
  * a sponsor always carries its ad label ("Ad", "Sponsored" or "Paid partnership"; Core forces one)
    and an amber edge; merch has neither;
  * sponsor text is posted exactly as the streamer typed it, never reworded;
  * links are http(s) only (Core cleans them too; checked again here because the copy is stored).

Pure functions only (no Discord objects), so tests run without a connection; flavrbot/bot.py turns
``card()`` into a discord.Embed.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

AD_LABELS = ("Ad", "Sponsored", "Paid partnership")   # same list as core/promos.py AD_LABELS
SPONSOR_COLOR = 0xF5A524                              # amber edge on sponsor cards (mockup 6)
MERCH_COLOR = 0x8B5CF6                                # FlaVR purple on merch cards
PER_REPLY = 5                                         # promos per /merch or /sponsor answer (embeds per message ≤ 10)
ANNOUNCED_KEEP = 200                                  # merch ids remembered as already posted (kv promos.announced)


def today_str(tz: str) -> str:
    """Today's date as YYYY-MM-DD in the bot's time zone (Settings.timezone, env TZ)."""
    try:
        zone = ZoneInfo(tz)
    except Exception:
        zone = ZoneInfo("UTC")
    return dt.datetime.now(zone).date().isoformat()


def _safe_link(url: Any) -> str:
    url = str(url or "").strip()
    return url if url.lower().startswith(("https://", "http://")) else ""


def running(copy: Dict[str, Any], kind: str, today: str) -> List[Dict[str, Any]]:
    """Promos of ``kind`` ("merch" / "sponsor") from Core's stored copy that run on ``today``.
    Empty when Core said the feature is off. Used by /merch, /sponsor and new_drops()."""
    if not copy or not copy.get("enabled"):
        return []
    out = []
    for item in copy.get("items") or []:
        if not isinstance(item, dict) or item.get("kind") != kind or not str(item.get("name") or "").strip():
            continue
        starts, ends = str(item.get("starts") or ""), str(item.get("ends") or "")
        if (starts and today < starts) or (ends and today > ends):
            continue
        out.append(item)
    return out


def label_of(item: Dict[str, Any]) -> str:
    """The ad label a sponsor card shows (never empty for a sponsor, empty for merch)."""
    if item.get("kind") != "sponsor":
        return ""
    label = str(item.get("label") or "")
    return label if label in AD_LABELS else AD_LABELS[0]


def card(item: Dict[str, Any], today: str) -> Dict[str, Any]:
    """One promo as embed parts: title, description, url, color, image, fields, footer.
    flavrbot/bot.py ``promo_embed`` builds the discord.Embed from it. Sponsor text unchanged."""
    sponsor = item.get("kind") == "sponsor"
    name = str(item.get("name") or "")[:200]
    title = f"[{label_of(item).upper()}] {name}" if sponsor else name
    fields = []
    if item.get("code"):
        fields.append(("Code", f"`{str(item['code'])[:60]}`"))
    ends = str(item.get("ends") or "")
    if ends:
        fields.append(("Ends", "today" if ends == today else ends))
    return {
        "title": title[:256],
        "description": str(item.get("line") or "")[:1000],
        "url": _safe_link(item.get("link")),
        "color": SPONSOR_COLOR if sponsor else MERCH_COLOR,
        "image": _safe_link(item.get("image_url")),
        "fields": fields,
        "footer": label_of(item),       # the ad label again under the card (sponsors only)
    }


def empty_text(kind: str, copy: Optional[Dict[str, Any]]) -> str:
    """What /merch or /sponsor says when nothing runs (copy missing / feature off / none today)."""
    if not copy:
        return "No merch & sponsors list from Stream Core yet."
    if not copy.get("enabled"):
        return "Merch & sponsors is switched off right now."
    return "No merch to show right now." if kind == "merch" else "No sponsors running right now."


def new_drops(copy: Dict[str, Any], today: str, announced: List[str]) -> List[Dict[str, Any]]:
    """Merch that starts today and wasn't posted yet: the optional drop post
    (/setup merch-drops, kv promo_drop_channel; off until a channel is picked).
    Only promos with a start date of today count, so an old list never floods the channel."""
    seen = set(announced or [])
    return [i for i in running(copy, "merch", today)
            if str(i.get("starts") or "") == today and str(i.get("id") or "") not in seen]


def remember(announced: List[str], items: List[Dict[str, Any]]) -> List[str]:
    """``announced`` plus the ids just posted, newest kept (ANNOUNCED_KEEP)."""
    out = list(announced or []) + [str(i.get("id") or "") for i in items]
    return out[-ANNOUNCED_KEEP:]
