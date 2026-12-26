"""Every client session starts a server of its own: edits of one video through two of them must not undo each other."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fakes import CH, FakeAnalytics, FakeYouTube, call_tool, child_env, make_client, tmpdir, video
from mcp import Client, StdioServerParameters

from youtube_studio_mcp import server
from youtube_studio_mcp.api_layer.youtube_client import YouTubeClient
from youtube_studio_mcp.core.config import load_config
from youtube_studio_mcp.core.policy_gate import PolicyGate
from youtube_studio_mcp.core.store import Store

VID = 'shortvideo1'
THINKS_S = 0.7


class OnDisk(FakeYouTube):
    """One YouTube for two processes. It answers a read slowly, so that both edits are under way at the same time."""

    def __init__(self, path: Path):
        self.path = path
        super().__init__([])

    @property
    def db(self) -> dict[str, Any]:
        return self.loaded

    @db.setter
    def db(self, _: Any) -> None:
        self.loaded = json.loads(self.path.read_text())

    def _r(self, name: str, fn: Any) -> Any:
        def run() -> Any:
            if name in ('videos.list', 'videos.update'):
                self.db = None
            out = fn()
            if name == 'videos.update':
                self.path.write_text(json.dumps(self.loaded))
            if name == 'videos.list':
                time.sleep(THINKS_S)
            return out
        return super()._r(name, run)


def serve(home: str) -> None:
    cfg = load_config({'YTS_HOME': home, 'YOUTUBE_CHANNEL_ID': CH})
    server.init(cfg, YouTubeClient(cfg, Store(cfg.db_path), PolicyGate(CH), youtube=OnDisk(Path(home) / 'youtube.json'),
                                   analytics=FakeAnalytics()))
    server.mcp.run('stdio')


class TwoServers(unittest.TestCase):
    def test_edits_at_the_same_time_both_stay(self) -> None:
        home = tmpdir('two-')
        shown = Path(home) / 'youtube.json'
        shown.write_text(json.dumps({VID: video(VID, 'PT50S')}))

        async def both() -> list[Any]:
            params = StdioServerParameters(command=sys.executable, args=[__file__, 'serve', home], env=child_env())
            async with Client(params) as a, Client(params) as b:
                await asyncio.gather(*(c.call_tool('get_quota_status', {}) for c in (a, b)))
                return await asyncio.gather(a.call_tool('update_video_metadata', {'video_id': VID, 'title': 'From the first'}),
                                            b.call_tool('update_video_metadata', {'video_id': VID, 'tags': ['from', 'the second']}))
        for r in asyncio.run(both()):
            self.assertFalse(r.is_error, r.content)
        snippet = json.loads(shown.read_text())[VID]['snippet']
        self.assertEqual((snippet['title'], snippet['tags']), ('From the first', ['from', 'the second']))


HOLD = """
import sys
from pathlib import Path
from youtube_studio_mcp.core.locks import alone
with alone(Path(sys.argv[1]), 5):
    print('locked', flush=True)
    sys.stdin.read()
"""


class Waiting(unittest.TestCase):
    def setUp(self) -> None:
        self.client, self.fake = make_client([video(VID, 'PT50S')])
        server.init(self.client.cfg, self.client)

    def other_server(self) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, '-c', HOLD, str(self.client.cfg.home / 'edits.lock')], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True, env=child_env())
        self.addCleanup(p.communicate)
        self.addCleanup(p.kill)
        self.assertEqual(p.stdout.readline(), 'locked\n')
        return p

    def test_an_edit_that_waited_too_long_did_nothing_and_says_so(self) -> None:
        self.other_server()
        edits = {'update_video_metadata': {'video_id': VID, 'title': 'New'}, 'set_video_visibility': {'video_id': VID, 'privacy': 'unlisted'},
                 'create_playlist': {'title': 'New'}, 'rollback_video_metadata': {'snapshot_id': 1}}
        with mock.patch.object(server, 'EDIT_WAIT_S', 0.2):
            for tool, args in edits.items():
                with self.subTest(tool):
                    r = call_tool(tool, args)
                    self.assertTrue(r.is_error)
                    self.assertIn('Nothing was done', r.content[0].text)
        self.assertEqual(self.fake.writes, [])

    def test_reads_do_not_wait(self) -> None:
        self.other_server()
        with mock.patch.object(server, 'EDIT_WAIT_S', 0):
            self.assertFalse(call_tool('get_video_details', {'video_id': VID}).is_error)

    def test_a_killed_server_leaves_nothing_locked(self) -> None:
        p = self.other_server()
        p.kill()
        p.wait()
        with mock.patch.object(server, 'EDIT_WAIT_S', 1):
            self.assertFalse(call_tool('update_video_metadata', {'video_id': VID, 'title': 'New'}).is_error)
        self.assertEqual(self.fake.db[VID]['snippet']['title'], 'New')


if __name__ == '__main__':
    if sys.argv[1:2] == ['serve']:
        serve(sys.argv[2])
    else:
        unittest.main(verbosity=2)
