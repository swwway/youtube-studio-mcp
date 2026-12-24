"""quota ledger, read cache, exact rollback from SQLite snapshots."""
from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pathlib import Path

from fakes import CH, failing, http_error, make_client, tmpdir, video

from youtube_studio_mcp.api_layer.youtube_client import ApiError, NoAnswer
from youtube_studio_mcp.core.policy_gate import PolicyError, Verdict
from youtube_studio_mcp.core.store import QuotaExceeded, Store

LONG = 'PT2H'


class Quota(unittest.TestCase):
    def test_units_add_up_and_cache_saves_quota(self) -> None:
        c, fake = make_client([video('longvideo01', LONG), video('shortvideo1', 'PT30S')])
        c.list_videos()                       # channels.list 1 + playlistItems.list 1 + videos.list 1
        self.assertEqual(c.store.used(), 3)
        c.list_videos()                       # cached: nothing spent
        c.get_video('longvideo01')            # warmed by list_videos: nothing spent
        self.assertEqual(c.store.used(), 3)
        c.list_videos(fresh=True)             # channel cached 1 h: playlistItems 1 + videos 1
        self.assertEqual(c.store.used(), 5)
        c.update_metadata('longvideo01', {'title': 'Выпуск 10: разбор таблиц'})  # fresh videos.list 1 + update 50
        self.assertEqual(c.store.used(), 56)
        c.list_captions('longvideo01')        # video cache was invalidated by the write: videos.list 1 + captions 50
        c.channel_analytics()                 # 4 analytics queries (incl. Shorts/long-form split), not Data API units
        q = c.store.quota_status()
        self.assertEqual(q['data_api_used'], 107)
        self.assertEqual(q['data_api_remaining'], 10_000 - 107)
        self.assertEqual(q['analytics_queries'], 4)
        by = {(r['api'], r['method']): r['units'] for r in q['by_method']}
        self.assertEqual(by[('data', 'videos.update')], 50)
        self.assertEqual(by[('data', 'captions.list')], 50)

    def test_budget_refuses_before_calling_api(self) -> None:
        c, fake = make_client([video('longvideo01', LONG)], quota=40)
        c.list_videos()
        n_calls = len(fake.calls)
        with self.assertRaises(QuotaExceeded):
            c.update_metadata('longvideo01', {'title': 'Выпуск 10: разбор таблиц'})
        self.assertEqual(fake.writes, [])
        self.assertEqual(len(fake.calls), n_calls + 1)  # only the fresh read went out, never the 50-unit write

    def test_pacific_day(self) -> None:
        self.assertEqual(Store.day_pt(datetime(2026, 12, 8, 7, 30, tzinfo=timezone.utc)), '2026-12-07')
        self.assertEqual(Store.day_pt(datetime(2026, 12, 8, 8, 30, tzinfo=timezone.utc)), '2026-12-08')

    def test_cache_invalidated_after_write(self) -> None:
        c, _ = make_client([video('longvideo01', LONG)])
        c.get_video('longvideo01')
        c.update_metadata('longvideo01', {'title': 'Новое название выпуска'})
        self.assertEqual(c.get_video('longvideo01')['snippet']['title'], 'Новое название выпуска')


