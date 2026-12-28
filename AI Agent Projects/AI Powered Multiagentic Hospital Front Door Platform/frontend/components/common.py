"""Small presentation helpers shared by both Streamlit apps."""
from datetime import datetime

STATUS_ICONS = {
    "pending": "🟡", "escalated": "🟠", "approved": "🟢", "modified": "🔵", "rejected": "🔴",
    "open": "🟡", "assigned": "🔵", "resolved": "🟢", "closed": "⚪",
    "confirmed": "🟢", "held": "🟡", "cancelled": "🔴", "rescheduled": "🔵",
    "critical": "🚨", "high": "🔺", "normal": "▫️", "low": "▫️",
}


def fmt_time(ts: str | None) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromisoformat(ts).strftime("%a %d %b %Y, %I:%M %p")
    except ValueError:
        return ts


def badge(value: str) -> str:
    return f"{STATUS_ICONS.get(value, '')} {value}".strip()
