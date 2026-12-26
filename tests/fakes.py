"""Fake googleapiclient services: same call shapes (resource().method(**kw).execute()), no network."""
from __future__ import annotations

import asyncio
import atexit
import copy
import os
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
from unittest import mock

import httplib2
from googleapiclient.errors import HttpError

from youtube_studio_mcp.api_layer.youtube_client import YouTubeClient
from youtube_studio_mcp.core.config import load_config
from youtube_studio_mcp.core.policy_gate import PolicyGate
from youtube_studio_mcp.core.store import Store

_BASE = tempfile.mkdtemp(prefix='yts-tests-')
atexit.register(shutil.rmtree, _BASE, True)


def tmpdir(prefix: str) -> str:
    return tempfile.mkdtemp(prefix=prefix, dir=_BASE)


def child_env(**env: str) -> dict[str, str]:
    """For a server or CLI process: where Python and the package are, and none of the developer's own settings."""
    return {k: os.environ.get(k, '') for k in ('PATH', 'PYTHONPATH')} | env


def call_tool(name: str, args: dict[str, Any], **client: Any) -> Any:
    """One tool call the way an MCP client makes it. client: elicitation_callback, mode."""
    from mcp import Client

    from youtube_studio_mcp import server

    async def run() -> Any:
        async with Client(server.mcp, **client) as cl:
            return await cl.call_tool(name, args)
    return asyncio.run(run())


async def yes(ctx: Any, params: Any) -> Any:
    """A client with dialogs whose human agrees: `elicitation_callback=yes`."""
    from mcp.types import ElicitResult
    return ElicitResult(action='accept', content={'confirm': True})


CH = 'UCaaaaaaaaaaaaaaaaaaaaaa'
OTHER = 'UCbbbbbbbbbbbbbbbbbbbbbb'


def video(vid: str, duration: str, privacy: str = 'private', channel: str = CH, **snippet: Any) -> dict[str, Any]:
    sn = {'channelId': channel, 'title': f'Video {vid}', 'description': 'Intro paragraph about the episode.',
          'tags': ['demo', 'ai'], 'categoryId': '27', 'defaultLanguage': 'ru', 'publishedAt': '2026-12-01T10:00:00Z',
          'thumbnails': {'default': {'url': f'https://i.ytimg.com/vi/{vid}/default.jpg'}}} | snippet
    return {'id': vid, 'snippet': sn, 'contentDetails': {'duration': duration},
            'status': {'privacyStatus': privacy, 'embeddable': True, 'license': 'youtube', 'publicStatsViewable': True,
                       'selfDeclaredMadeForKids': False, 'uploadStatus': 'processed'},
            'statistics': {'viewCount': '12'}}


class Req:
    def __init__(self, fake: 'FakeYouTube', name: str, fn: Any):
        self.fake, self.name, self.fn = fake, name, fn

    def execute(self, num_retries: int = 0) -> Any:
        self.fake.calls.append(self.name)
        return self.fn()


def failing(error: Exception, saved: bool = False, method: str = 'videos.update') -> Any:
    """`method` ends with `error`; `saved`: after YouTube has done it."""
    execute = Req.execute

    def broken(req: Req, num_retries: int = 0) -> Any:
        if req.name != method:
            return execute(req, num_retries)
        if saved:
            execute(req)
        raise error
    return mock.patch.object(Req, 'execute', broken)


def http_error(status: int) -> HttpError:
    return HttpError(httplib2.Response({'status': status}), b'{"error": {"message": "sorry"}}')


