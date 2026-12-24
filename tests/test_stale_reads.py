"""YouTube may serve the pre-update version for minutes after videos.update : a second write merged onto
that stale read reverted the first one. Write paths must lay our own recent writes over such reads, and nothing else:
what a person changed in the meantime stays."""
from __future__ import annotations

import asyncio
import copy
import time
import unittest
from http.client import IncompleteRead
from pathlib import Path
from typing import Any
from unittest import mock

import fakes
import httplib2
from fakes import CH, failing, http_error, make_client, video
from mcp import Client

from youtube_studio_mcp import server
from youtube_studio_mcp.api_layer.youtube_client import ApiError, NoAnswer
from youtube_studio_mcp.core.policy_gate import PolicyError

CHAPTERS = [{'start': '0:00', 'title': 'a'}, {'start': '10:00', 'title': 'b'}, {'start': '1:00:00', 'title': 'c'}]


class StaleReads(unittest.TestCase):
    def test_chapters_after_title_keep_the_title(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
        fake.stale = True
        c.update_metadata('longvideo01', {'title': 'Выпуск 1 — новое название', 'description': 'Лид выпуска.'})
        out = c.set_chapters('longvideo01', CHAPTERS)
        sn = fake.db['longvideo01']['snippet']
        self.assertEqual(sn['title'], 'Выпуск 1 — новое название')
        self.assertTrue(sn['description'].startswith('Лид выпуска.\n\nChapters:\n0:00'))
        self.assertEqual(out['earlier_edit_sent_again'],
                         {'title': {'from': 'Video longvideo01', 'to': 'Выпуск 1 — новое название'}})

    def test_the_same_chapters_twice_are_one_edit(self) -> None:
        for heading in ('Chapters:', 'Разделы выпуска:', ' Parts ', ''):
            with self.subTest(heading):
                c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted', description='Intro.\n\nOutro.\n\nLinks.')])
                c.set_chapters('longvideo01', CHAPTERS, heading=heading)
                block = '\n'.join(filter(None, (heading.strip(), '0:00:00 a', '0:10:00 b', '1:00:00 c')))
                self.assertEqual(fake.db['longvideo01']['snippet']['description'], f'Intro.\n\n{block}\n\nOutro.\n\nLinks.')
                self.assertFalse(c.set_chapters('longvideo01', CHAPTERS, heading=heading)['changed'])

    def test_visibility_back_and_forth_is_not_a_no_op(self) -> None:
        # a stale read still says "unlisted", so without the overlay the second call thinks nothing changes
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
        fake.stale = True
        c.set_visibility('longvideo01', 'private')
        out = c.set_visibility('longvideo01', 'unlisted')
        self.assertTrue(out['changed'])
        self.assertEqual(fake.db['longvideo01']['status']['privacyStatus'], 'unlisted')

    def test_video_just_made_private_stays_out_of_a_public_playlist(self) -> None:
        shared = {'id': 'PLopen', 'snippet': {'title': 'Open', 'channelId': CH}, 'status': {'privacyStatus': 'public'}}
        c, fake = make_client([video('shortvideo1', 'PT50S', 'public')], playlists=[shared])
        fake.stale = True
        c.set_visibility('shortvideo1', 'private')
        with self.assertRaises(PolicyError):
            c.add_to_playlist('shortvideo1', 'PLopen')
        self.assertNotIn('playlistItems.insert', [name for name, _ in fake.writes])

    def test_read_after_own_write_says_it_is_not_visible_yet(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
        fake.stale = True
        c.set_chapters('longvideo01', CHAPTERS)
        d = c.video_details('longvideo01', fresh=True)
        self.assertEqual(d['own_write_not_visible_yet'], ['snippet'])
        self.assertIn('read again later', d['note'])
        fake.stale = False
        self.assertNotIn('own_write_not_visible_yet', c.video_details('longvideo01', fresh=True))

    def test_fresh_reads_are_untouched(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
        out = c.update_metadata('longvideo01', {'title': 'Раз'})
        self.assertNotIn('earlier_edit_sent_again', out)
        self.assertNotIn('earlier_edit_sent_again', c.update_metadata('longvideo01', {'title': 'Два'}))

    def test_edits_of_a_person_stay(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
        c.update_metadata('longvideo01', {'title': 'Ours'})
        fake.db['longvideo01']['snippet']['title'] = 'Theirs'
        out = c.update_metadata('longvideo01', {'description': 'Ours too.'})
        self.assertEqual(fake.db['longvideo01']['snippet']['title'], 'Theirs')
        self.assertNotIn('earlier_edit_sent_again', out)
        self.assertEqual(c.store.get_snapshot(out['snapshot_id']).title, 'Theirs')
        self.assertNotIn('own_write_not_visible_yet', c.video_details('longvideo01', fresh=True))

    def test_any_older_version_of_ours_is_recognised(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
        versions = [copy.deepcopy(fake.db['longvideo01'])]
        for change in ({'title': 'Two'}, {'tags': ['b', 'a']}, {'description': 'Four.'}):
            c.update_metadata('longvideo01', change)
            versions.append(copy.deepcopy(fake.db['longvideo01']))
        fake.stale = True
        for old in versions[:-1]:
            old['snippet']['title'] += ' '
            old['snippet']['tags'].reverse()
            fake.before['longvideo01'] = old
            base, corrected = c._base('longvideo01')
            self.assertEqual(list(corrected), ['snippet'])
            self.assertEqual((base['snippet']['title'], base['snippet']['description'], base['snippet']['tags']),
                             ('Two', 'Four.', ['b', 'a']))

    def test_line_breaks_and_the_order_of_tags_are_edits_too(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted', description='One. Two.', tags=['a', 'b'])])
        fake.stale = True
        c.update_metadata('longvideo01', {'description': 'One.\n\nTwo.', 'tags': ['b', 'a']})
        self.assertEqual(set(c.update_metadata('longvideo01', {'title': 'New'})['earlier_edit_sent_again']),
                         {'description', 'tags'})
        sn = fake.db['longvideo01']['snippet']
        self.assertEqual((sn['title'], sn['description'], sn['tags']), ('New', 'One.\n\nTwo.', ['b', 'a']))

    def test_second_edit_of_line_breaks_survives_the_first_as_youtube_keeps_it(self) -> None:
        for field, first, kept, second in (('description', 'One.\n\nTwo.', 'One.\n\n Two.', 'One.\nTwo.'),
                                           ('tags', ['b', 'a', 'c'], ['c', 'a', 'b'], ['a', 'b', 'c'])):
            with self.subTest(field):
                c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
                c.update_metadata('longvideo01', {field: first})
                c.update_metadata('longvideo01', {field: second})
                fake.stale = True
                fake.before['longvideo01']['snippet'][field] = kept
                c.update_metadata('longvideo01', {'title': 'New'})
                sn = fake.db['longvideo01']['snippet']
                self.assertEqual((sn['title'], sn[field]), ('New', second))

    def test_our_edit_as_youtube_keeps_it_is_not_outdated(self) -> None:
        for sent in (1, 2):
            with self.subTest(sent=sent):
                c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
                for _ in range(sent):
                    fake.db['longvideo01'] = video('longvideo01', 'PT1H30M', 'unlisted')
                    self.assertTrue(c.update_metadata('longvideo01', {'title': 'New  title', 'tags': ['b', 'a']})['changed'])
                fake.db['longvideo01']['snippet'] |= {'title': 'New title', 'tags': ['a', 'b']}
                self.assertEqual(c._base('longvideo01')[1], {})
                self.assertNotIn('own_write_not_visible_yet', c.video_details('longvideo01', fresh=True))

    def test_edit_of_line_breaks_alone_is_visible_once_youtube_shows_it(self) -> None:
        c, _ = make_client([video('longvideo01', 'PT1H30M', 'unlisted', description='One. Two.')])
        c.update_metadata('longvideo01', {'description': 'One.\nTwo.'})
        self.assertNotIn('own_write_not_visible_yet', c.video_details('longvideo01', fresh=True))

    def test_spaces_at_line_ends_are_not_an_edit(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted', description='Original.')])
        first = c.update_metadata('longvideo01', {'description': 'One. \nTwo.\n', 'tags': ['a', ' a ', 'b']})
        sn = fake.db['longvideo01']['snippet']
        self.assertEqual((sn['description'], sn['tags']), ('One.\nTwo.', ['a', 'b']))
        self.assertFalse(c.update_metadata('longvideo01', {'description': 'One. \nTwo.\n', 'tags': ['a', 'a', 'b']})['changed'])
        self.assertEqual([s.id for s in c.store.list_snapshots(CH)], [first['snapshot_id']])

    def test_what_our_write_removed_does_not_come_back(self) -> None:
        planned = video('longvideo01', 'PT1H30M', 'private')
        planned['status']['publishAt'] = '2027-01-01T10:00:00Z'
        c, fake = make_client([planned])
        fake.stale = True
        c.update_metadata('longvideo01', {'tags': []})
        self.assertEqual(c.set_visibility('longvideo01', 'unlisted')['schedule_cleared'], '2027-01-01T10:00:00Z')
        base, corrected = c._base('longvideo01')
        self.assertFalse(base['snippet'].get('tags'))
        self.assertNotIn('publishAt', base['status'])
        self.assertEqual(list(corrected), ['status'])

    def test_unsettled_visibility_keeps_a_video_out_of_a_public_playlist(self) -> None:
        shared = {'id': 'PLopen', 'snippet': {'title': 'Open', 'channelId': CH}, 'status': {'privacyStatus': 'public'}}
        c, fake = make_client([video('shortvideo1', 'PT50S', 'unlisted')], playlists=[shared])
        token = c.set_visibility('shortvideo1', 'public', dry_run=True)['preview_token']
        c.set_visibility('shortvideo1', 'public', confirm_public=True, preview_token=token)
        fake.db['shortvideo1']['status']['privacyStatus'] = 'unlisted'
        with self.assertRaisesRegex(ValueError, 'try again'):
            c.add_to_playlist('shortvideo1', 'PLopen')
        self.assertNotIn('playlistItems.insert', [name for name, _ in fake.writes])


class SomebodyPutItBack(unittest.TestCase):
    """The version our write replaced is shown again: an outdated answer or a person's work, there is no telling. «Nothing to
    change» would be a guess, so the request is sent."""

    def test_a_video_shown_as_unlisted_is_hidden_again_on_request(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
        first = c.set_visibility('longvideo01', 'private')
        fake.db['longvideo01']['status']['privacyStatus'] = 'unlisted'
        out = c.set_visibility('longvideo01', 'private')
        self.assertEqual((out['changed'], out['snapshot_id'], fake.db['longvideo01']['status']['privacyStatus']),
                         (True, None, 'private'))
        self.assertIn('once more', out['note'])
        self.assertEqual([s.id for s in c.store.list_snapshots(CH)], [first['snapshot_id']])
        self.assertFalse(c.set_visibility('longvideo01', 'private')['changed'])

    def test_a_schedule_is_cancelled_again_on_request(self) -> None:
        planned = video('longvideo01', 'PT1H30M', 'private')
        planned['status']['publishAt'] = '2027-01-01T10:00:00Z'
        c, fake = make_client([planned])
        c.set_visibility('longvideo01', 'unlisted')
        fake.db['longvideo01'] = copy.deepcopy(planned)
        self.assertTrue(c.set_visibility('longvideo01', 'unlisted')['changed'])
        self.assertNotIn('publishAt', fake.db['longvideo01']['status'])

    def test_the_same_text_is_sent_again(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
        old = copy.deepcopy(fake.db['longvideo01'])
        first = c.update_metadata('longvideo01', {'title': 'New'})
        fake.db['longvideo01'] = copy.deepcopy(old)
        out = c.update_metadata('longvideo01', {'title': 'New'})
        self.assertEqual((out['changed'], out['snapshot_id'], fake.db['longvideo01']['snippet']['title']), (True, None, 'New'))
        self.assertEqual([s.id for s in c.store.list_snapshots(CH)], [first['snapshot_id']])
        self.assertEqual(c.update_metadata('longvideo01', {'title': 'New'}), {'changed': False, 'video_id': 'longvideo01'})

    def test_only_the_text_of_this_request_is_sent_again(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted', tags=['a'])])
        old = copy.deepcopy(fake.db['longvideo01'])
        c.update_metadata('longvideo01', {'title': 'New'})
        fake.db['longvideo01'] = copy.deepcopy(old)
        for nothing_new in ({}, {'title': None}, {'tags': ['a']}):
            with self.subTest(nothing_new):
                self.assertFalse(c.update_metadata('longvideo01', nothing_new)['changed'])
                self.assertEqual(fake.db['longvideo01'], old)

    def test_rollback_is_sent_again(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'private')])
        text = c.update_metadata('longvideo01', {'title': 'New'})['snapshot_id']
        visibility = c.set_visibility('longvideo01', 'unlisted')['snapshot_id']
        edited = copy.deepcopy(fake.db['longvideo01'])
        for _ in range(2):
            fake.db['longvideo01'] = copy.deepcopy(edited)
            c.rollback(text)
            c.rollback(visibility)
            now = fake.db['longvideo01']
            self.assertEqual((now['snippet']['title'], now['status']['privacyStatus']), ('Video longvideo01', 'private'))
        for snapshot in (text, visibility):
            self.assertFalse(c.rollback(snapshot)['changed'])


class NoClearAnswer(unittest.TestCase):
    """The connection broke: the change may be saved or not. YouTube may then show a version of two changes ago that looks
    like the wanted one, so what it shows proves nothing."""

    def test_a_video_is_hidden_again_although_youtube_shows_it_as_private(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'private')])
        oldest = copy.deepcopy(fake.db['longvideo01'])
        c.set_visibility('longvideo01', 'unlisted')
        with failing(TimeoutError('timed out')), self.assertRaisesRegex(NoAnswer, 'may have been done'):
            c.set_visibility('longvideo01', 'private')
        fake.stale, fake.before['longvideo01'] = True, copy.deepcopy(oldest)
        self.assertEqual(c.video_details('longvideo01', fresh=True)['own_write_not_visible_yet'], ['status'])
        out = c.set_visibility('longvideo01', 'private')
        self.assertEqual((out['changed'], fake.db['longvideo01']['status']['privacyStatus']), (True, 'private'))
        fake.before['longvideo01'] = copy.deepcopy(oldest)
        self.assertFalse(c.set_visibility('longvideo01', 'private')['changed'])
        self.assertNotIn('own_write_not_visible_yet', c.video_details('longvideo01', fresh=True))

    def test_a_text_is_sent_again_although_youtube_shows_it(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'private', title='Old')])
        oldest = copy.deepcopy(fake.db['longvideo01'])
        c.update_metadata('longvideo01', {'title': 'New'})
        with failing(ConnectionResetError()), self.assertRaises(NoAnswer):
            c.update_metadata('longvideo01', {'title': 'Old'})
        fake.stale, fake.before['longvideo01'] = True, copy.deepcopy(oldest)
        self.assertFalse(c.update_metadata('longvideo01', {})['changed'])
        self.assertEqual(fake.db['longvideo01']['snippet']['title'], 'New')
        out = c.update_metadata('longvideo01', {'title': 'Old'})
        self.assertEqual((out['changed'], fake.db['longvideo01']['snippet']['title']), (True, 'Old'))
        self.assertEqual(out['earlier_edit_sent_again'], {'title': {'from': 'New', 'to': 'Old'}})
        fake.before['longvideo01'] = copy.deepcopy(oldest)
        self.assertFalse(c.update_metadata('longvideo01', {'title': 'Old'})['changed'])

    def test_a_saved_change_without_an_answer_is_not_undone_by_the_next_edit(self) -> None:
        for error in (TimeoutError('timed out'), http_error(503), httplib2.ServerNotFoundError('no network'),
                      IncompleteRead(b'')):
            with self.subTest(type(error).__name__):
                c, fake = make_client([video('longvideo01', 'PT1H30M', 'private')])
                fake.stale = True
                with failing(error, saved=True), self.assertRaises(NoAnswer):
                    c.update_metadata('longvideo01', {'title': 'New'})
                self.assertEqual(c.video_details('longvideo01', fresh=True)['own_write_not_visible_yet'], ['snippet'])
                c.update_metadata('longvideo01', {'description': 'Also new.'})
                sn = fake.db['longvideo01']['snippet']
                self.assertEqual((sn['title'], sn['description']), ('New', 'Also new.'))

    def test_a_refused_change_is_forgotten(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'private')])
        with failing(http_error(400)), self.assertRaisesRegex(ApiError, 'sorry') as caught:
            c.update_metadata('longvideo01', {'title': 'Refused'})
        self.assertNotIsInstance(caught.exception, NoAnswer)
        c.update_metadata('longvideo01', {'description': 'New.'})
        self.assertEqual(fake.db['longvideo01']['snippet']['title'], 'Video longvideo01')

    def test_a_field_that_only_looks_right_is_sent_again(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'private', title='Old', description='d0')])
        oldest = copy.deepcopy(fake.db['longvideo01'])
        c.update_metadata('longvideo01', {'title': 'New', 'description': 'd1'})
        with failing(ConnectionResetError()), self.assertRaises(NoAnswer):
            c.update_metadata('longvideo01', {'title': 'Old'})
        fake.stale, fake.before['longvideo01'] = True, oldest
        self.assertTrue(c.update_metadata('longvideo01', {'title': 'Old'})['changed'])
        sn = fake.db['longvideo01']['snippet']
        self.assertEqual((sn['title'], sn['description']), ('Old', 'd1'))

    def test_an_edit_that_goes_along_with_the_next_one_is_named(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'private', title='Old', tags=['a'])])
        with failing(TimeoutError('timed out')), self.assertRaises(NoAnswer):
            c.update_metadata('longvideo01', {'title': 'Lost'})
        for dry_run in (True, False):
            out = c.update_metadata('longvideo01', {'tags': ['b']}, dry_run=dry_run)
            self.assertEqual((out['diff'], out['earlier_edit_sent_again']),
                             ({'tags': {'from': ['a'], 'to': ['b']}}, {'title': {'from': 'Old', 'to': 'Lost'}}))
        self.assertEqual(fake.db['longvideo01']['snippet']['title'], 'Lost')
        c.rollback(out['snapshot_id'])
        sn = fake.db['longvideo01']['snippet']
        self.assertEqual((sn['title'], sn['tags']), ('Lost', ['a']))

    def test_an_edit_that_youtube_shows_already_is_not_named(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'private', title='Old', description='d0')])
        c.update_metadata('longvideo01', {'title': 'New'})
        shown = copy.deepcopy(fake.db['longvideo01'])
        c.update_metadata('longvideo01', {'description': 'd1'})
        fake.stale, fake.before['longvideo01'] = True, shown
        self.assertEqual(c.update_metadata('longvideo01', {'tags': ['z']})['earlier_edit_sent_again'],
                         {'description': {'from': 'd0', 'to': 'd1'}})

    def test_an_answer_says_that_youtube_shows_something_else_than_our_last_edit(self) -> None:
        c, _ = make_client([video('longvideo01', 'PT1H30M', 'public', title='Old')])
        with failing(TimeoutError('timed out')):
            for lost in (lambda: c.update_metadata('longvideo01', {'title': 'Lost'}), lambda: c.set_visibility('longvideo01', 'private')):
                with self.assertRaises(NoAnswer):
                    lost()
        for dry_run in (True, False):
            self.assertEqual(c.update_metadata('longvideo01', {'title': 'New'}, dry_run=dry_run)['diff'],
                             {'title': {'from': 'Lost', 'to': 'New', 'youtube_shows': 'Old'}})
            out = c.set_visibility('longvideo01', 'unlisted', dry_run=dry_run)
            self.assertEqual((out['from'], out['to'], out['youtube_shows']), ('private', 'unlisted', 'public'))
        self.assertEqual(c.update_metadata('longvideo01', {'title': 'Newer'})['diff'], {'title': {'from': 'New', 'to': 'Newer'}})
        self.assertNotIn('youtube_shows', c.set_visibility('longvideo01', 'private'))

    def test_a_schedule_that_may_still_stand_is_reported(self) -> None:
        planned = video('longvideo01', 'PT1H30M', 'private')
        planned['status']['publishAt'] = '2027-01-01T10:00:00Z'
        c, fake = make_client([planned])
        with failing(TimeoutError('timed out')), self.assertRaises(NoAnswer):
            c.set_visibility('longvideo01', 'private')
        self.assertEqual(c.set_visibility('longvideo01', 'private', dry_run=True)['schedule_cleared'], '2027-01-01T10:00:00Z')
        self.assertEqual(c.set_visibility('longvideo01', 'private')['schedule_cleared'], '2027-01-01T10:00:00Z')
        self.assertNotIn('publishAt', fake.db['longvideo01']['status'])

    def test_only_what_can_be_repeated_is_retried(self) -> None:
        tries: dict[str, int] = {}
        execute = fakes.Req.execute

        def counted(req: fakes.Req, num_retries: int = 0) -> Any:
            tries[req.name] = num_retries
            return execute(req, num_retries)
        own = {'id': 'PLown', 'snippet': {'title': 'Own', 'channelId': CH}, 'status': {'privacyStatus': 'unlisted'}}
        c, _ = make_client([video('longvideo01', 'PT1H30M', 'private')], playlists=[own])
        subtitles = Path(fakes.tmpdir('subtitles-')) / 'en.srt'
        subtitles.write_text('1\n00:00:00,000 --> 00:00:01,000\nHi\n')
        with mock.patch.object(fakes.Req, 'execute', counted):
            c.set_visibility('longvideo01', 'unlisted')
            c.create_playlist('Mine')
            c.add_to_playlist('longvideo01', 'PLown')
            c.upload_caption('longvideo01', str(subtitles), 'en')
        self.assertEqual({k: v for k, v in tries.items() if not k.endswith('.list')},
                         {'videos.update': 2, 'playlists.insert': 0, 'playlistItems.insert': 0, 'captions.insert': 0})
        self.assertEqual(tries['videos.list'], 2)

    def test_after_a_lost_answer_a_look_is_a_new_look(self) -> None:
        own = {'id': 'PLown', 'snippet': {'title': 'Own', 'channelId': CH}, 'status': {'privacyStatus': 'unlisted'}}
        folder = Path(fakes.tmpdir('files-'))
        (folder / 'en.srt').write_text('1\n00:00:00,000 --> 00:00:01,000\nHi\n')
        (folder / 'cover.png').write_bytes(b'\x89PNG\r\n\x1a\n')
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'private')], playlists=[own])
        for method, change, look, read in (
                ('playlists.insert', lambda: c.create_playlist('Mine'), c.list_playlists, 'playlists.list'),
                ('playlistItems.insert', lambda: c.add_to_playlist('longvideo01', 'PLown'), c.list_playlists, 'playlists.list'),
                ('captions.insert', lambda: c.upload_caption('longvideo01', str(folder / 'en.srt'), 'en'),
                 lambda: c.list_captions('longvideo01'), 'captions.list'),
                ('thumbnails.set', lambda: c.upload_thumbnail('longvideo01', str(folder / 'cover.png')),
                 lambda: c.get_video('longvideo01'), 'videos.list')):
            with self.subTest(method):
                look()
                with failing(TimeoutError('timed out'), method=method), self.assertRaisesRegex(NoAnswer, 'look before'):
                    change()
                asked = fake.calls.count(read)
                look()
                self.assertEqual(fake.calls.count(read), asked + 1)

    def test_a_read_without_an_answer_promises_nothing(self) -> None:
        c, _ = make_client([video('longvideo01', 'PT1H30M', 'private')])
        with failing(TimeoutError('timed out'), method='videos.list'), self.assertRaises(NoAnswer) as caught:
            c.get_video('longvideo01')
        self.assertEqual(str(caught.exception), 'no answer from YouTube (TimeoutError: timed out)')


class ParallelCalls(unittest.TestCase):
    def test_two_edits_sent_at_once_are_both_kept(self) -> None:
        c, fake = make_client([video('longvideo01', 'PT1H30M', 'unlisted')])
        server.init(c.cfg, c)
        execute, busy, overlaps = fakes.Req.execute, [], []

        def slow(req: fakes.Req, num_retries: int = 0) -> object:
            overlaps.extend(busy)
            busy.append(req.name)
            time.sleep(0.02)
            busy.pop()
            return execute(req, num_retries)

        async def both() -> list[object]:
            async with Client(server.mcp) as client:
                return await asyncio.gather(*(client.call_tool('update_video_metadata', {'video_id': 'longvideo01'} | change)
                                              for change in ({'title': 'New title'}, {'tags': ['new']})))
        with mock.patch.object(fakes.Req, 'execute', slow):
            self.assertFalse(any(r.is_error for r in asyncio.run(both())))
        sn = fake.db['longvideo01']['snippet']
        self.assertEqual((sn['title'], sn['tags']), ('New title', ['new']))
        self.assertEqual(overlaps, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
