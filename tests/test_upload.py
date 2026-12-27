"""studio_upload_video: rules before the file goes to Studio (no browser here)."""
from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from typing import Any

from fakes import call_tool, make_client, tmpdir, video

from youtube_studio_mcp.core.upload_rules import upload_problems


def clip(name: str = 'clip.mp4', size: int = 1000) -> Path:
    p = Path(tmpdir('up-')) / name
    p.write_bytes(b'\0' * size)
    return p


class Rules(unittest.TestCase):
    def test_clean_file_passes(self) -> None:
        self.assertEqual(upload_problems(clip(), 'Episode 14', 'unlisted', ['Episode 13']), [])

    def test_duplicate_title_stops_ignoring_case_and_spaces(self) -> None:
        p = upload_problems(clip(), '  episode   13 ', 'unlisted', ['Episode 13'])
        self.assertTrue(any('duplicate' in x for x in p), p)

    def test_public_is_refused(self) -> None:
        self.assertTrue(any('unlisted or private only' in x for x in upload_problems(clip(), 'T', 'public', [])))

    def test_not_a_video_and_bad_title(self) -> None:
        p = upload_problems(clip('notes.txt'), 'a' * 101, 'private', [])
        self.assertTrue(any('not a video' in x for x in p) and any('100' in x for x in p), p)
        self.assertTrue(any('< or >' in x for x in upload_problems(clip(), 'a <b>', 'private', [])))


class OwnFiles(unittest.TestCase):
    """Nothing from the credentials directory is uploaded, and a link is judged by the file it leads to."""
    TOOLS = (('studio_upload_video', 'file_path', '.mp4', {'title': 'Episode 14', 'dry_run': True}),
             ('upload_video', 'file_path', '.mp4', {'title': 'Episode 14', 'privacy': 'private', 'dry_run': True}),
             ('upload_thumbnail', 'image_path', '.png', {'video_id': 'episodevid1', 'dry_run': True}),
             ('upload_caption', 'file_path', '.srt', {'video_id': 'episodevid1', 'language': 'en', 'dry_run': True}))

    def test_files_and_links(self) -> None:
        from youtube_studio_mcp import server
        c, fake = make_client([video('episodevid1', 'PT1H', title='Episode 13')])
        server.init(c.cfg, c)
        outside = Path(tmpdir('up-'))
        for tool, argument, suffix, args in self.TOOLS:
            inside = c.cfg.home / f'copy{suffix}'
            inside.write_text('secret')
            c.cfg.token_path.write_text('{}')
            note = outside / 'note.txt'
            note.write_text('text')
            links = [outside / f'{tool}-{i}{suffix}' for i in range(3)]
            for link, target in zip(links, (inside, c.cfg.token_path, note)):
                link.symlink_to(target)
            for path in (inside, *links):
                with self.subTest(tool=tool, path=path.name):
                    r = call_tool(tool, args | {argument: str(path)})
                    self.assertTrue(r.is_error, r.content)
                    self.assertRegex(r.content[0].text, 'credentials directory|expected|not a video file')
        self.assertEqual(fake.writes, [])


class ThroughMCP(unittest.TestCase):
    def call(self, args: dict) -> dict:
        from youtube_studio_mcp import server as mcp_server
        from mcp import Client
        c, _ = make_client([video('episodevid1', 'PT1H', title='Episode 13')])
        mcp_server.init(c.cfg, c)

        async def run():
            async with Client(mcp_server.mcp) as cl:
                return await cl.call_tool('studio_upload_video', args)
        return json.loads(asyncio.run(run()).content[0].text)

    def test_duplicate_is_a_policy_block_before_any_browser(self) -> None:
        r = self.call({'file_path': str(clip()), 'title': 'Episode 13', 'dry_run': True})
        self.assertEqual(r['policy']['verdict'], 'BLOCK')

    def test_uploaded_meanwhile_by_another_session(self) -> None:
        from unittest import mock

        from youtube_studio_mcp import server as mcp_server

        async def studio(go: Any) -> dict[str, Any]:
            return await go(None)
        with mock.patch.object(mcp_server, '_studio', studio), \
                mock.patch.object(mcp_server, '_channel_titles', side_effect=[[], ['Episode 14']]), \
                mock.patch.object(mcp_server, 'run_upload', side_effect=AssertionError('uploaded')):
            r = self.call({'file_path': str(clip()), 'title': 'Episode 14'})
        self.assertEqual(r['policy']['verdict'], 'BLOCK')

    def test_dry_run_reports_the_plan(self) -> None:
        r = self.call({'file_path': str(clip(size=777)), 'title': 'Episode 14', 'privacy': 'private', 'dry_run': True})
        self.assertEqual((r['dry_run'], r['size_bytes'], r['privacy']), (True, 777, 'private'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