class FakeYouTube:
    """Emulates the API's replace semantics: a snippet/status update drops fields that were not sent."""

    def __init__(self, videos: list[dict[str, Any]], channel: str = CH, playlists: list[dict[str, Any]] | None = None):
        self.channel = channel
        self.db = {v['id']: copy.deepcopy(v) for v in videos}
        self.pl = {p['id']: p for p in playlists or []}
        self.members: set[tuple[str, str]] = set()
        self.calls: list[str] = []
        self.writes: list[tuple[str, Any]] = []
        self.stale = False  # True: videos.list returns the version before the last update, as YouTube does for minutes
        self.before: dict[str, dict[str, Any]] = {}

    def _r(self, name: str, fn: Any) -> Req:
        return Req(self, name, fn)

    def channels(self) -> NS:
        return NS(list=lambda **kw: self._r('channels.list', lambda: {'items': [{
            'id': self.channel, 'snippet': {'title': 'Test channel'}, 'statistics': {},
            'contentDetails': {'relatedPlaylists': {'uploads': 'UU' + self.channel[2:]}}}]}))

    def playlistItems(self) -> NS:
        def lst(**kw: Any) -> Req:
            ids = [i for i in self.db if 'videoId' not in kw or (i == kw['videoId'] and (kw['playlistId'], i) in self.members)]
            return self._r('playlistItems.list', lambda: {
                'items': [{'contentDetails': {'videoId': i}} for i in ids], 'pageInfo': {'totalResults': len(ids)}})

        def insert(**kw: Any) -> Req:
            sn = kw['body']['snippet']
            self.members.add((sn['playlistId'], sn['resourceId']['videoId']))
            return self._r('playlistItems.insert', lambda: self._write('playlistItems.insert', kw))
        return NS(list=lst, insert=insert)

    def videos(self) -> NS:
        def lst(part: str, id: str) -> Req:
            def pick(i: str) -> dict[str, Any]:
                return copy.deepcopy(self.before[i] if self.stale and i in self.before else self.db[i])
            return self._r('videos.list', lambda: {'items': [pick(i) for i in id.split(',') if i in self.db]})

        def upd(part: str, body: dict[str, Any]) -> Req:
            def run() -> dict[str, Any]:
                v = self.db[body['id']]
                self.before[body['id']] = copy.deepcopy(v)
                if part == 'snippet':
                    keep = {k: v['snippet'][k] for k in ('channelId', 'publishedAt', 'thumbnails') if k in v['snippet']}
                    v['snippet'] = keep | copy.deepcopy(body['snippet'])
                elif part == 'status':
                    keep = {k: v['status'][k] for k in ('uploadStatus',) if k in v['status']}
                    v['status'] = keep | copy.deepcopy(body['status'])
                return self._write(f'videos.update:{part}', body) or copy.deepcopy(v)
            return self._r('videos.update', run)
        return NS(list=lst, update=upd)

    def playlists(self) -> NS:
        def lst(part: str, id: str | None = None, mine: bool = False, maxResults: int = 50) -> Req:
            return self._r('playlists.list', lambda: {'items': [self.pl[id]] if id in self.pl else
                                                      ([] if id else list(self.pl.values()))})
        return NS(list=lst, insert=lambda **kw: self._r('playlists.insert', lambda: self._write('playlists.insert', kw)
                                                       or {'id': 'PLnew'}))

    def thumbnails(self) -> NS:
        return NS(set=lambda **kw: self._r('thumbnails.set', lambda: self._write('thumbnails.set', kw['videoId'])))

    tracks = [{'id': 'c1', 'snippet': {'language': 'en', 'name': '', 'trackKind': 'asr', 'status': 'serving'}}]
    srt: dict[str, str] = {}
    threads: list[dict[str, Any]] = []

    def captions(self) -> NS:
        def download(id: str, tfmt: str) -> Req:
            self.downloads = getattr(self, 'downloads', []) + [(id, tfmt)]
            return self._r('captions.download', lambda: self.srt.get(id, '').encode())
        return NS(list=lambda **kw: self._r('captions.list', lambda: {'items': copy.deepcopy(self.tracks)}),
                  insert=lambda **kw: self._r('captions.insert', lambda: self._write('captions.insert', kw) or {'id': 'c2'}),
                  download=download)

    def commentThreads(self) -> NS:
        def lst(**kw: Any) -> Req:
            self.comment_query = kw
            return self._r('commentThreads.list', lambda: {'items': copy.deepcopy(self.threads)})
        return NS(list=lst)

    def _write(self, name: str, payload: Any) -> None:
        self.writes.append((name, copy.deepcopy(payload) if not hasattr(payload, 'get') or 'media_body' not in payload
                            else {k: v for k, v in payload.items() if k != 'media_body'}))
        return None


class FakeAnalytics:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def reports(self) -> NS:
        def query(**kw: Any) -> Any:
            self.calls.append(kw)
            return NS(execute=lambda num_retries=0: {'columnHeaders': [{'name': 'views'}], 'rows': [[42]]})
        return NS(query=query)


