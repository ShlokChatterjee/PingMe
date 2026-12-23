"""The tray icon's colour and tooltip: green ok, amber stale data, red sign-in needed."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pingme.clock import format_local, parse_iso

COLORS = {
    "ok": (34, 160, 107),  # green
    "stale": (232, 163, 23),  # amber
    "signin": (217, 48, 37),  # red
}
SOURCE_NAMES = {"moodle": "Moodle", "moodle_ics": "the calendar feed", "gmail": "Gmail"}
TOOLTIP_LIMIT = 120  # Windows cuts tray tooltips at 127 characters


@dataclass(frozen=True)
class TrayState:
    level: str  # "ok", "stale", "signin"
    tooltip: str


def tray_state(summary: Any, now: datetime, interval_hours: float, tz: str) -> TrayState:
    """Colour and tooltip from a StatusSummary.

    Red when Moodle needs a sign-in. Amber when a configured source keeps failing or
    the last check is more than two intervals old (or never ran). Green otherwise.
    """
    paused = " (paused)" if getattr(summary, "paused", False) else ""
    if summary.needs_sign_in:
        text = "sign in to Moodle" if summary.moodle_session_saved else "sign in to Moodle to start"
        return TrayState("signin", _fit(f"PingMe{paused}: {text}"))

    configured = set(getattr(summary, "configured_sources", ())) or {
        s.source for s in summary.sources
    }
    failing = [
        SOURCE_NAMES.get(s.source, s.source)
        for s in summary.sources
        if s.source in configured and s.known and s.state != "valid"
    ]
    last = summary.last_ingestion_at
    old = last is None or now - parse_iso(last) > timedelta(hours=2 * interval_hours)
    if failing:
        return TrayState("stale", _fit(f"PingMe{paused}: can't reach {', '.join(failing)}"))
    if old:
        text = "no check yet" if last is None else "data is out of date"
        return TrayState("stale", _fit(f"PingMe{paused}: {text}"))

    next_daily = (summary.next_runs or {}).get("daily_brief")
    when = f", next brief {format_local(next_daily, tz, '%a %I:%M %p')}" if next_daily else ""
    return TrayState("ok", _fit(f"PingMe{paused}: up to date{when}"))


def _fit(text: str) -> str:
    return text if len(text) <= TOOLTIP_LIMIT else text[: TOOLTIP_LIMIT - 1] + "…"


def draw_icon(level: str, size: int = 64) -> Any:
    """A round badge in the state's colour with a white "P" (a Pillow image)."""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    margin = max(1, size // 32)
    draw.ellipse((margin, margin, size - margin - 1, size - margin - 1), fill=COLORS[level])
    try:
        font = ImageFont.load_default(size=int(size * 0.62))
    except TypeError:  # Pillow before 10.1 has only the small bitmap font
        font = ImageFont.load_default()
    draw.text((size / 2, size / 2), "P", fill="white", font=font, anchor="mm")
    return image
