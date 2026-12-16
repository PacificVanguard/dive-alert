"""Pure time, geometry, interpolation, and formatting utilities for Dive Alert."""
from __future__ import annotations

import math
from datetime import datetime
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")


def now_pt() -> datetime:
    return datetime.now(tz=PT).replace(minute=0, second=0, microsecond=0)


def sentence_case(s: str) -> str:
    """Uppercase the first letter only. str.capitalize() lowercases the rest,
    which turns 'best since February' into 'best since february' and
    'a mellow SSW swell' into 'ssw'."""
    return s[:1].upper() + s[1:] if s else s


def piecewise(x: float, points) -> float:
    """Piecewise-linear interpolation over [(x, y), ...]; clamps at the ends."""
    if x <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return points[-1][1]


def compass(deg: float) -> str:
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return names[int((deg + 11.25) % 360 // 22.5)]


def m_to_ft(m: float) -> float:
    return m * 3.28084


def parse_local(s: str, tz=None) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=tz or PT)


def hourly_map(times, vals, tz=None):
    """{aware datetime -> float} skipping nulls. tz: the zone's own clock —
    a Hawaii bell must speak Hawaii time or 'in by 9:12am' is a lie."""
    out = {}
    for t, v in zip(times, vals):
        if v is None:
            continue
        out[parse_local(t, tz)] = float(v)
    return out


def zone_tz(zone_cfg):
    return ZoneInfo(zone_cfg.get("tz", "America/Los_Angeles")) if zone_cfg else PT


def km_between(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def dest_point(lat, lon, bearing_deg, km):
    b, p1, l1, d = math.radians(bearing_deg), math.radians(lat), math.radians(lon), km / 6371.0
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return [round(math.degrees(p2), 5), round(math.degrees(l2), 5)]
