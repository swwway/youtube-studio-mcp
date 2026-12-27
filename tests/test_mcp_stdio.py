"""MCP over real stdio: start the server, list tools/schemas, validate input, no listeners."""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path

from fakes import CH, child_env, tmpdir
from mcp import Client, StdioServerParameters
from mcp.types import ToolAnnotations

from youtube_studio_mcp.server import FILE_TOOLS, STUDIO_TOOLS

API_TOOLS = {
    'get_quota_status', 'list_videos', 'get_video_details', 'get_channel_analytics', 'get_video_analytics',
    'audit_video_seo', 'list_captions', 'get_video_transcript', 'list_comments', 'list_playlists', 'update_video_metadata', 'set_video_chapters',
    'upload_video', 'upload_thumbnail', 'upload_caption', 'set_video_visibility', 'create_playlist', 'add_video_to_playlist',
    'delete_video', 'list_snapshots', 'rollback_video_metadata', 'get_analytics_breakdown',
}


def listening_inodes() -> set[str]:
    out = set()
    for f in ('/proc/net/tcp', '/proc/net/tcp6'):
        for line in Path(f).read_text().splitlines()[1:]:
            p = line.split()
            if p[3] == '0A':
                out.add(p[9])
    return out


def socket_inodes(pid: int) -> set[str]:
    out = set()
    for fd in Path(f'/proc/{pid}/fd').iterdir():
        try:
            t = os.readlink(fd)
        except OSError:
            continue
        if t.startswith('socket:['):
            out.add(t[8:-1])
    return out


def server_pids() -> list[int]:
    pids = []
    for d in Path('/proc').iterdir():
        if d.name.isdigit():
            try:
                if b'youtube_studio_mcp.cli\x00serve' in (d / 'cmdline').read_bytes():
                    pids.append(int(d.name))
            except OSError:
                pass
    return pids


class StdioSmoke(unittest.TestCase):
    def tools(self, **env: str) -> dict[str, ToolAnnotations]:
        params = StdioServerParameters(command=sys.executable, args=['-m', 'youtube_studio_mcp.cli', 'serve'],
                                       env=child_env(YTS_HOME=tmpdir('yts-tools-'), **env))

        async def run() -> dict[str, ToolAnnotations]:
            async with Client(params) as cl:
                return {t.name: t.annotations for t in (await cl.list_tools()).tools}
        return asyncio.run(run())

    def test_optional_tools_appear_only_when_enabled(self) -> None:
        self.assertEqual(set(self.tools()), API_TOOLS)
        self.assertEqual(set(self.tools(YTS_ENABLE_STUDIO='1')), API_TOOLS | set(STUDIO_TOOLS))
        self.assertEqual(set(self.tools(YTS_ENABLE_EDITING='1')), API_TOOLS | set(FILE_TOOLS))

    def test_client_learns_which_tools_write_and_which_have_no_undo(self) -> None:
        tools = self.tools(YTS_ENABLE_STUDIO='1', YTS_ENABLE_EDITING='1')
        no_undo = {'set_video_visibility', 'rollback_video_metadata', 'studio_apply_editor_changes', 'upload_thumbnail',
                   'upload_caption', 'upload_video', 'studio_upload_video'}
        self.assertEqual({n for n, a in tools.items() if a.destructive_hint}, no_undo)
        self.assertEqual({n for n, a in tools.items() if not a.read_only_hint}, no_undo | {
            'update_video_metadata', 'set_video_chapters', 'create_playlist', 'add_video_to_playlist', 'file_render', 'file_render_status'})
        self.assertFalse(tools['create_playlist'].idempotent_hint)

    @unittest.skipUnless(sys.platform == 'linux', 'reads /proc')
    def test_discovery_validation_no_listener(self) -> None:
        home = tmpdir('yts-smoke-')
        params = StdioServerParameters(command=sys.executable, args=['-m', 'youtube_studio_mcp.cli', 'serve'],
                                       env=child_env(YTS_HOME=home, YOUTUBE_CHANNEL_ID=CH))

        async def run() -> dict:
            r: dict = {}
            async with Client(params) as cl:
                tools = (await cl.list_tools()).tools
                r['names'] = {t.name for t in tools}
                r['schemas'] = {t.name: t.input_schema for t in tools}
                r['quota'] = await cl.call_tool('get_quota_status', {})
                r['delete'] = await cl.call_tool('delete_video', {'video_id': 'examplevid1'})
                r['bad_enum'] = await cl.call_tool('set_video_visibility', {'video_id': 'examplevid1', 'privacy': 'hidden'})
                r['bad_ts'] = await cl.call_tool('set_video_chapters', {'video_id': 'examplevid1',
                                                                         'chapters': [{'start': '5 min', 'title': 'x'}]})
                r['missing'] = await cl.call_tool('update_video_metadata', {})
                r['no_auth'] = await cl.call_tool('list_videos', {})
                pids = server_pids()
                r['pids'] = pids
                r['server_listening'] = {p: socket_inodes(p) & listening_inodes() for p in pids}
            return r

        r = asyncio.run(run())
        self.assertEqual(r['names'], API_TOOLS)
        self.assertEqual(r['schemas']['set_video_visibility']['properties']['privacy']['enum'],
                         ['unlisted', 'private', 'public'])
        self.assertIn('chapters', r['schemas']['set_video_chapters']['required'])
        self.assertFalse(r['quota'].is_error)
        self.assertEqual(r['quota'].structured_content['quota']['data_api_budget'], 10_000)
        self.assertFalse(r['quota'].structured_content['auth']['authorized'])
        self.assertEqual(r['delete'].structured_content['policy']['verdict'], 'BLOCK')
        for k in ('bad_enum', 'bad_ts', 'missing'):
            self.assertTrue(r[k].is_error, k)
        self.assertTrue(r['no_auth'].is_error)
        self.assertIn('auth-init', r['no_auth'].content[0].text)
        self.assertTrue(r['pids'], 'server process not found')
        self.assertEqual(r['server_listening'], {p: set() for p in r['pids']})
        self.assertEqual(oct(Path(home).stat().st_mode & 0o777), '0o700')


if __name__ == '__main__':
    unittest.main(verbosity=2)
