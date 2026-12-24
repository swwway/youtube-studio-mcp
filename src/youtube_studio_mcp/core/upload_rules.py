"""Checks before a video file goes to the channel (YouTube's limits + this server's policy). Pure: facts in, problems out.

Why Studio and not the API: videos uploaded with videos.insert from an unaudited API project (created after 28 July
2020) are locked to private, so an unlisted link is impossible that way.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path

VIDEO_EXT = {'.mp4', '.mov', '.m4v', '.mkv', '.webm', '.avi', '.wmv', '.flv', '.mpg', '.mpeg', '.3gp', '.mts'}
MAX_BYTES = 256 * 1024 ** 3  # YouTube Help 71673: 256 GB or 12 h, whichever is less
TITLE_MAX = 100


def norm_title(t: str) -> str:
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', t or '')).strip().casefold()


def upload_problems(path: Path, title: str, privacy: str, existing_titles: list[str]) -> list[str]:
    out: list[str] = []
    if privacy not in ('unlisted', 'private'):
        out.append(f'privacy {privacy!r}: uploads are unlisted or private only (going public is a separate step)')
    if not path.is_file():
        return out + [f'no file {path}']
    if path.suffix.lower() not in VIDEO_EXT:
        out.append(f'{path.suffix or "no extension"}: not a video file YouTube takes')
    size = path.stat().st_size
    if size == 0:
        out.append('file is empty')
    if size > MAX_BYTES:
        out.append(f'{size} bytes: over YouTube\'s 256 GB limit')
    t = (title or '').strip()
    if not t:
        out.append('empty title')
    if len(t) > TITLE_MAX:
        out.append(f'title is {len(t)} chars, YouTube allows {TITLE_MAX}')
    if '<' in t or '>' in t:
        out.append('title has < or >: YouTube refuses them')
    if t and norm_title(t) in {norm_title(x) for x in existing_titles}:
        out.append(f'a video titled «{t}» is already on the channel: stopped (duplicate)')
    return out
