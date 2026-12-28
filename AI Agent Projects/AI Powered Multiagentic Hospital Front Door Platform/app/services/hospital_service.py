"""Static hospital profile information (hours, location)."""
import json
from functools import lru_cache

from app.core.config import DATA_DIR


@lru_cache
def _profile() -> dict:
    return json.loads((DATA_DIR / "synthetic_data" / "hospital.json").read_text(encoding="utf-8-sig"))


def get_hours(service: str | None = None) -> dict:
    hours = _profile()["hours"]
    if service:
        hours = {k: v for k, v in hours.items() if service.lower() in k.lower()} or hours
    return {"hours": hours}


def get_location() -> dict:
    p = _profile()
    return {"name": p["name"], "address": p["address"], "landmark": p["landmark"], "parking": p["parking"],
            "main_phone": p["main_phone"], "emergency_phone": p["emergency_phone"]}
