"""policy gate: public long-form, public Short HitL, edits + snapshots, delete, foreign channel."""
from __future__ import annotations

import asyncio
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

from fakes import CH, OTHER, FakeAnalytics, FakeYouTube, RetentionAnalytics, call_tool, make_client, video

from youtube_studio_mcp.api_layer import oauth
from youtube_studio_mcp.api_layer.youtube_client import YouTubeClient
from youtube_studio_mcp.core.policy_gate import PolicyError, PolicyGate, VideoFacts, Verdict

LONG = 'PT1H30M'   # 90-minute meeting
SHORT = 'PT45S'


def facts(dur: int | None, privacy: str = 'private', ch: str = CH) -> VideoFacts:
    return VideoFacts('abcdefghijk', ch, dur, privacy)


class GateUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.g = PolicyGate(CH)

    def test_longform_public_blocked_even_with_every_flag(self) -> None:
        d = self.g.check_visibility(facts(90 * 60), 'public', confirm_public=True, preview_ok=True)
        self.assertEqual(d.verdict, Verdict.BLOCK)

    def test_unknown_duration_is_longform(self) -> None:
        d = self.g.check_visibility(facts(None), 'public', confirm_public=True, preview_ok=True)
        self.assertEqual(d.verdict, Verdict.BLOCK)

    def test_short_public_needs_confirm_and_preview(self) -> None:
        self.assertEqual(self.g.check_visibility(facts(45), 'public').verdict, Verdict.NEEDS_CONFIRMATION)
        self.assertEqual(self.g.check_visibility(facts(45), 'public', confirm_public=True).verdict,
                         Verdict.NEEDS_CONFIRMATION)
        self.assertEqual(self.g.check_visibility(facts(45), 'public', confirm_public=True, preview_ok=True).verdict,
                         Verdict.ALLOW)
        self.assertEqual(self.g.check_visibility(facts(181), 'public', confirm_public=True, preview_ok=True).verdict,
                         Verdict.BLOCK)

    def test_unlisted_private_autonomous(self) -> None:
        for p in ('unlisted', 'private'):
            self.assertEqual(self.g.check_visibility(facts(90 * 60, 'public'), p).verdict, Verdict.ALLOW)

    def test_delete_blocked(self) -> None:
        self.assertEqual(self.g.check_delete(facts(45)).verdict, Verdict.BLOCK)

    def test_other_channel_and_no_channel_rejected(self) -> None:
        self.assertEqual(self.g.check_channel(OTHER).verdict, Verdict.BLOCK)
        self.assertEqual(self.g.check_edit(facts(45, ch=OTHER)).verdict, Verdict.BLOCK)
        for channel in (CH, None):
            self.assertEqual(PolicyGate(None).check_channel(channel).verdict, Verdict.BLOCK)

    def test_metadata_cannot_touch_visibility(self) -> None:
        self.assertEqual(self.g.check_metadata_fields({'title', 'publishAt'}).verdict, Verdict.BLOCK)

    def test_studio_save_needs_confirm(self) -> None:
        self.assertEqual(self.g.check_studio_save(facts(5400), confirm_flag=False, preview_ok=True).verdict,
                         Verdict.NEEDS_CONFIRMATION)
        self.assertEqual(self.g.check_studio_save(facts(5400), confirm_flag=True, preview_ok=True).verdict, Verdict.ALLOW)


