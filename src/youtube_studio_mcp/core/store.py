"""SQLite store (youtube_studio.db): quota ledger, read cache, pre-edit snapshots, dry-run preview tokens."""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo('America/Los_Angeles')  # YouTube Data API quota resets at midnight Pacific Time
PREVIEW_TTL_S = 30 * 60
UPLOADS_PER_DAY = 100  # videos.insert has a daily limit of its own and takes no units of the common budget

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS quota_ledger(
  id INTEGER PRIMARY KEY,
  day_pt TEXT NOT NULL,
  ts TEXT NOT NULL,
  api TEXT NOT NULL CHECK (api IN ('data', 'analytics')),
  method TEXT NOT NULL,
  units INTEGER NOT NULL CHECK (units >= 0),
  ok INTEGER NOT NULL CHECK (ok IN (0, 1))
);
CREATE INDEX IF NOT EXISTS ix_quota_day ON quota_ledger(day_pt, api);
CREATE TABLE IF NOT EXISTS read_cache(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots(
  id INTEGER PRIMARY KEY,
  video_id TEXT NOT NULL CHECK (length(video_id) = 11),
  created_at TEXT NOT NULL,
  reason TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL,
  tags TEXT NOT NULL,
  category_id TEXT NOT NULL,
  privacy_status TEXT NOT NULL CHECK (privacy_status IN ('private', 'unlisted', 'public')),
  raw TEXT NOT NULL,
  restored_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_snap_video ON snapshots(video_id, id);
CREATE TABLE IF NOT EXISTS previews(
  token TEXT PRIMARY KEY,
  video_id TEXT NOT NULL,
  action TEXT NOT NULL,
  params TEXT NOT NULL,
  created_at REAL NOT NULL,
  rehearsed_at REAL,
  used_at REAL
);
CREATE TABLE IF NOT EXISTS questions(
  token TEXT PRIMARY KEY,
  text TEXT NOT NULL,
  approved_at REAL
);
"""


class QuotaExceeded(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    id: int
    video_id: str
    created_at: str
    reason: str
    title: str
    description: str
    tags: list[str]
    category_id: str
    privacy_status: str
    raw: dict[str, Any]
    restored_at: str | None

    @property
    def restores(self) -> list[str]:
        """What the edit after this snapshot changed: the text fields or the visibility. A rollback puts back only that."""
        return self.raw.get('restores', [])

    def public_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in ('id', 'video_id', 'created_at', 'reason', 'restores', 'title', 'tags',
                                               'category_id', 'privacy_status', 'restored_at')} | {
            'description_chars': len(self.description)}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _canon(params: dict[str, Any]) -> str:
    return json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)


class Store:
    def __init__(self, path: Path | str, daily_quota: int = 10_000):
        self.path = str(path)
        self.daily_quota = daily_quota
        if self.path != ':memory:':
            Path(self.path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        if self.path != ':memory:':
            Path(self.path).chmod(0o600)

    # ---- quota ----
    @staticmethod
    def day_pt(now: datetime | None = None) -> str:
        return (now or datetime.now(timezone.utc)).astimezone(PACIFIC).date().isoformat()

    def used(self, api: str = 'data', day: str | None = None) -> int:
        row = self.db.execute('SELECT COALESCE(SUM(units), 0) FROM quota_ledger WHERE day_pt = ? AND api = ?',
                              (day or self.day_pt(), api)).fetchone()
        return int(row[0])

    def ensure_budget(self, units: int, api: str = 'data') -> None:
        if api == 'data' and self.used('data') + units > self.daily_quota:
            raise QuotaExceeded(f'daily Data API budget {self.daily_quota} would be exceeded '
                                f'(used {self.used("data")}, need {units}); resets at midnight Pacific Time')

    def uploads_used(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) FROM quota_ledger WHERE day_pt = ? AND method = 'videos.insert'",
                                   (self.day_pt(),)).fetchone()[0])

    def ensure_upload(self) -> None:
        if self.uploads_used() >= UPLOADS_PER_DAY:
            raise QuotaExceeded(f'{UPLOADS_PER_DAY} uploads through the API today: YouTube takes no more until midnight Pacific Time')

    def charge(self, api: str, method: str, units: int, ok: bool = True) -> None:
        self.db.execute('INSERT INTO quota_ledger(day_pt, ts, api, method, units, ok) VALUES (?, ?, ?, ?, ?, ?)',
                        (self.day_pt(), _now_iso(), api, method, units, int(ok)))

    def quota_status(self) -> dict[str, Any]:
        day = self.day_pt()
        rows = self.db.execute('SELECT api, method, COUNT(*) n, SUM(units) u FROM quota_ledger WHERE day_pt = ? '
                               'GROUP BY api, method ORDER BY u DESC', (day,)).fetchall()
        used = self.used('data', day)
        return {'day_pacific': day, 'data_api_used': used, 'data_api_budget': self.daily_quota,
                'data_api_remaining': max(self.daily_quota - used, 0), 'analytics_queries': self.used('analytics', day),
                'uploads_used': self.uploads_used(), 'uploads_limit': UPLOADS_PER_DAY,
                'by_method': [{'api': r['api'], 'method': r['method'], 'calls': r['n'], 'units': r['u']} for r in rows]}

    # ---- read cache ----
    def cache_get(self, key: str) -> Any | None:
        row = self.db.execute('SELECT value, expires_at FROM read_cache WHERE key = ?', (key,)).fetchone()
        if not row or row['expires_at'] < time.time():
            return None
        return json.loads(row['value'])

    def cache_put(self, key: str, value: Any, ttl_s: int) -> None:
        self.db.execute('INSERT OR REPLACE INTO read_cache(key, value, expires_at) VALUES (?, ?, ?)',
                        (key, json.dumps(value, ensure_ascii=False), time.time() + ttl_s))

    def cache_drop(self, key: str) -> None:
        self.db.execute('DELETE FROM read_cache WHERE key = ?', (key,))

    def cache_invalidate(self, prefix: str) -> None:
        self.db.execute("DELETE FROM read_cache WHERE key LIKE ? ESCAPE '\\'",
                        (prefix.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%',))

    # ---- snapshots ----
    def save_snapshot(self, video: dict[str, Any], reason: str, restores: Iterable[str]) -> int:
        sn, st = video.get('snippet', {}), video.get('status', {})
        cur = self.db.execute(
            'INSERT INTO snapshots(video_id, created_at, reason, title, description, tags, category_id, privacy_status, raw)'
            ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (video['id'], _now_iso(), reason, sn.get('title', ''), sn.get('description', ''),
             json.dumps(sn.get('tags', []), ensure_ascii=False), sn.get('categoryId', ''), st.get('privacyStatus', 'private'),
             json.dumps({'snippet': sn, 'status': st, 'restores': list(restores)}, ensure_ascii=False)))
        return int(cur.lastrowid)

    def drop_snapshot(self, snapshot_id: int) -> None:
        self.db.execute('DELETE FROM snapshots WHERE id = ?', (snapshot_id,))

    def _snap(self, row: sqlite3.Row | None) -> Snapshot | None:
        if not row:
            return None
        return Snapshot(id=row['id'], video_id=row['video_id'], created_at=row['created_at'], reason=row['reason'],
                        title=row['title'], description=row['description'], tags=json.loads(row['tags']),
                        category_id=row['category_id'], privacy_status=row['privacy_status'],
                        raw=json.loads(row['raw']), restored_at=row['restored_at'])

    def get_snapshot(self, snapshot_id: int) -> Snapshot | None:
        return self._snap(self.db.execute('SELECT * FROM snapshots WHERE id = ?', (snapshot_id,)).fetchone())

    def list_snapshots(self, channel_id: str | None, video_id: str | None = None, limit: int = 20) -> list[Snapshot]:
        q, args = "SELECT * FROM snapshots WHERE json_extract(raw, '$.snippet.channelId') = ?", [channel_id]
        if video_id:
            q, args = q + ' AND video_id = ?', [*args, video_id]
        rows = self.db.execute(q + ' ORDER BY id DESC LIMIT ?', (*args, limit)).fetchall()
        return [s for s in (self._snap(r) for r in rows) if s]

    def mark_restored(self, snapshot_id: int) -> None:
        self.db.execute('UPDATE snapshots SET restored_at = ? WHERE id = ?', (_now_iso(), snapshot_id))

    # ---- dry-run preview tokens (HitL) ----
    def issue_preview(self, video_id: str, action: str, params: dict[str, Any]) -> str:
        token = secrets.token_hex(12)  # goes into a command line: a leading «-» would make it an option
        self.db.execute('INSERT INTO previews(token, video_id, action, params, created_at) VALUES (?, ?, ?, ?, ?)',
                        (token, video_id, action, _canon(params), time.time()))
        return token

    def fresh_preview(self, video_id: str, action: str, params: dict[str, Any]) -> str | None:
        row = self.db.execute('SELECT token FROM previews WHERE video_id = ? AND action = ? AND params = ? AND used_at IS NULL '
                              'AND created_at > ? ORDER BY created_at DESC LIMIT 1',
                              (video_id, action, _canon(params), time.time() - PREVIEW_TTL_S)).fetchone()
        return row['token'] if row else None

    def consume_preview(self, token: str | None, video_id: str, action: str, params: dict[str, Any]) -> bool:
        """True once for a fresh, unused token issued for exactly this video/action/params."""
        if not token:
            return False
        row = self.db.execute('SELECT * FROM previews WHERE token = ?', (token,)).fetchone()
        if (not row or row['used_at'] is not None or row['video_id'] != video_id or row['action'] != action
                or row['params'] != _canon(params) or time.time() - row['created_at'] > PREVIEW_TTL_S):
            return False
        cur = self.db.execute('UPDATE previews SET used_at = ? WHERE token = ? AND used_at IS NULL', (time.time(), token))
        return cur.rowcount == 1

    def get_preview(self, token: str) -> dict[str, Any] | None:
        """A fresh, unused preview (Studio plans are executed by token)."""
        row = self.db.execute('SELECT * FROM previews WHERE token = ?', (token,)).fetchone()
        if not row or row['used_at'] is not None or time.time() - row['created_at'] > PREVIEW_TTL_S:
            return None
        return {'token': token, 'video_id': row['video_id'], 'action': row['action'],
                'params': json.loads(row['params']), 'rehearsed': row['rehearsed_at'] is not None}

    def last_applied(self, video_id: str, action: str) -> dict[str, Any] | None:
        row = self.db.execute('SELECT params FROM previews WHERE video_id = ? AND action = ? AND used_at IS NOT NULL '
                              'ORDER BY used_at DESC LIMIT 1', (video_id, action)).fetchone()
        return json.loads(row['params']) if row else None

    def mark_rehearsed(self, token: str) -> None:
        self.db.execute('UPDATE previews SET rehearsed_at = ? WHERE token = ?', (time.time(), token))

    def peek_preview(self, token: str | None, video_id: str, action: str, params: dict[str, Any]) -> bool:
        if not token:
            return False
        row = self.db.execute('SELECT * FROM previews WHERE token = ?', (token,)).fetchone()
        return bool(row and row['used_at'] is None and row['video_id'] == video_id and row['action'] == action
                    and row['params'] == _canon(params) and time.time() - row['created_at'] <= PREVIEW_TTL_S)

    # ---- questions for a human at a terminal (clients without dialogs) ----
    def put_question(self, token: str, text: str) -> None:
        self.db.execute('INSERT OR REPLACE INTO questions(token, text) VALUES (?, ?)', (token, text))

    def question(self, token: str) -> str | None:
        """What waits for a yes under this token, while its preview is fresh and unused."""
        row = self.db.execute('SELECT text FROM questions WHERE token = ?', (token,)).fetchone()
        return row['text'] if row and self.get_preview(token) else None

    def approve(self, token: str, text: str) -> bool:
        """A yes to exactly this text: the server may have put another question since it was shown."""
        return self.db.execute('UPDATE questions SET approved_at = ? WHERE token = ? AND text = ?',
                               (time.time(), token, text)).rowcount == 1

    def approved(self, token: str, text: str) -> bool:
        return self.db.execute('SELECT 1 FROM questions WHERE token = ? AND text = ? AND approved_at IS NOT NULL',
                               (token, text)).fetchone() is not None
