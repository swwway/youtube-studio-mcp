"""YouTube Help rules and chapter recount after a cut."""
from __future__ import annotations

import asyncio
import unittest

from fakes import make_client, video

from youtube_studio_mcp.core.seo import audit, extract_chapters, replace_chapters, shift_chapters, validate_chapters
from youtube_studio_mcp.core.studio_rules import card_target_problem, editor_checks
from youtube_studio_mcp.studio_browser.session import parse_features


class ShiftChapters(unittest.TestCase):
    def test_chapters_after_a_middle_cut_move_back(self) -> None:
        ch = [(0, 'A'), (600, 'B'), (1300, 'C'), (2000, 'D')]
        new, dropped = shift_chapters(ch, [(1200, 1380)], 4000)
        self.assertEqual(new, [(0, 'A'), (600, 'B'), (1200, 'C'), (1820, 'D')])
        self.assertEqual(dropped, [])
        self.assertEqual(validate_chapters(new, 4000 - 180), [])

    def test_chapter_cut_away_is_dropped(self) -> None:
        new, dropped = shift_chapters([(0, 'A'), (1210, 'B'), (1300, 'C'), (2000, 'D')], [(1200, 1380)], 4000)
        self.assertEqual(new, [(0, 'A'), (1200, 'C'), (1820, 'D')])
        self.assertEqual(dropped, ['B'])

    def test_trimmed_start_keeps_zero(self) -> None:
        new, dropped = shift_chapters([(0, 'Intro'), (85, 'Topic'), (600, 'X'), (900, 'Y')], [(0, 80)], 1200)
        self.assertEqual(new, [(0, 'Topic'), (520, 'X'), (820, 'Y')])
        self.assertEqual(dropped, ['Intro'])

    def test_trimmed_end_drops_the_last(self) -> None:
        new, dropped = shift_chapters([(0, 'A'), (300, 'B'), (600, 'C'), (995, 'D')], [(990, 1000)], 1000)
        self.assertEqual(new, [(0, 'A'), (300, 'B'), (600, 'C')])
        self.assertEqual(dropped, ['D'])

    def test_two_cuts(self) -> None:
        new, _ = shift_chapters([(0, 'A'), (100, 'B'), (500, 'C'), (900, 'D')], [(50, 70), (400, 450)], 1000)
        self.assertEqual(new, [(0, 'A'), (80, 'B'), (430, 'C'), (830, 'D')])


class FindChapters(unittest.TestCase):
    LIST = '0:00 Intro\n1:30 Topic\n15:00 End'

    def test_a_time_in_the_text_is_not_a_chapter(self) -> None:
        for text in (f'19:00 the stream starts\n\n{self.LIST}', f'{self.LIST}\n\n19:00 the stream starts', f'{self.LIST}\nLinks:\n20:00 on Fridays'):
            with self.subTest(text):
                self.assertEqual([s for s, _ in extract_chapters(text)], [0, 90, 900])
        kept = replace_chapters(f'{self.LIST}\n\n19:00 the stream starts', [(0, 'New')], 1000)
        self.assertIn('19:00 the stream starts', kept)
        self.assertNotIn('Topic', kept)

    def test_lists_that_break_a_rule_are_still_lists(self) -> None:
        self.assertEqual(len(extract_chapters('0:05 A\n1:00 B\n2:00 C')), 3)
        self.assertEqual(len(extract_chapters('0:00 A\n\n1:00 B\n\n2:00 C')), 3)
        self.assertEqual(extract_chapters('4:99 is not a time\n0:00 A\n1:00 B\n2:00 C'), [(0, 'A'), (60, 'B'), (120, 'C')])


class EditorChecks(unittest.TestCase):
    def test_limits(self) -> None:
        self.assertIn('6 hours', editor_checks(video('x', 'PT6H1M'), 'cuts')[0][0])
        self.assertEqual(editor_checks(video('x', 'PT1H30M'), 'cuts'), ([], []))
        busy = video('x', 'PT1H30M')
        busy['statistics']['viewCount'] = '150000'
        self.assertEqual(len(editor_checks(busy, 'cuts')[1]), 1)
        self.assertIn('25 s', editor_checks(video('x', 'PT20S'), 'end_screen')[0][0])
        kids = video('x', 'PT10M')
        kids['status']['madeForKids'] = True
        self.assertTrue(editor_checks(kids, 'card')[0] and editor_checks(kids, 'end_screen')[0])

    def test_card_target_must_be_public(self) -> None:
        self.assertIn('public', card_target_problem(video('x', 'PT10M', 'unlisted')))
        self.assertIsNone(card_target_problem(video('x', 'PT10M', 'public')))


