"""Single source of 'now'. All stored datetimes are naive hospital-local time."""
from datetime import datetime


def now() -> datetime:
    """Current hospital-local time as a naive datetime (SQLite friendly)."""
    return datetime.now().replace(microsecond=0)