class Rollback(unittest.TestCase):
    FIELDS = ('title', 'description', 'tags', 'categoryId', 'defaultLanguage')

    def test_restores_the_exact_previous_text_and_leaves_the_visibility(self) -> None:
        for shown, since in (('unlisted', 'private'), ('private', 'unlisted')):
            with self.subTest(since=since):
                self.undo_a_text_edit(shown, since)

    def undo_a_text_edit(self, shown: str, since: str) -> None:
        c, fake = make_client([video('longvideo01', LONG, shown, description='Первый абзац.\n\nСсылки внизу.',
                                     tags=['demo', 'выпуск 9'])])
        before = {k: fake.db['longvideo01']['snippet'][k] for k in self.FIELDS}
        r1 = c.update_metadata('longvideo01', {'title': 'Совсем другое название', 'description': 'Новый текст',
                                               'tags': ['x'], 'category_id': '22'})
        c.set_visibility('longvideo01', since)
        self.assertNotEqual(fake.db['longvideo01']['snippet']['title'], before['title'])
        dry = c.rollback(r1['snapshot_id'], dry_run=True)
        self.assertEqual(set(dry['diff']), {'title', 'description', 'tags', 'categoryId'})
        self.assertNotEqual(fake.db['longvideo01']['snippet']['title'], before['title'])  # dry run changed nothing
        out = c.rollback(r1['snapshot_id'])
        after = {k: fake.db['longvideo01']['snippet'][k] for k in self.FIELDS}
        self.assertEqual(after, before)
        self.assertIsNotNone(c.store.get_snapshot(r1['snapshot_id']).restored_at)
        pre = c.store.get_snapshot(out['snapshot_id'])
        self.assertEqual(pre.title, 'Совсем другое название')   # the rollback itself can be undone
        c.rollback(pre.id)
        self.assertEqual(fake.db['longvideo01']['snippet']['title'], 'Совсем другое название')
        self.assertEqual(fake.db['longvideo01']['status']['privacyStatus'], since)

    def test_restores_the_visibility_and_leaves_the_text(self) -> None:
        c, fake = make_client([video('longvideo01', LONG, 'unlisted')])
        r = c.set_visibility('longvideo01', 'private')
        c.update_metadata('longvideo01', {'title': 'New'})
        out = c.rollback(r['snapshot_id'])
        self.assertEqual(fake.db['longvideo01']['status']['privacyStatus'], 'unlisted')
        self.assertIsNotNone(c.store.get_snapshot(r['snapshot_id']).restored_at)
        c.rollback(out['snapshot_id'])  # the rollback itself can be undone
        self.assertEqual(fake.db['longvideo01']['status']['privacyStatus'], 'private')
        self.assertEqual(fake.db['longvideo01']['snippet']['title'], 'New')

    def test_undo_cancels_a_schedule_made_since_only_with_the_visibility(self) -> None:
        for before, asked, cancelled in (('private', 'unlisted', None), ('unlisted', 'private', '2027-01-01T10:00:00Z')):
            with self.subTest(before=before):
                c, fake = make_client([video('longvideo01', LONG, before)])
                edit = c.set_visibility('longvideo01', asked)['snapshot_id']
                fake.db['longvideo01']['status'] |= {'privacyStatus': 'private', 'publishAt': '2027-01-01T10:00:00Z'}  # by hand
                self.assertEqual(c.rollback(edit, dry_run=True)['schedule_cleared'], cancelled)
                out = c.rollback(edit)
                self.assertEqual((out['changed'], out.get('schedule_cleared')), (bool(cancelled), cancelled))
                now = fake.db['longvideo01']['status']
                self.assertEqual((now['privacyStatus'], 'publishAt' in now), (before, not cancelled))

    def test_snapshots_say_what_they_restore(self) -> None:
        c, _ = make_client([video('longvideo01', LONG, 'unlisted')])
        c.update_metadata('longvideo01', {'title': 'New'})
        c.rollback(c.set_visibility('longvideo01', 'private')['snapshot_id'])
        self.assertEqual([s.public_dict()['restores'] for s in c.store.list_snapshots(CH)],
                         [['visibility'], ['visibility'], ['title']])

    def test_fields_changed_by_somebody_else_stay(self) -> None:
        c, fake = make_client([video('longvideo01', LONG, 'unlisted', title='Old', description='d0', tags=[])])
        edit = c.update_metadata('longvideo01', {'title': 'New', 'tags': ['x']})['snapshot_id']
        fake.db['longvideo01']['snippet']['description'] = 'Written by hand'
        c.rollback(edit)
        sn = fake.db['longvideo01']['snippet']
        self.assertEqual((sn['title'], sn['description'], sn.get('tags') or []), ('Old', 'Written by hand', []))

    def test_undo_removes_what_the_edit_added(self) -> None:
        first = video('longvideo01', LONG, 'unlisted')
        for field in ('tags', 'defaultLanguage'):  # YouTube leaves empty fields out
            del first['snippet'][field]
        c, fake = make_client([first])
        c.rollback(c.update_metadata('longvideo01', {'tags': ['x'], 'default_language': 'en'})['snapshot_id'])
        self.assertFalse({'tags', 'defaultLanguage'} & set(fake.db['longvideo01']['snippet']))

    def test_undo_of_what_is_already_undone_sends_no_other_edit(self) -> None:
        c, fake = make_client([video('longvideo01', LONG, 'unlisted', title='Old', tags=['a'])])
        edit = c.update_metadata('longvideo01', {'tags': ['b']})['snapshot_id']
        c.store.cache_invalidate('own:')
        fake.db['longvideo01']['snippet']['tags'] = ['a']
        with failing(TimeoutError('timed out')), self.assertRaises(NoAnswer):
            c.update_metadata('longvideo01', {'title': 'Lost'})
        self.assertFalse(c.rollback(edit)['changed'])
        self.assertEqual(fake.db['longvideo01']['snippet']['title'], 'Old')

    def test_an_edit_saved_without_an_answer_can_be_undone(self) -> None:
        c, fake = make_client([video('longvideo01', LONG, 'unlisted', title='Old')])
        with failing(TimeoutError('timed out'), saved=True), self.assertRaises(NoAnswer):
            c.update_metadata('longvideo01', {'title': 'New'})
        c.rollback(c.store.list_snapshots(CH)[0].id)
        self.assertEqual(fake.db['longvideo01']['snippet']['title'], 'Old')

    def test_what_cannot_be_undone_leaves_no_snapshot(self) -> None:
        planned = video('longvideo01', LONG, 'private')
        planned['status']['publishAt'] = '2027-01-01T10:00:00Z'
        c, fake = make_client([planned])
        cover = Path(tmpdir('cover-')) / 'cover.png'
        cover.write_bytes(b'\x89PNG\r\n\x1a\n')
        c.upload_thumbnail('longvideo01', str(cover))
        out = c.set_visibility('longvideo01', 'private')
        self.assertEqual((out['changed'], out['snapshot_id'], out['schedule_cleared'], 'note' in out),
                         (True, None, '2027-01-01T10:00:00Z', False))
        self.assertNotIn('publishAt', fake.db['longvideo01']['status'])
        self.assertEqual(c.store.list_snapshots(CH), [])

    def test_a_refused_edit_leaves_no_snapshot(self) -> None:
        c, _ = make_client([video('longvideo01', LONG, 'unlisted')])
        for edit in (lambda: c.set_visibility('longvideo01', 'private'), lambda: c.update_metadata('longvideo01', {'title': 'New'})):
            with failing(http_error(403)), self.assertRaises(ApiError):
                edit()
        c.store.daily_quota = c.store.used('data') + 10
        with self.assertRaises(QuotaExceeded):
            c.set_visibility('longvideo01', 'private')
        self.assertEqual(c.store.list_snapshots(CH), [])

    def test_rollback_never_republishes_longform(self) -> None:
        c, fake = make_client([video('longvideo01', LONG, 'public')])   # legacy: was public before the policy
        r = c.set_visibility('longvideo01', 'unlisted')
        with self.assertRaises(PolicyError) as e:
            c.rollback(r['snapshot_id'], confirm_public=True)
        self.assertIs(e.exception.decision.verdict, Verdict.BLOCK)
        self.assertEqual(fake.db['longvideo01']['status']['privacyStatus'], 'unlisted')

    def test_rollback_to_public_short_needs_hitl(self) -> None:
        c, fake = make_client([video('shortvideo1', 'PT50S', 'public')])
        r = c.set_visibility('shortvideo1', 'private')
        dry = c.rollback(r['snapshot_id'], dry_run=True)
        self.assertEqual(dry['decision']['verdict'], 'NEEDS_CONFIRMATION')
        other = c.set_visibility('shortvideo1', 'public', dry_run=True)['preview_token']
        for given in ({}, {'confirm_public': True}, {'preview_token': dry['preview_token']},
                      {'confirm_public': True, 'preview_token': other}):
            with self.subTest(given), self.assertRaises(PolicyError) as e:
                c.rollback(r['snapshot_id'], **given)
            self.assertIs(e.exception.decision.verdict, Verdict.NEEDS_CONFIRMATION)
        self.assertEqual(fake.db['shortvideo1']['status']['privacyStatus'], 'private')
        c.rollback(r['snapshot_id'], confirm_public=True, preview_token=dry['preview_token'])
        self.assertEqual(fake.db['shortvideo1']['status']['privacyStatus'], 'public')

    def test_token_of_one_snapshot_restores_no_other(self) -> None:
        c, fake = make_client([video('shortvideo1', 'PT50S', 'public')])
        first = c.set_visibility('shortvideo1', 'private')['snapshot_id']
        token = c.rollback(first, dry_run=True)['preview_token']
        for edit in (lambda: c.set_visibility('shortvideo1', 'unlisted'), lambda: c.update_metadata('shortvideo1', {'title': 'New'})):
            snapshot = edit()['snapshot_id']
            for given in (token, 'used or expired'):
                with self.subTest(given), self.assertRaisesRegex(PolicyError, 'nothing restored'):
                    c.rollback(snapshot, confirm_public=True, preview_token=given)
        now = fake.db['shortvideo1']
        self.assertEqual((now['status']['privacyStatus'], now['snippet']['title']), ('unlisted', 'New'))

    def test_no_snapshot(self) -> None:
        c, _ = make_client([video('longvideo01', LONG)])
        with self.assertRaisesRegex(ValueError, 'no snapshot 7'):
            c.rollback(7)


if __name__ == '__main__':
    unittest.main(verbosity=2)
