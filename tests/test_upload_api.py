"""upload_video: the real Google library on a fake wire, so that its way of going on after a break is tested too."""
from __future__ import annotations

import asyncio
import json
import socket
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
from unittest import mock

import httplib2
from fakes import OTHER, FakeYouTube, call_tool, make_client, tmpdir, video
from googleapiclient.discovery import build

from youtube_studio_mcp import server
from youtube_studio_mcp.api_layer import youtube_client
from youtube_studio_mcp.core.locks import alone
from youtube_studio_mcp.core.policy_gate import PolicyError
from youtube_studio_mcp.core.store import UPLOADS_PER_DAY

CHUNK = 256 * 1024
NEW = 'newvideo001'


class Wire:
    """The upload address of YouTube. `trouble`: what happens to the n-th piece instead of, or after, taking it."""

    def __init__(self, fake: FakeYouTube):
        self.fake, self.got, self.made, self.body = fake, b'', 0, {}
        self.trouble: dict[int, Any] = {}
        self.pieces, self.started, self.privacy = 0, 0, None
        self.silent_queries = 0

    def request(self, uri: str, method: str = 'GET', body: Any = None, headers: Any = None, **_: Any) -> Any:
        if method == 'POST':
            self.started += 1
            self.body, self.got = json.loads(body), b''
            return httplib2.Response({'status': 200, 'location': 'https://upload.example/session'}), b''
        if headers['Content-Range'].startswith('bytes */'):
            if self.silent_queries:
                self.silent_queries -= 1
                raise socket.timeout('timed out')
            return self.state(int(headers['Content-Range'].rsplit('/', 1)[1]))
        self.pieces += 1
        what = self.trouble.pop(self.pieces, None)
        if what in (None, 'answer lost', 'unreadable', 'no id', 'taken, 503'):
            self.got += body.read(CHUNK) if hasattr(body, 'read') else body
        size = int(headers['Content-Range'].rsplit('/', 1)[1])
        if what == 'answer lost':
            self.state(size)
            raise socket.timeout('timed out')
        if isinstance(what, Exception):
            raise what
        if what in ('unreadable', 'no id', 'taken, 503'):
            self.state(size)
            return httplib2.Response({'status': 503 if '503' in what else 200}), b'<html>' if what == 'unreadable' else b'{}'
        if isinstance(what, int):
            return httplib2.Response({'status': what}), b'{"error": {"message": "sorry", "errors": [{"reason": "uploadLimitExceeded"}]}}'
        return self.state(size)

    def state(self, size: int) -> Any:
        if len(self.got) < size:
            return httplib2.Response({'status': 308} | ({'range': f'bytes=0-{len(self.got) - 1}'} if self.got else {})), b''
        if NEW not in self.fake.db:
            self.made += 1
            v = video(NEW, 'PT0S', self.privacy or self.body['status'].get('privacyStatus', 'public'), title=self.body['snippet']['title'])
            self.fake.db[NEW] = v
        return httplib2.Response({'status': 200}), json.dumps(self.fake.db[NEW]).encode()


