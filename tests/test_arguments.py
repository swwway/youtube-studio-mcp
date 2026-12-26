"""An argument that a tool does not have stops the call: dropped in silence, a misspelled `dry_run` would be a real edit."""
from __future__ import annotations

import asyncio
import unittest
from typing import Any
from unittest import mock

from fakes import call_tool, make_client, tmpdir, video
from mcp import Client

from youtube_studio_mcp import server

VID = 'shortvideo1'


class Arguments(unittest.TestCase):
    def setUp(self) -> None:
        self.client, self.fake = make_client([video(VID, 'PT50S')], playlists=[{
            'id': 'PLlist', 'snippet': {'title': 'List', 'channelId': 'UCaaaaaaaaaaaaaaaaaaaaaa'}, 'status': {'privacyStatus': 'private'}}])
        server.init(self.client.cfg, self.client)

    def refused(self, tool: str, args: dict[str, Any], name: str) -> None:
        r = call_tool(tool, args)
        self.assertTrue(r.is_error, (tool, args))
        self.assertIn(f"has no argument '{name}'", r.content[0].text)
        self.assertEqual((self.fake.calls, self.fake.writes), ([], []))

    def test_a_misspelled_dry_run_is_not_an_edit(self) -> None:
        for name in ('dryrun', 'dryRun', 'dry-run', 'DRY_RUN'):
            for tool, args in (
                    ('update_video_metadata', {'video_id': VID, 'title': 'New'}),
                    ('set_video_chapters', {'video_id': VID, 'chapters': [{'start': '0:00', 'title': 'a'}, {'start': '0:15', 'title': 'b'},
                                                                          {'start': '0:30', 'title': 'c'}]}),
                    ('set_video_visibility', {'video_id': VID, 'privacy': 'unlisted'}),
                    ('create_playlist', {'title': 'New'}),
                    ('add_video_to_playlist', {'video_id': VID, 'playlist_id': 'PLlist'}),
                    ('rollback_video_metadata', {'snapshot_id': 1})):
                with self.subTest(tool=tool, name=name):
                    self.refused(tool, args | {name: True}, name)

    def test_a_misspelled_privacy_does_not_fall_back_to_the_default(self) -> None:
        self.refused('create_playlist', {'title': 'New', 'privacy_status': 'private'}, 'privacy_status')
        with mock.patch.object(server, 'run_upload', side_effect=AssertionError('uploaded')):
            self.refused('studio_upload_video', {'file_path': tmpdir('up-') + '/a.mp4', 'title': 'New', 'privacy_status': 'private'},
                         'privacy_status')

    def test_every_tool_says_so_in_its_schema_and_does_so(self) -> None:
        async def tools() -> list[Any]:
            async with Client(server.mcp) as cl:
                return (await cl.list_tools()).tools
        listed = asyncio.run(tools())
        self.assertGreater(len(listed), 30)
        for t in listed:
            with self.subTest(t.name):
                self.assertIs(t.input_schema['additionalProperties'], False)
                self.refused(t.name, {'no_such_argument': 1}, 'no_such_argument')

    def test_the_answer_names_the_arguments_it_takes(self) -> None:
        text = call_tool('set_video_visibility', {'video_id': VID, 'privacy': 'unlisted', 'dryrun': True}).content[0].text
        self.assertIn('Nothing was done', text)
        self.assertIn('dry_run', text)
        self.assertIn('no arguments', call_tool('get_quota_status', {'fresh': True}).content[0].text)


if __name__ == '__main__':
    unittest.main(verbosity=2)
