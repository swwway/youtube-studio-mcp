"""Editing times to the millisecond, and the plans that are made of them."""
from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from fakes import call_tool, make_client, video, yes

from youtube_studio_mcp import server
from youtube_studio_mcp.core.timing import after_cuts, fmt_ms, merge_spans, parse_ms

DESCRIPTION = 'About\n\n0:00 A\n5:00 B\n10:00 C\n15:00 D'


async def studio(go):
    return await go(None)


class Times(unittest.TestCase):
    def test_there_and_back(self) -> None:
        for text, ms in (('0:05', 5000), ('0:20.280', 20280), ('1:02:03.4', 3723400), ('12:00,05', 720050)):
            self.assertEqual(parse_ms(text), ms)
            self.assertEqual(parse_ms(fmt_ms(ms)), ms)
        self.assertEqual(fmt_ms(59999.6), '0:01:00.000')
        for bad in ('5', '0:75', '0:05.1234', '1:75:00', '-0:05', ''):
            with self.subTest(bad), self.assertRaises(ValueError):
                parse_ms(bad)

    def test_spans(self) -> None:
        self.assertEqual(merge_spans([(5, 9), (1, 3), (3, 4), (8, 12)]), [(1, 4), (5, 12)])
        self.assertEqual([after_cuts(x, [(10, 20), (30, 35)]) for x in (5, 15, 20, 40)], [5, 10, 10, 25])


class CutPlans(unittest.TestCase):
    def setUp(self) -> None:
        self.video = video('episodevid1', 'PT20M', 'unlisted')
        self.video['snippet']['description'] = DESCRIPTION
        self.client, self.fake = make_client([self.video])
        server.init(self.client.cfg, self.client)

    def plan(self, *cuts):
        return call_tool('studio_trim_or_cut_plan', {'video_id': 'episodevid1', 'cuts': [{'start': a, 'end': b} for a, b in cuts]}).structured_content

    def apply(self, plan) -> dict:
        self.client.store.mark_rehearsed(plan['preview_token'])

        async def run_cuts(*args):
            return {'saved': True}
        with patch.object(server, '_studio', studio), patch.object(server, 'run_cuts', run_cuts):
            return call_tool('studio_apply_editor_changes', {'preview_token': plan['preview_token'], 'mode': 'apply', 'confirm': True},
                             elicitation_callback=yes).structured_content

    def test_milliseconds_reach_the_plan(self) -> None:
        plan = self.plan(('5:10.250', '7:00.750'))
        self.assertEqual((plan['cuts'][0]['start_ms'], plan['cuts'][0]['end_ms'], plan['result_duration']), (310250, 420750, '0:18:09.500'))

    def test_a_second_cut_counts_from_the_moved_chapters(self) -> None:
        """YouTube does not move the description: until it is rewritten it holds the times from before the first cut."""
        self.apply(self.plan(('1:00', '3:00')))
        self.fake.db['episodevid1']['contentDetails']['duration'] = 'PT18M'
        second = self.plan(('4:00', '5:00'))
        self.assertEqual([c['start'] for c in second['chapters_after_cut']], ['0:00:00', '0:03:00', '0:07:00', '0:12:00'])
        self.assertIn('counted from the moved ones', second['warnings'][0])

    def test_a_cut_that_was_not_applied_changes_nothing(self) -> None:
        self.apply(self.plan(('1:00', '3:00')))
        second = self.plan(('6:00', '7:00'))
        self.assertEqual([c['start'] for c in second['chapters_after_cut']], ['0:00:00', '0:05:00', '0:09:00', '0:14:00'])
        self.assertNotIn('warnings', second)

    def test_chapters_that_break_the_rules_are_not_offered(self) -> None:
        good, bad = self.apply(self.plan(('6:00', '7:00'))), self.apply(self.plan(('4:00', '16:00')))
        self.assertIn('chapters_after_cut', good)
        self.assertNotIn('chapters_after_cut', bad)
        self.assertIn('chapters_problem', bad)

    def test_a_misspelled_field_is_an_error(self) -> None:
        """«to» instead of «end» used to be dropped, and the blur ran to the end of the video."""
        area = {'x': 1, 'y': 1, 'w': 5, 'h': 5, 'start': '0:10'}
        for tool, args in (('studio_blur_plan', {'blurs': [area | {'to': '0:20'}]}),
                           ('studio_trim_or_cut_plan', {'cuts': [{'start': '0:10', 'end': '0:20', 'finish': '0:30'}]})):
            with self.subTest(tool):
                self.assertTrue(call_tool(tool, {'video_id': 'episodevid1'} | args).is_error)
        self.assertFalse(call_tool('studio_blur_plan', {'video_id': 'episodevid1', 'blurs': [area]}).is_error)


class Upload(unittest.TestCase):
    def test_the_video_id_survives_a_failed_check(self) -> None:
        client, _ = make_client([])
        server.init(client.cfg, client)

        async def uploaded(*args):
            return {'video_id': 'newvideoid1', 'state': 'saved'}

        def broken(*args, **kwargs):
            raise server.ApiError('503')
        with patch.object(server, '_studio', studio), patch.object(server, 'run_upload', uploaded), \
                patch.object(server, 'upload_problems', lambda *a: []), patch.object(client, 'video_details', broken), \
                tempfile.NamedTemporaryFile(suffix='.mp4') as clip:
            out = call_tool('studio_upload_video', {'file_path': clip.name, 'title': 'A clip'})
        self.assertFalse(out.is_error, out.content)
        self.assertEqual((out.structured_content['video_id'], out.structured_content['verified_by_api']), ('newvideoid1', None))
        self.assertIn('do not upload again', out.structured_content['warning'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