class Upload(unittest.TestCase):
    def setUp(self) -> None:
        self.client, self.fake = make_client([video('episodevid1', 'PT1H', title='Episode 13')])
        self.wire = Wire(self.fake)
        real, fake_videos = build('youtube', 'v3', http=self.wire, cache_discovery=False), self.fake.videos
        self.fake.videos = lambda: NS(list=fake_videos().list, update=fake_videos().update, insert=real.videos().insert)
        server.init(self.client.cfg, self.client)
        self.file = Path(tmpdir('up-')) / 'clip.mp4'
        self.file.write_bytes(bytes(range(256)) * 2500)  # three pieces
        for target, name, value in ((youtube_client, 'UPLOAD_CHUNK', CHUNK), (youtube_client, 'UPLOAD_PAUSES_S', (0, 0)),
                                    (server, 'UPLOAD_LOOK_PAUSE_S', 0)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def upload(self, **args: Any) -> Any:
        return call_tool('upload_video', {'file_path': str(self.file), 'title': 'Episode 14', 'privacy': 'unlisted'} | args)

    def test_whole_file_with_the_privacy_that_was_asked(self) -> None:
        for privacy in ('unlisted', 'private'):
            with self.subTest(privacy):
                self.setUp()
                out = self.upload(privacy=privacy, description='About').structured_content
                self.assertEqual(self.wire.got, self.file.read_bytes())
                self.assertEqual(self.wire.body, {'snippet': {'title': 'Episode 14', 'description': 'About'},
                                                  'status': {'privacyStatus': privacy, 'selfDeclaredMadeForKids': False}})
                self.assertEqual((out['video_id'], out['verified_by_api'], out['api']['privacy']), (NEW, True, privacy))

    def test_without_a_privacy_nothing_is_sent(self) -> None:
        r = call_tool('upload_video', {'file_path': str(self.file), 'title': 'Episode 14'})
        self.assertTrue(r.is_error)
        for privacy in ('public', '', None):
            self.assertTrue(self.upload(privacy=privacy).is_error, privacy)
            with self.assertRaises(Exception):
                self.client.plan_upload(str(self.file), 'Episode 14', privacy)
        self.assertEqual(self.wire.started, 0)

    def test_the_privacy_is_read_back_from_youtube(self) -> None:
        self.wire.privacy = 'private'
        out = self.upload().structured_content
        self.assertEqual((out['verified_by_api'], out['api']['privacy']), (False, 'private'))
        self.assertIn('set_video_visibility', out['warning'])

    def test_a_check_that_fails_does_not_look_like_a_failed_upload(self) -> None:
        with mock.patch.object(self.client, 'video_details', side_effect=youtube_client.ApiError('not found')):
            out = self.upload().structured_content
        self.assertEqual((out['video_id'], out['verified_by_api']), (NEW, None))
        self.assertIn('do not upload again', out['warning'])

    def test_dry_run_duplicate_and_foreign_channel_send_nothing(self) -> None:
        self.assertTrue(self.upload(dry_run=True).structured_content['dry_run'])
        self.assertEqual(self.upload(title=' episode  13').structured_content['policy']['verdict'], 'BLOCK')
        self.fake.channel, self.client._channel = OTHER, None
        self.assertEqual(self.upload().structured_content['policy']['verdict'], 'BLOCK')
        self.assertEqual(self.wire.started, 0)

    def test_a_break_goes_on_in_the_same_upload(self) -> None:
        for trouble in ({2: socket.timeout('timed out')}, {2: 503}, {3: 'answer lost'}, {1: 'answer lost', 3: ConnectionResetError()}):
            with self.subTest(trouble):
                self.setUp()
                self.wire.trouble = dict(trouble)
                self.assertTrue(self.upload().structured_content['verified_by_api'])
                self.assertEqual((self.wire.got, self.wire.made, self.wire.started), (self.file.read_bytes(), 1, 1))

    def test_a_break_before_the_end_leaves_nothing_and_may_be_repeated(self) -> None:
        self.wire.trouble = {n: socket.timeout('timed out') for n in (2, 3, 4)}
        r = self.upload()
        self.assertTrue(r.is_error)
        self.assertIn('there is no new video', r.content[0].text)
        self.assertTrue(self.upload().structured_content['verified_by_api'])

    def test_a_break_at_the_end_is_a_doubt_and_a_repeat_is_refused(self) -> None:
        self.wire.trouble = {n: socket.timeout('timed out') for n in (3, 4, 5)}
        r = self.upload()
        self.assertIn('may be on the channel', r.content[0].text)
        self.assertEqual(self.upload().structured_content['policy']['verdict'], 'BLOCK')
        self.assertEqual(self.wire.started, 1)

    def test_the_last_piece_is_seen_whenever_the_library_sends_it(self) -> None:
        """After a break the library sends the next piece in the call that asks for the position."""
        lost = 'answer lost'
        for pieces, trouble, silent in ((2, {1: lost, 2: lost}, 1), (3, {2: lost, 3: lost}, 1), (2, {1: lost, 2: 'taken, 503'}, 1),
                                        (2, {1: lost, 2: 'unreadable'}, 0), (1, {1: 'unreadable'}, 0), (1, {1: 'no id'}, 0),
                                        (1, {1: lost, 2: 404}, 0)):
            with self.subTest(pieces=pieces, trouble=trouble):
                self.setUp()
                self.file.write_bytes(b'x' * (CHUNK * pieces - 10))
                self.wire.trouble, self.wire.silent_queries = dict(trouble), silent
                self.fake_state_is_silent_once_made()
                r = self.upload()
                self.assertTrue(r.is_error, r.content)
                self.assertIn('may be on the channel', r.content[0].text)
                self.fake.db.pop(NEW, None)
                self.assertEqual(self.upload().structured_content['policy']['verdict'], 'BLOCK')
                self.assertEqual((self.wire.made, self.wire.started), (1, 1))

    def fake_state_is_silent_once_made(self) -> None:
        """YouTube has the video, and nothing it says about it arrives any more."""
        real = self.wire.request

        def request(uri: str, method: str = 'GET', body: Any = None, headers: Any = None, **more: Any) -> Any:
            if self.wire.made and (headers or {}).get('Content-Range', '').startswith('bytes */'):
                raise socket.timeout('timed out')
            return real(uri, method=method, body=body, headers=headers, **more)
        self.wire.request = request

    def test_a_kill_after_the_last_piece_leaves_the_mark(self) -> None:
        self.wire.trouble = {1: 'answer lost'}
        self.file.write_bytes(b'x' * (CHUNK * 2 - 10))
        real = self.wire.request

        def killed(uri: str, method: str = 'GET', **kw: Any) -> Any:
            out = real(uri, method=method, **kw)
            if self.wire.made:
                raise KeyboardInterrupt
            return out
        self.wire.request = killed
        with self.assertRaises(KeyboardInterrupt):
            self.client.send_video(self.client.plan_upload(str(self.file), 'Episode 14', 'private'), False)
        self.fake.db.pop(NEW)
        with self.assertRaises(PolicyError):
            self.client.plan_upload(str(self.file), 'Episode 14', 'private')

    def test_the_way_through_studio_sees_the_doubt_too(self) -> None:
        self.wire.trouble = {n: socket.timeout('timed out') for n in (3, 4, 5)}
        self.upload()
        r = call_tool('studio_upload_video', {'file_path': str(self.file), 'title': 'Episode 14', 'dry_run': True})
        self.assertEqual(r.structured_content['policy']['verdict'], 'BLOCK')

    def test_a_refusal_after_a_doubt_is_still_a_doubt(self) -> None:
        self.wire.trouble = {3: socket.timeout('timed out'), 4: 404}
        self.assertIn('may be on the channel', self.upload().content[0].text)

    def test_a_refusal_of_youtube_is_final(self) -> None:
        self.wire.trouble = {3: 400}
        r = self.upload()
        self.assertIn('own upload limit', r.content[0].text)
        self.assertIn('there is no new video', r.content[0].text)
        self.assertEqual(self.wire.pieces, 3)
        self.assertTrue(self.upload().structured_content['verified_by_api'])

    def test_youtube_that_takes_nothing_does_not_hang(self) -> None:
        with mock.patch.object(self.wire, 'state', return_value=(httplib2.Response({'status': 308}), b'')):
            self.assertIn('takes no more', self.upload().content[0].text)

    def test_a_video_not_listed_yet_is_not_uploaded_twice(self) -> None:
        self.upload()
        listed = self.fake.db.pop(NEW)
        self.assertIn('15 min', self.upload().structured_content['policy']['reason'])
        self.fake.db[NEW] = listed
        self.assertEqual(self.wire.started, 1)

    def test_uploads_have_a_limit_of_their_own(self) -> None:
        self.upload()
        q = self.client.store.quota_status()
        self.assertEqual((q['uploads_used'], q['uploads_limit']), (1, 100))
        self.assertLess(q['data_api_used'], 20)
        for _ in range(UPLOADS_PER_DAY - 1):
            self.client.store.charge('data', 'videos.insert', 0)
        self.assertIn('midnight', self.upload(title='Episode 15').content[0].text)
        self.assertEqual(self.wire.started, 1)

    def test_another_upload_is_waited_for_and_reads_are_not_held_up(self) -> None:
        with alone(self.client.cfg.home / 'uploads.lock', 0), mock.patch.object(server, 'EDIT_WAIT_S', 0):
            self.assertIn('Nothing was done', self.upload().content[0].text)
        free: list[bool] = []

        def tick() -> None:
            import threading
            t = threading.Thread(target=lambda: free.append(server._ONE_AT_A_TIME.acquire(timeout=1) and not server._ONE_AT_A_TIME.release()))
            t.start()
            t.join()
        with mock.patch.object(server.from_thread, 'check_cancelled', tick):
            self.upload()
        self.assertEqual(set(free), {True})

    def test_a_cancelled_call_stops_the_upload(self) -> None:
        from mcp import Client
        import threading
        reached, go = threading.Event(), threading.Event()
        send = self.wire.request

        def slow(uri: str, **kw: Any) -> Any:
            out = send(uri, **kw)
            if self.wire.pieces == 1 and not reached.is_set():
                reached.set()
                go.wait(5)
            return out
        self.wire.request = lambda uri, method='GET', **kw: slow(uri, method=method, **kw)

        async def run() -> None:
            async with Client(server.mcp, mode='legacy') as cl:
                task = asyncio.create_task(cl.call_tool('upload_video', {'file_path': str(self.file), 'title': 'Episode 14', 'privacy': 'private'}))
                await asyncio.to_thread(reached.wait, 5)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await asyncio.sleep(0.2)
                go.set()
                await asyncio.sleep(0.5)
        asyncio.run(run())
        self.assertTrue(reached.is_set())
        self.assertEqual((self.wire.pieces, self.wire.made), (1, 0))


class Covers(unittest.TestCase):
    """A Short keeps a cover only if it comes after processing."""

    def cover(self, duration: str, processing: str | None, uploaded: str = 'uploaded', **snippet: Any) -> tuple[Any, list[Any], list[str]]:
        v = video('shortvideo1', duration, 'private', **snippet)
        v['status']['uploadStatus'] = uploaded
        if processing:
            v['processingDetails'] = {'processingStatus': processing}
        c, fake = make_client([v])
        server.init(c.cfg, c)
        file = Path(tmpdir('cover-')) / 'cover.png'
        file.write_bytes(b'\x89PNG\r\n\x1a\n')
        asked: list[str] = []

        async def yes(_ctx: Any, params: Any) -> Any:
            from mcp.types import ElicitResult
            asked.append(params.message)
            return ElicitResult(action='accept', content={'confirm': True})
        r = call_tool('upload_thumbnail', {'video_id': 'shortvideo1', 'image_path': str(file)}, elicitation_callback=yes)
        return r, fake.writes, asked

    def test_a_short_in_processing_is_refused_before_the_question(self) -> None:
        for duration in ('PT30S', 'P0D'):
            for state in ('processing', 'failed', None):
                with self.subTest(duration=duration, state=state):
                    r, writes, asked = self.cover(duration, state)
                    self.assertTrue(r.is_error)
                    self.assertIn('Nothing was uploaded', r.content[0].text)
                    self.assertEqual((writes, asked), ([], []))

    def test_processing_that_began_after_the_question(self) -> None:
        v = video('shortvideo1', 'PT30S') | {'processingDetails': {'processingStatus': 'processing'}}
        c, fake = make_client([v])
        file = Path(tmpdir('cover-')) / 'cover.png'
        file.write_bytes(b'\x89PNG\r\n\x1a\n')
        with self.assertRaisesRegex(ValueError, 'Nothing was uploaded'):
            c.upload_thumbnail('shortvideo1', str(file))
        self.assertEqual(fake.writes, [])

    def test_a_processed_short_a_long_video_and_a_stream_take_it(self) -> None:
        for case in (('PT30S', 'succeeded'), ('PT30S', 'terminated', 'processed'), ('PT30S', None, 'processed'), ('PT1H', 'processing')):
            with self.subTest(case):
                r, writes, asked = self.cover(*case)
                self.assertFalse(r.is_error, r.content)
                self.assertEqual((len(writes), len(asked)), (1, 1))
        self.assertEqual(len(self.cover('P0D', None, liveBroadcastContent='upcoming')[1]), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