class RetentionAnalytics(FakeAnalytics):
    def reports(self) -> NS:
        def query(**kw: Any) -> Any:
            self.calls.append(kw)
            if kw.get('dimensions') == 'elapsedVideoTimeRatio':
                out = {'columnHeaders': [{'name': 'elapsedVideoTimeRatio'}, {'name': 'audienceWatchRatio'},
                                         {'name': 'relativeRetentionPerformance'}], 'rows': [[0.5, 0.4, 0.6], [0.51, 0.39, 0.6]]}
            else:
                out = {'columnHeaders': [{'name': 'views'}], 'rows': [[42]]}
            return NS(execute=lambda num_retries=0: out)
        return NS(query=query)


def make_client(videos: list[dict[str, Any]], *, channel_cfg: str | None = CH, token_channel: str = CH,
                quota: int = 10_000, playlists: list[dict[str, Any]] | None = None,
                public_longform: bool = False) -> tuple[YouTubeClient, FakeYouTube]:
    home = Path(tmpdir('client-'))
    env = {'YTS_HOME': str(home), 'YTS_ENABLE_STUDIO': '1', 'YTS_ALLOW_PUBLIC_LONGFORM': '1' if public_longform else ''} | (
        {'YOUTUBE_CHANNEL_ID': channel_cfg} if channel_cfg else {})
    cfg = load_config(env)
    cfg.ensure_home()
    store = Store(cfg.db_path, quota)
    fake = FakeYouTube(videos, token_channel, playlists)
    return YouTubeClient(cfg, store, PolicyGate(cfg.channel_id, cfg.allow_public_longform), youtube=fake, analytics=FakeAnalytics()), fake


class FakeTime:
    """The time field and the preview of Studio Editor as measured on live videos: the last pair counts frames of the real rate,
    a video under 10 min has room for one digit of minutes, the moment behind a label may be later than label / fps."""

    def __init__(self, fps: int = 25, length_ms: float = 90_000, shift: Any = lambda k: 0.0, rate: float | None = None):
        self.fps, self.length_ms, self.shift, self.rate = fps, length_ms, shift, rate or fps
        self.parts = 4 if length_ms >= 3_600_000 else 3 if length_ms >= 60_000 else 2
        self.label, self.t = 0, 0.0
        self.last = int(length_ms * self.rate / 1000 + 0.01)

    def moment(self, label: int) -> float:
        return label * 1000 / self.rate + self.shift(label) if label else 0.0

    def parse(self, text: str) -> int | None:
        text = text[:7] if self.length_ms < 600_000 else text
        numbers = [int(x) for x in text.split(':')]
        if len(numbers) != self.parts:
            return None  # the wrong format: nothing that could be read back
        h, m, s, f = ([0, 0] + numbers)[-4:]
        label = min((h * 3600 + m * 60 + s) * self.fps + f, self.last)
        if f >= self.fps:  # no such frame: Studio goes by plain time and shows the label it finds there
            while label and self.moment(label) > (h * 3600 + m * 60 + s) * 1000 + f * 1000 / self.rate + 0.01:
                label -= 1
        return label

    def aria(self, label: int) -> str:
        s, f = divmod(label, self.fps)
        h, m, s = s // 3600, s // 60 % 60, s % 60
        return {4: f' {h} часов {m} минут', 3: f' {m} минут', 2: ''}[self.parts] + f' {s} секунд {f} кадров'

    def type(self, text: str) -> None:
        if (label := self.parse(text)) is not None:
            self.label, self.t = label, (self.moment(label) + 500 / self.rate) / 1000

    def evaluate(self, js: str, *args: Any) -> Any:
        from youtube_studio_mcp.studio_browser import preview
        if js == preview.SEEK_JS:
            self.t = args[0]
            return self.t
        if js == preview.FRAME_JS:
            return {'x': 1000.0, 'y': 100.0, 'width': 700.0, 'height': 400.0, 't': self.t, 'length': self.length_ms / 1000, 'ready': True}
        return None

    def frames(self) -> list[float]:
        return [n * 1000 / self.rate for n in range(int(self.length_ms * self.rate / 1000))]