class GateThroughClient(unittest.TestCase):
    def test_90min_public_hard_blocked_no_api_write(self) -> None:
        c, fake = make_client([video('longvideo01', LONG, 'unlisted')])
        dry = c.set_visibility('longvideo01', 'public', dry_run=True)
        self.assertEqual(dry['decision']['verdict'], 'BLOCK')
        self.assertNotIn('preview_token', dry)
        with self.assertRaises(PolicyError) as e:
            c.set_visibility('longvideo01', 'public', confirm_public=True, preview_token='forged')
        self.assertEqual(e.exception.decision.verdict, Verdict.BLOCK)
        self.assertEqual(fake.writes, [])
        self.assertEqual(fake.db['longvideo01']['status']['privacyStatus'], 'unlisted')

    def test_short_public_blocked_without_hitl_then_allowed(self) -> None:
        c, fake = make_client([video('shortvideo1', SHORT), video('shortvideo2', SHORT)])
        with self.assertRaises(PolicyError) as e:
            c.set_visibility('shortvideo1', 'public')
        self.assertEqual(e.exception.decision.verdict, Verdict.NEEDS_CONFIRMATION)
        dry = c.set_visibility('shortvideo1', 'public', dry_run=True)
        self.assertEqual(dry['decision']['verdict'], 'NEEDS_CONFIRMATION')
        tok = dry['preview_token']
        with self.assertRaises(PolicyError):  # token without explicit confirm flag
            c.set_visibility('shortvideo1', 'public', preview_token=tok)
        with self.assertRaises(PolicyError):  # token of another video
            c.set_visibility('shortvideo2', 'public', confirm_public=True, preview_token=tok)
        self.assertEqual(fake.writes, [])
        out = c.set_visibility('shortvideo1', 'public', confirm_public=True, preview_token=tok)
        self.assertTrue(out['changed'])
        self.assertEqual(fake.db['shortvideo1']['status']['privacyStatus'], 'public')
        c.set_visibility('shortvideo1', 'private')
        with self.assertRaises(PolicyError):  # single use
            c.set_visibility('shortvideo1', 'public', confirm_public=True, preview_token=tok)

    def test_edits_allowed_and_snapshotted(self) -> None:
        c, fake = make_client([video('longvideo01', LONG, 'private', publishAt=None)])
        fake.db['longvideo01']['status']['publishAt'] = '2026-12-31T10:00:00Z'
        r = c.update_metadata('longvideo01', {'title': 'Выпуск 9: вопросы недели', 'tags': ['demo', 'q&a']})
        self.assertTrue(r['changed'])
        snap = c.store.get_snapshot(r['snapshot_id'])
        self.assertEqual(snap.title, 'Video longvideo01')
        ch = [{'start': '0:00', 'title': 'Вступление'}, {'start': '12:30', 'title': 'Вопрос 1'},
              {'start': '1:05:00', 'title': 'Итоги'}]
        r2 = c.set_chapters('longvideo01', ch)
        self.assertIn('0:12:30 Вопрос 1', fake.db['longvideo01']['snippet']['description'])
        self.assertEqual(fake.db['longvideo01']['snippet']['tags'], ['demo', 'q&a'])  # untouched field kept
        r3 = c.set_visibility('longvideo01', 'unlisted')
        self.assertEqual(fake.db['longvideo01']['status']['privacyStatus'], 'unlisted')
        self.assertNotIn('publishAt', fake.db['longvideo01']['status'])  # schedule to go public is cleared
        self.assertEqual(r3['schedule_cleared'], '2026-12-31T10:00:00Z')
        self.assertEqual(len({r['snapshot_id'], r2['snapshot_id'], r3['snapshot_id']}), 3)
        self.assertEqual(len(c.store.list_snapshots(CH, 'longvideo01')), 3)

    def test_bad_chapters_rejected_before_api(self) -> None:
        c, fake = make_client([video('longvideo01', LONG)])
        with self.assertRaises(ValueError):
            c.set_chapters('longvideo01', [{'start': '0:05', 'title': 'a'}, {'start': '1:00', 'title': 'b'}])
        self.assertEqual(fake.writes, [])

    def test_foreign_channel_video_and_token_rejected(self) -> None:
        c, fake = make_client([video('foreignvid1', LONG, channel=OTHER)])
        with self.assertRaises(PolicyError):
            c.update_metadata('foreignvid1', {'title': 'x' * 30})
        c2, _ = make_client([video('longvideo01', LONG)], token_channel=OTHER)
        with self.assertRaises(PolicyError):
            c2.list_videos()
        c3, _ = make_client([video('longvideo01', LONG)], channel_cfg=None)
        with self.assertRaises(PolicyError):
            c3.update_metadata('longvideo01', {'title': 'x' * 30})
        self.assertEqual(fake.writes, [])

    def test_playlist_rules(self) -> None:
        pub = {'id': 'PLpublic', 'snippet': {'title': 'Open', 'channelId': CH}, 'status': {'privacyStatus': 'public'}}
        c, fake = make_client([video('longvideo01', LONG, 'unlisted')], playlists=[pub])
        with self.assertRaises(PolicyError):
            c.add_to_playlist('longvideo01', 'PLpublic')
        with self.assertRaises(PolicyError):
            c.create_playlist('Open course', privacy='public')
        self.assertEqual(fake.writes, [])


