"""Saved stations in ~/.config/vela/library.json."""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
import uuid

from player import _safe_device, safe_url
from text import clean, whole

MAX_STATIONS = 200
# Two full lists of the longest stations fit well inside this.
MAX_BYTES = 4_000_000
EQS = ("flat", "voice", "night", "bass")


def new_custom_id():
    """A fresh id for a stream the user adds. Unique even within one second."""
    return f"custom:{uuid.uuid4().hex[:16]}"


def path():
    root = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    folder = os.path.join(root, "vela")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    return os.path.join(folder, "library.json")


def _station(value):
    if not isinstance(value, dict):
        return None

    def field(key, limit):
        return clean(str(value.get(key) or "")).strip()[:limit]

    name = field("name", 120)
    stream = safe_url(str(value.get("streamUrl") or "").strip(), allow_private=bool(value.get("custom")))
    station_id = field("id", 80)
    if not name or not stream or not station_id:
        return None
    return {
        "id": station_id,
        "name": name,
        "streamUrl": stream,
        "homepage": safe_url(str(value.get("homepage") or ""), allow_private=False)[:200],
        "tags": field("tags", 180),
        "country": field("country", 60),
        "countryCode": field("countryCode", 8),
        "language": field("language", 40),
        "codec": field("codec", 16),
        "bitrate": whole(value.get("bitrate")),
        "custom": bool(value.get("custom")),
    }


def _route(value):
    raw = value if isinstance(value, dict) else {}
    device = _safe_device(str(raw.get("device") or "auto").strip())
    try:
        balance = float(raw.get("balance") or 0)
    except (TypeError, ValueError):
        balance = 0.0
    if not math.isfinite(balance):
        balance = 0.0
    eq = str(raw.get("eq") or "flat")
    if eq not in EQS:
        eq = "flat"
    return {"device": device, "balance": round(max(-1.0, min(1.0, balance)), 2), "eq": eq}


def empty():
    return {"favorites": [], "custom": [], "volume": 82, "route": _route(None)}


def _stations(value, custom=False):
    stations = []
    for item in value if isinstance(value, list) else []:
        station = _station({**item, "custom": True} if custom and isinstance(item, dict) else item)
        if station:
            stations.append(station)
    return stations[:MAX_STATIONS]


def _volume(value):
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError, OverflowError):
        return 82


def _set_aside(target):
    """Keep a file Vela cannot read. The next save would otherwise replace it."""
    try:
        os.replace(target, f"{target}.damaged-{time.time_ns()}")
    except OSError:
        pass


def load():
    target = path()
    try:
        with open(target, "rb") as handle:
            data = handle.read(MAX_BYTES + 1)
    except OSError:
        return empty()
    try:
        raw = json.loads(data.decode("utf-8")) if len(data) <= MAX_BYTES else None
    except (ValueError, RecursionError):
        raw = None
    if not isinstance(raw, dict):
        _set_aside(target)
        return empty()
    return {
        "favorites": _stations(raw.get("favorites")),
        "custom": _stations(raw.get("custom"), custom=True),
        "volume": _volume(raw.get("volume", 82)),
        "route": _route(raw.get("route")),
    }


def save(library):
    route = library["route"] if "route" in library else load()["route"]
    payload = {
        "favorites": _stations(library.get("favorites")),
        "custom": _stations(library.get("custom"), custom=True),
        "volume": _volume(library.get("volume", 82)),
        "route": _route(route),
    }
    target = path()
    folder = os.path.dirname(target)
    fd, temporary = tempfile.mkstemp(prefix="library.", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        os.chmod(target, 0o600)
    finally:
        if os.path.exists(temporary):
            try:
                os.remove(temporary)
            except OSError:
                pass
    return payload