class LanguageAudit(unittest.TestCase):
    def test_cyrillic_video_with_portuguese_language(self) -> None:
        v = video('x', 'PT1H', title='Вопросы недели 3 — разбор рецептов',
                  description='Готовим вместе: что получается сразу, где ошибаются. ' * 5,
                  defaultLanguage='pt-PT', defaultAudioLanguage='en-US')
        codes = {f['code'] for f in audit(v)['findings']}
        self.assertTrue({'language_mismatch', 'audio_language_mismatch'} <= codes)
        v['snippet'] |= {'defaultLanguage': 'ru', 'defaultAudioLanguage': 'ru'}
        self.assertFalse({'language_mismatch', 'audio_language_mismatch'} & {f['code'] for f in audit(v)['findings']})

    def test_latin_video_is_not_flagged(self) -> None:
        v = video('x', 'PT10M', title='Weekly questions about recipes', defaultLanguage='pt-PT')
        self.assertNotIn('language_mismatch', {f['code'] for f in audit(v)['findings']})


class FeatureEligibility(unittest.TestCase):
    PAGE = ('Функции\n1. Первый уровень\nописание\nВключены\n2. Второй уровень\nописание\nВключены\n'
            '3. Третий уровень\nописание\nМожно включить\nЗакрыть')

    def test_level_3_gates_chapters(self) -> None:
        r = parse_features(self.PAGE)
        self.assertEqual(r['levels'][3]['status'], 'Можно включить')
        self.assertIs(r['chapters_available'], False)
        self.assertIs(parse_features(self.PAGE.replace('Можно включить', 'Включены'))['chapters_available'], True)
        self.assertIsNone(parse_features('Studio changed its layout')['chapters_available'])


class PlanToolsThroughMCP(unittest.TestCase):
    def call(self, videos: list, name: str, args: dict):
        from youtube_studio_mcp import server as mcp_server
        from mcp import Client
        c, _ = make_client(videos)
        mcp_server.init(c.cfg, c)

        async def run():
            async with Client(mcp_server.mcp) as cl:
                return await cl.call_tool(name, args)
        return asyncio.run(run())

    def test_only_the_heading_above_the_timestamps_is_replaced(self) -> None:
        old = 'Lead.\n\nParts\n\n0:00 a\n5:00 b\n\nParts\nof the series.\n\nChapters:\nare below.'
        self.assertEqual(replace_chapters(old, [(0, 'new')], 60, 'Parts'),
                         'Lead.\n\nParts\n0:00 new\n\nParts\nof the series.\n\nChapters:\nare below.')

    def test_cut_plan_recounts_chapters(self) -> None:
        desc = 'Intro paragraph.\n\nChapters:\n0:00 Начало\n10:00 Тема\n22:00 Вторая тема\n1:00:00 Итог'
        r = self.call([video('episodevid1', 'PT1H6M40S', 'unlisted', description=desc)], 'studio_trim_or_cut_plan',
                      {'video_id': 'episodevid1', 'cuts': [{'start': '20:00', 'end': '23:00'}]})
        sc = r.structured_content
        self.assertEqual([c['start'] for c in sc['chapters_after_cut']], ['0:00:00', '0:10:00', '0:20:00', '0:57:00'])
        self.assertEqual(sc['chapters_after_cut_problems'], [])
        self.assertIn('preview_token', sc)

    def test_card_to_unlisted_video_is_refused(self) -> None:
        r = self.call([video('episodevid1', 'PT1H', 'unlisted'), video('episodevid2', 'PT1H', 'unlisted')],
                      'studio_set_end_screen_or_cards',
                      {'video_id': 'episodevid1', 'kind': 'card', 'card_video_id': 'episodevid2', 'card_at': '0:10:00'})
        self.assertTrue(r.is_error)
        self.assertIn('public', str(r.content))


if __name__ == '__main__':
    unittest.main(verbosity=2)