class PublicLongform(unittest.TestCase):
    def test_opt_in_still_needs_preview_and_confirm(self) -> None:
        c, fake = make_client([video('longvideo01', LONG, 'unlisted')], public_longform=True)
        with self.assertRaises(PolicyError) as e:
            c.set_visibility('longvideo01', 'public', confirm_public=True)
        self.assertEqual(e.exception.decision.verdict, Verdict.NEEDS_CONFIRMATION)
        self.assertEqual(fake.writes, [])
        tok = c.set_visibility('longvideo01', 'public', dry_run=True)['preview_token']
        self.assertTrue(c.set_visibility('longvideo01', 'public', confirm_public=True, preview_token=tok)['changed'])

    def test_unknown_duration_stays_blocked(self) -> None:
        g = PolicyGate(CH, allow_public_longform=True)
        self.assertEqual(g.check_visibility(facts(None), 'public', confirm_public=True, preview_ok=True).verdict, Verdict.BLOCK)

    def test_audit_follows_the_setting(self) -> None:
        for allowed, found in ((False, True), (True, False)):
            c, _ = make_client([video('longvideo01', LONG, 'public')], public_longform=allowed)
            codes = {f['code'] for f in c.audit_video('longvideo01')['findings']}
            self.assertEqual('policy_public_longform' in codes, found)


class StudioSwitch(unittest.TestCase):
    def test_studio_tool_refuses_when_off(self) -> None:
        from dataclasses import replace

        from mcp import Client

        from youtube_studio_mcp import server
        c, _ = make_client([video('longvideo01', LONG, 'unlisted')])
        server.init(replace(c.cfg, studio_enabled=False), c)

        async def run():
            async with Client(server.mcp) as cl:
                return await cl.call_tool('studio_session_status', {})
        r = asyncio.run(run())
        self.assertTrue(r.is_error)
        self.assertIn('YTS_ENABLE_STUDIO', r.content[0].text)


class Playlist(unittest.TestCase):
    def test_second_add_does_not_duplicate(self) -> None:
        pl = {'id': 'PLlink', 'snippet': {'title': 'Course', 'channelId': CH}, 'status': {'privacyStatus': 'unlisted'}}
        c, fake = make_client([video('longvideo01', LONG, 'unlisted')], playlists=[pl])
        self.assertTrue(c.add_to_playlist('longvideo01', 'PLlink')['changed'])
        self.assertFalse(c.add_to_playlist('longvideo01', 'PLlink')['changed'])
        self.assertEqual([w[0] for w in fake.writes], ['playlistItems.insert'])


class GateThroughMCP(unittest.TestCase):
    """The same rules through MCP tool calls (in-process client, fake API)."""

    def test_tools(self) -> None:
        from youtube_studio_mcp import server
        c, fake = make_client([video('longvideo01', LONG, 'unlisted')])
        server.init(c.cfg, c)
        res = [call_tool(name, {'video_id': 'longvideo01'} | args) for name, args in (
            ('set_video_visibility', {'privacy': 'public', 'confirm_public': True}), ('delete_video', {}),
            ('set_video_visibility', {'privacy': 'private'}))]
        self.assertEqual(res[0].structured_content['policy']['verdict'], 'BLOCK')
        self.assertEqual(res[1].structured_content['policy']['verdict'], 'BLOCK')
        self.assertTrue(res[2].structured_content['changed'])
        self.assertEqual(fake.db['longvideo01']['status']['privacyStatus'], 'private')


