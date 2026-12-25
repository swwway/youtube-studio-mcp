"""Editing times. The tools speak milliseconds; Studio and ffmpeg place frames. Pure functions, no network."""
from __future__ import annotations

import math
import re
from fractions import Fraction
from typing import Any

from youtube_studio_mcp.core.seo import fmt_ts, parse_ts

MS_PATTERN = r'^(\d{1,2}:)?\d{1,2}:\d{2}([.,]\d{1,3})?$'
# half a millisecond is lost when a frame time is written down: 601 / 30 s = 20.0333 -> 20.033
EPS_MS = 0.6


def parse_ms(ts: str) -> int:
    """«M:SS», «H:MM:SS», both with an optional «.mmm» -> milliseconds."""
    if not re.fullmatch(MS_PATTERN, ts.strip()):
        raise ValueError(f'bad time {ts!r}: use M:SS.mmm or H:MM:SS.mmm')
    whole, _, frac = ts.strip().replace(',', '.').partition('.')
    return parse_ts(whole) * 1000 + int((frac or '0').ljust(3, '0'))


def fmt_ms(ms: float) -> str:
    whole = round(ms)
    return f'{fmt_ts(whole // 1000, True)}.{whole % 1000:03d}'


def nearest(x: Any) -> int:
    """Halves go up, always: round() sends 12.5 to 12 and 37.5 to 38, a frame more than asked."""
    return math.floor(x + Fraction(1, 2)) if isinstance(x, Fraction) else math.floor(x + 0.5)


def merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sorted spans [start, end); the ones that touch or overlap become one."""
    out: list[tuple[int, int]] = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def after_cuts(ms: float, cuts: list[tuple[float, float]]) -> float:
    """Where a moment of the old timeline lands once the cuts [start, end) are gone."""
    return ms - sum(max(0.0, min(e, ms) - s) for s, e in cuts)