class ChannelOfTheToken(unittest.TestCase):
    VIDEO_CALLS = {
        'details': lambda c: c.video_details('longvideo01'),
        'captions': lambda c: c.list_captions('longvideo01'),
        'transcript': lambda c: c.transcript('longvideo01'),
        'comments of a video': lambda c: c.comments('longvideo01'),
        'audit': lambda c: c.audit_video('longvideo01'),
        'analytics of a video': lambda c: c.video_analytics('longvideo01'),
        'breakdown of a video': lambda c: c.analytics_breakdown('day', 'longvideo01'),
        'text': lambda c: c.update_metadata('longvideo01', {'title': 'New'}),
        'chapters': lambda c: c.set_chapters('longvideo01', [{'start': s, 'title': s} for s in ('0:00', '1:00', '2:00')]),
        'visibility': lambda c: c.set_visibility('longvideo01', 'unlisted'),
        'rollback': lambda c: c.rollback(snapshot_id=1),
        'playlist': lambda c: c.add_to_playlist('longvideo01', 'PLown'),
    }
    CHANNEL_CALLS = {
        'videos': lambda c: c.list_videos(),
        'playlists': lambda c: c.list_playlists(),
        'comments': lambda c: c.comments(),
        'analytics': lambda c: c.channel_analytics(),
        'breakdown': lambda c: c.analytics_breakdown('day'),
        'new playlist': lambda c: c.create_playlist('Course'),
    }

    def test_new_sign_in_to_another_channel_is_noticed_at_once(self) -> None:
        lists = [{'id': 'PLown', 'snippet': {'title': 'Own', 'channelId': CH}, 'status': {'privacyStatus': 'unlisted'}}]
        videos = [video('longvideo01', LONG)]
        old, fake = make_client(videos, playlists=lists)
        old._yta = RetentionAnalytics()
        fake.srt = {'c1': '1\n00:00:01,000 --> 00:00:02,000\nHello\n'}
        calls = self.CHANNEL_CALLS | self.VIDEO_CALLS
        for call in calls.values():
            call(old)
        old.get_video('longvideo01')
        for name, call in calls.items():
            with self.subTest(name):
                fake = FakeYouTube(videos, OTHER, lists)
                with self.assertRaisesRegex(PolicyError, 'token is authorized for channel'):
                    call(YouTubeClient(old.cfg, old.store, old.gate, youtube=fake, analytics=FakeAnalytics()))
                self.assertEqual((fake.writes, fake.calls), ([], ['channels.list']))

    def test_another_configured_channel_gets_nothing_remembered_for_the_first(self) -> None:
        old, _ = make_client([], playlists=[{'id': 'PLold', 'snippet': {'title': 'Private plans', 'channelId': CH},
                                             'status': {'privacyStatus': 'private'}}])
        self.assertIn('Private plans', str(old.list_playlists()))
        new = YouTubeClient(old.cfg, old.store, PolicyGate(OTHER), youtube=FakeYouTube([], OTHER), analytics=FakeAnalytics())
        self.assertNotIn('Private plans', str(new.list_playlists()))

    def test_snapshots_of_another_channel_are_not_listed(self) -> None:
        from youtube_studio_mcp import server
        c, _ = make_client([video('longvideo01', LONG)])
        c.update_metadata('longvideo01', {'title': 'New'})
        for channel, seen in ((CH, 1), (OTHER, 0), (None, 0)):
            server.init(replace(c.cfg, channel_id=channel), c)
            for video_id in (None, 'longvideo01'):
                self.assertEqual(len(server.list_snapshots(video_id, 20)['snapshots']), seen)

    def test_both_google_services_share_the_sign_in_that_was_checked(self) -> None:
        c, _ = make_client([])
        c._yt = c._yta = None
        with patch.object(oauth, 'load_credentials', side_effect=lambda cfg: object()), \
                patch('googleapiclient.discovery.build', side_effect=lambda *a, credentials, **k: credentials):
            self.assertIs(c.yt, c.yta)

    def test_editor_does_not_open_for_a_video_of_another_channel(self) -> None:
        from youtube_studio_mcp import server
        c, _ = make_client([video('foreignvid1', LONG, channel=OTHER)])
        server.init(c.cfg, c)
        with patch.object(server, '_studio', side_effect=AssertionError('the browser was opened')):
            r = call_tool('studio_open_video_editor', {'video_id': 'foreignvid1'})
        self.assertEqual(r.structured_content['policy']['verdict'], 'BLOCK')


class PreviewTokens(unittest.TestCase):
    """A token opens one change: this video, this action, these parameters, once, for 30 minutes."""
    OWN = ('shortvideo1', 'set_visibility', {'privacy': 'public'})

    def setUp(self) -> None:
        self.store = make_client([])[0].store
        self.token = self.store.issue_preview(*self.OWN)

    def opens(self, *change) -> tuple[bool, bool]:
        return self.store.peek_preview(self.token, *change), self.store.consume_preview(self.token, *change)

    def test_only_its_own_change_and_only_once(self) -> None:
        for other in (('shortvideo2', *self.OWN[1:]), ('shortvideo1', 'rollback', self.OWN[2]), (*self.OWN[:2], {'privacy': 'unlisted'})):
            self.assertEqual(self.opens(*other), (False, False), other)
        self.assertEqual(self.opens(*self.OWN), (True, True))
        self.assertEqual(self.opens(*self.OWN), (False, False))
        self.assertIsNone(self.store.get_preview(self.token))

    def test_thirty_minutes(self) -> None:
        now = time.time()
        for minutes, alive in ((29, True), (31, False)):
            with patch('youtube_studio_mcp.core.store.time.time', lambda m=minutes: now + m * 60):
                self.assertIs(self.store.peek_preview(self.token, *self.OWN), alive)
                self.assertIs(self.store.get_preview(self.token) is not None, alive)
        with patch('youtube_studio_mcp.core.store.time.time', lambda: now + 31 * 60):
            self.assertFalse(self.store.consume_preview(self.token, *self.OWN))


if __name__ == '__main__':
    unittest.main(verbosity=2)
