"""Studio layer without a browser: a fake page that behaves like the live Studio
(start typed past the current end is reset; fields may refuse a value).
Proves the safety logic: verify every field, stop before Save on any drift, rehearse never saves."""
from __future__ import annotations

import asyncio
import math
import re
import unittest
from unittest.mock import patch

from fakes import CH, OTHER, FakeTime  # noqa: F401  (puts src on sys.path)

from youtube_studio_mcp.studio_browser import editor, find, preview
from youtube_studio_mcp.studio_browser.editor import aria_seconds, plan_cuts
from youtube_studio_mcp.studio_browser.preview import studio_label
from youtube_studio_mcp.studio_browser.session import SAVE_LIKE, StudioError, StudioSession, readiness


class Field:
    def __init__(self, label: int):
        self.label = label


class Loc:
    def __init__(self, page: 'Page', sel: str, idx: int | None = None):
        self.page, self.sel, self.idx = page, sel, idx

    @property
    def first(self) -> 'Loc':
        return Loc(self.page, self.sel, 0)

    @property
    def last(self) -> 'Loc':
        return Loc(self.page, self.sel, -1)

    def nth(self, i: int) -> 'Loc':
        return Loc(self.page, self.sel, i)

    def filter(self, **kw) -> 'Loc':
        return self

    def locator(self, sel: str) -> 'Loc':
        return Loc(self.page, sel)

    def _field(self) -> Field:
        return self.page.cut_fields[self.idx or 0]

    async def wait_for(self, state: str = 'visible', **kw) -> None:
        if self.sel == editor.SEL['cut_inputs'] and len(self.page.cut_fields) < 2:
            raise TimeoutError(self.sel)
        if self.sel == editor.SEL['len_dialog_apply'] and self.page.dialog_open != (state == 'visible'):
            raise TimeoutError(f'{self.sel} {state}')

    async def count(self) -> int:
        if self.sel == editor.SEL['trim'] and self.page.editor == 'missing':
            return 0
        if self.sel == editor.SEL['open_dialog']:
            return int(self.page.dialog_open)
        return 0 if '#confirm-button' in self.sel else 1

    async def get_attribute(self, name: str) -> str | None:
        if self.sel == editor.SEL['cut_inputs'] and name == 'aria-label':
            return self.page.time.aria(self._field().label)
        if self.sel == preview.PLAYHEAD:
            return self.page.time.aria(self.page.time.label)
        if self.sel == editor.SEL['len_dialog_box'] and name == 'aria-checked':
            return str(self.page.ticked).lower()
        return None

    async def evaluate(self, js: str) -> bool:
        if self.sel == editor.SEL['len_dialog_apply']:
            return not self.page.ticked  # disabled until the box is ticked
        if any(self.sel == editor.SEL[x] for x in self.page.locked) or self.sel == editor.SEL['trim'] and self.page.processing:
            return True
        if self.sel == editor.SEL['save']:
            return self.page.processing or self.page.confirmed  # no pending edit after confirming: Save goes grey
        return False  # entry buttons enabled

    async def hover(self, **kw) -> None:
        self.page.hovered = True

    async def inner_text(self, **kw) -> str:
        if self.sel == editor.SEL['tooltip']:
            if not (self.page.hovered and self.page.tooltip):
                raise TimeoutError(self.sel)
            return self.page.tooltip
        if self.sel == editor.SEL['trim_panel']:
            return 'Новый фрагмент\n' + '\n'.join(f'Фрагмент {i + 1}' for i in range(self.page.fragments))
        return ''


class Keyboard:
    async def press(self, k: str) -> None:
        pass

    async def type(self, t: str, delay: int = 0) -> None:
        pass


class Page:
    def __init__(self, start_reset: bool = True, refuse: int | None = None, editor: str = 'ok', save_dialog: str = 'live',
                 real_end: int | None = None, duration: float = 4000, time: FakeTime | None = None):
        self.start_reset, self.refuse = start_reset, refuse
        self.time = time or FakeTime(25, duration * 1000)
        self.typed: list[str] = []
        self.editor = editor  # ok | slow (appears right after the wait times out) | missing
        # live: the length dialog | no_tick | stuck (stays open) | quiet (closes, no processing sign) | none
        self.save_dialog, self.real_end = save_dialog, real_end
        self.dialog_open = self.ticked = self.confirmed = self.cancelled = self.processing = False
        self.cut_fields: list[Field] = []
        self.fragments = 0
        self.keyboard = Keyboard()
        self.locked: tuple[str, ...] = ()  # tools that Studio shows in grey, with this tooltip
        self.tooltip, self.hovered = '', False

    def locator(self, sel: str) -> Loc:
        return Loc(self, sel)

    async def wait_for_selector(self, sel: str, **kw) -> None:
        if sel == editor.SEL['trim'] and self.editor != 'ok':
            raise TimeoutError(sel)

    async def screenshot(self, **kw) -> None:
        pass

    async def wait_for_timeout(self, ms: int) -> None:
        pass

    async def set_viewport_size(self, size: dict) -> None:
        pass

    async def evaluate(self, js: str, *args) -> object:
        return self.time.evaluate(js, *args)

    async def inner_text(self, sel: str) -> str:
        if sel != 'body':
            return ''
        return ('Обработка изменений может занять от нескольких минут' if self.dialog_open else '') + \
            ('Изменения обрабатываются' if self.processing else '')


class Session:
    """Stands in for StudioSession; type_text emulates Studio's timestamp field."""

    def __init__(self, page: Page):
        self.page, self.log, self.saved = page, [], False

    def note(self, m: str) -> None:
        self.log.append(m)

    async def goto(self, url: str) -> None:
        self.note(f'goto {url}')

    async def click(self, target, what: str, *, allow_save: bool = False, content: bool = False) -> None:
        sel = target if isinstance(target, str) else getattr(target, 'sel', '')
        if allow_save:
            self.saved = True
        if sel == editor.SEL['new_cut']:
            self.page.cut_fields = [Field(0), Field(min(400 * self.page.time.fps, self.page.time.last))]
        if sel == editor.SEL['approve_cut']:
            self.page.fragments += 1
        p = self.page
        if sel == editor.SEL['save'] and p.save_dialog != 'none':
            p.dialog_open = True
        if sel == editor.SEL['len_dialog_box']:
            p.ticked = p.save_dialog != 'no_tick'
        if sel == editor.SEL['len_dialog_apply'] and p.ticked:
            p.confirmed, p.dialog_open, p.processing = True, p.save_dialog == 'stuck', p.save_dialog != 'quiet'
        if sel == editor.SEL['len_dialog_cancel']:
            p.dialog_open, p.cancelled = False, True
        self.note(f'click {what}')

    async def type_text(self, loc: Loc, text: str, what: str) -> None:
        self.page.typed.append(text)
        p, label = self.page, self.page.time.parse(text)
        if loc.sel == preview.PLAYHEAD:
            p.time.type(text)
            return
        if label is None or (p.refuse is not None and label == p.refuse * p.time.fps):
            return  # Studio ignored the value
        f = loc._field()
        if loc.idx == 0 and p.start_reset and label >= p.cut_fields[1].label:
            f.label = 0  # Studio's quirk: start past the current end is reset
            return
        f.label = min(label, p.real_end) if p.real_end else label

    async def screenshot(self, tag: str) -> str:
        return f'/tmp/{tag}.png'


def run(coro):
    return asyncio.run(coro)


def cut(s: Session, duration: int = 4000, mode: str = 'rehearse', **plan) -> dict:
    return run(editor.run_cuts(s, 'examplevid1', plan_cuts(duration, **plan)['cuts'], mode, duration))


LONG_CUT = {'cuts': [{'start': '20:00', 'end': '23:00'}]}


class StudioLogic(unittest.TestCase):
    def test_time_formats(self) -> None:
        self.assertEqual(studio_label(4000, 7), '1:06:40:07')
        self.assertEqual(aria_seconds(' 1 часов 6 минут 40 секунд 0 кадров'), 4000)
        self.assertEqual(aria_seconds('Время начала показа: 0 hours 10 minutes 0 seconds 0 frames'), 600)
        self.assertIsNone(aria_seconds(None))
        self.assertEqual(studio_label(1830, parts=3), '30:30:00')
        self.assertEqual(studio_label(65, 24, parts=3), '1:05:24')
        self.assertEqual(studio_label(5, 7, parts=2), '05:07')
        self.assertEqual(preview.aria_time('Текущая временная метка 5 секунд 7 кадров'), (5, 7))
        self.assertEqual([preview.label_parts(x) for x in ('0 hours 0 minutes 3 seconds', '3 минуты 0 секунд 1 кадр', '0 секунд 0 кадров', None)], [4, 3, 2, 4])
        self.assertEqual(aria_seconds(' 30 минут 30 секунд 0 кадров'), 1830)
        self.assertEqual(preview.aria_time('Текущая временная метка 1 час 0 минут 3 секунды 24 кадра'), (3603, 24))

    def test_video_under_an_hour_gets_minutes_format(self) -> None:
        s = Session(Page(duration=2400))
        out = cut(s, 2400, trim_start='0:45', cuts=[{'start': '30:20', 'end': '30:30'}])
        self.assertFalse(out['saved'])
        self.assertEqual(s.page.fragments, 2)
        self.assertIn('30:30:00', s.page.typed)
        self.assertTrue(all(t.count(':') == 2 for t in s.page.typed))
        long_s = Session(Page())
        cut(long_s, cuts=[{'start': '30:20', 'end': '30:30'}])
        self.assertIn('0:30:30:00', long_s.page.typed)

    def test_frame_rate_comes_from_the_field(self) -> None:
        for fps in (24, 25, 30, 48, 50, 60, 15):
            for length in (75_000, 1_200_000, 4_000_000):
                with self.subTest(fps=fps, length=length):
                    clock = run(preview.read_clock(Session(Page(time=FakeTime(fps, length)))))
                    self.assertEqual((clock.fps, round(clock.frame_ms, 3)), (fps, round(1000 / fps, 3)))
        self.assertAlmostEqual(run(preview.read_clock(Session(Page(time=FakeTime(30, rate=30000 / 1001))))).frame_ms, 1001 / 30, 3)

    def test_the_planned_frames_go_and_no_other(self) -> None:
        """Studio removes the frames with T(start) <= time < T(end): read from saved videos at 25 and 30 fps."""
        for time in (FakeTime(25), FakeTime(30, shift=lambda k: 33 - k * 0.007), FakeTime(30, rate=30000 / 1001), FakeTime(60),
                     FakeTime(25, 4_000_000, shift=lambda k: 24 - k * 0.008), FakeTime(30, shift=lambda k: 30 + 6 * math.sin(k / 300))):
            for start, end in (('0:10', '0:20'), ('0:10.280', '0:15.520'), ('0:00', '0:07.013'), ('0:59.999', '1:00.140')):
                with self.subTest(fps=time.rate, start=start, end=end):
                    s, step = Session(Page(time=time)), 1000 / time.rate
                    out = cut(s, round(time.length_ms / 1000), cuts=[{'start': start, 'end': end}])
                    a, b = (time.moment(f.label) for f in s.page.cut_fields)
                    gone = [t for t in time.frames() if a - 0.01 <= t < b - 0.01]
                    want = [round(editor.parse_ms(x) / step) for x in (start, end)]
                    self.assertEqual([round(t / step) for t in gone], list(range(*want)))
                    self.assertEqual(out['cuts_exact'], [{'first_removed_frame': editor.fmt_ms(want[0] * step),
                                                          'first_kept_frame': editor.fmt_ms(want[1] * step)}])

    def test_video_of_another_length_stops_before_save(self) -> None:
        for real in (3000, 3995):
            s = Session(Page(duration=real))
            with self.subTest(real), self.assertRaisesRegex(StudioError, 'make a new plan'):
                cut(s, 4000, 'apply', cuts=[{'start': '10:00', 'end': '10:30'}])
            self.assertFalse(s.saved)

    def test_cut_shorter_than_a_frame_is_refused(self) -> None:
        with self.assertRaisesRegex(StudioError, 'shorter than one frame'):
            cut(Session(Page()), cuts=[{'start': '10:00.000', 'end': '10:00.010'}])

    def test_plan_cuts_merges_and_validates(self) -> None:
        p = plan_cuts(4000, trim_start='0:05', trim_end='1:06:00', cuts=[{'start': '10:00.250', 'end': '10:30'},
                                                                        {'start': '10:20', 'end': '11:00.5'}])
        self.assertEqual([(c['start_ms'], c['end_ms']) for c in p['cuts']], [(0, 5000), (600250, 660500), (3960000, 4000000)])
        self.assertEqual((p['removed'], p['result_duration']), ('0:01:45.250', '1:04:54.750'))
        for bad in ({'cuts': [{'start': '1:30:00', 'end': '1:31:00'}]}, {'trim_start': '0:05.1234'}, {'trim_start': '0:75'}):
            with self.subTest(bad), self.assertRaises(ValueError):
                plan_cuts(4000, **bad)
        with self.assertRaises(ValueError):
            plan_cuts(None, trim_start='0:05')
        with self.assertRaises(ValueError):
            plan_cuts(100, trim_start='1:40')

    def test_rehearse_cuts_handles_reset_and_never_saves(self) -> None:
        s = Session(Page(start_reset=True))
        out = cut(s, trim_start='0:05', cuts=[{'start': '10:00', 'end': '10:30'}])
        self.assertFalse(out['saved'])
        self.assertFalse(s.saved)
        self.assertEqual(s.page.fragments, 2)
        typed = [m for m in s.log if m.startswith('click')]
        self.assertIn('click approve cut #2', typed)

    def test_drift_stops_before_save_even_in_apply(self) -> None:
        s = Session(Page(refuse=630))
        with self.assertRaises(StudioError) as e:
            cut(s, mode='apply', cuts=[{'start': '10:00', 'end': '10:30'}])
        self.assertIn('stopped before save', str(e.exception))
        self.assertFalse(s.saved)

    def test_apply_saves_only_after_all_steps(self) -> None:
        s = Session(Page())
        out = cut(s, mode='apply', trim_start='0:05')
        self.assertTrue(s.saved and out['saved'])

    def test_locked_tools_without_the_length_dialog_prove_nothing(self) -> None:
        out = cut(Session(Page(save_dialog='none')), mode='apply', trim_start='0:05')
        self.assertIsNone(out['saved'])
        self.assertIn('compare the length', out['warning'])

    def test_length_dialog_is_ticked_and_confirmed(self) -> None:
        s = Session(Page())
        out = cut(s, mode='apply', **LONG_CUT)
        self.assertTrue(s.page.confirmed and not s.page.dialog_open)
        self.assertIs(out['saved'], True)
        self.assertIn('editor shows processing', out['saved_evidence'])
        self.assertLess(s.log.index('click tick «cannot be undone»'), s.log.index('click confirm changes'))

    def test_length_dialog_failures_never_claim_saved(self) -> None:
        s = Session(Page(save_dialog='no_tick'))
        with self.assertRaises(StudioError):
            cut(s, mode='apply', **LONG_CUT)
        self.assertTrue(s.page.cancelled and not s.page.confirmed)
        with self.assertRaises(StudioError) as e:
            cut(Session(Page(save_dialog='stuck')), mode='apply', **LONG_CUT)
        self.assertIn('result unknown', str(e.exception))
        self.assertIn('do not re-run', str(e.exception))  # the safety line the agent reads
        quiet = cut(Session(Page(save_dialog='quiet')), mode='apply', **LONG_CUT)
        self.assertIsNone(quiet['saved'])  # a grey Save alone is no proof 
        self.assertIn('warning', quiet)

    def test_rehearse_never_opens_the_length_dialog(self) -> None:
        s = Session(Page())
        cut(s, **LONG_CUT)
        self.assertFalse(s.page.dialog_open or s.page.ticked or s.page.confirmed or s.saved)

    def test_save_like_buttons_need_the_confirmed_step(self) -> None:
        def press(target: str = 'button', allow_save: bool = False, content: bool = False, **button: str) -> bool:
            pressed = []

            class Button:
                first = property(lambda self: self)

                async def inner_text(self, **kw) -> str:
                    return button.get('text', '')

                async def get_attribute(self, name: str) -> str | None:
                    return button.get(name.replace('-', '_'))

                async def click(self, **kw) -> None:
                    pressed.append(target)
            s = StudioSession(None)
            s.page = Page()
            s.page.locator = lambda sel: Button()
            try:
                run(s.click(target, 'test', allow_save=allow_save, content=content))
            except StudioError:
                self.assertEqual(pressed, [])
            return bool(pressed)
        for button in ({'id': 'save-button'}, {'aria_label': 'Сохранить'}, {'text': 'Publish'}, {'target': '#done-button'}):
            with self.subTest(button):
                self.assertFalse(press(**button))
                self.assertTrue(press(**button, allow_save=True))
        self.assertTrue(press(id='trim-button', text='Trim'))
        self.assertTrue(press(text='How to save money on groceries every week'))
        self.assertFalse(press(text='How to save money'))
        self.assertTrue(press(text='How to save money', content=True))

    def test_dialog_clicks_pass_the_save_guard(self) -> None:
        # the box and Cancel are ordinary clicks, only the confirm button needs allow_save
        self.assertIsNone(SAVE_LIKE.search('checkbox Я понимаю, что отменить эти изменения будет нельзя'))
        self.assertIsNone(SAVE_LIKE.search('cancel-button  Отмена'))
        self.assertIsNotNone(SAVE_LIKE.search('apply-button  Подтвердить изменения'))

    def test_cut_to_the_end_accepts_studio_rounding(self) -> None:
        # API 3700 s, the video is 3699.4 s long and the field stops a frame before its end
        end = int(3699.4 * 25)
        out = cut(Session(Page(duration=3699.4, real_end=end - 1)), 3700, trim_end='1:00:00')
        self.assertIs(out['saved'], False)
        with self.assertRaises(StudioError):  # a middle cut gets no slack
            cut(Session(Page(duration=3699.4, real_end=3650 * 25)), 3700, cuts=[{'start': '1:00:00', 'end': '1:01:00'}])

    def test_slow_editor_is_ready_not_unknown_ui(self) -> None:
        self.assertEqual(run(editor.open_editor(Session(Page(editor='slow')), 'examplevid1'))['state'], 'ready')
        self.assertEqual(run(editor.open_editor(Session(Page(editor='missing')), 'examplevid1'))['state'], 'unknown_ui')

    def test_a_locked_tool_answers_with_the_words_of_studio(self) -> None:
        shorts = 'Это видео нельзя обрезать, поскольку оно в формате YouTube Shorts'
        for locked, says, tool, state in ((('trim', 'blur'), shorts, 'trim', 'unavailable'), (('trim', 'blur'), shorts, 'blur', 'unavailable'),
                                          (('trim', 'blur'), shorts, 'cards', 'ready'), (('trim', 'blur'), '', 'cards', 'processing'),
                                          (('trim', 'blur'), 'Видео ещё обрабатывается', 'trim', 'processing'), (('trim', 'blur'), '', 'trim', 'processing')):
            with self.subTest(tool=tool, says=says):
                page = Page()
                page.locked, page.tooltip = locked, says
                out = run(editor.open_editor(Session(page), 'examplevid1', tool))
                self.assertEqual(out['state'], state)
                self.assertEqual(says in out.get('hint', '') and bool(says), state == 'unavailable')

    def test_frame_rate_is_found_on_every_clock(self) -> None:
        for length in (27_136, 90_000, 4_000_000):
            for fps, rate in ((24, 24), (25, 25), (30, 30), (30, 30000 / 1001), (50, 50), (60, 60)):
                for shift in (lambda k: 0.0, lambda k: 33 - k * 0.0067, lambda k: 24.0, lambda k: 40.0):
                    with self.subTest(length=length, fps=fps, rate=rate, shift=shift(30)):
                        page = Page(time=FakeTime(fps, length, shift, rate))
                        self.assertEqual(run(preview.read_clock(Session(page), fine=False)).fps, fps)

    def test_browser_refuses_another_channel(self) -> None:
        s = StudioSession.__new__(StudioSession)
        s.log = []

        async def signed_in() -> str:
            return OTHER
        s.signed_in_channel = signed_in
        with self.assertRaises(StudioError):
            run(s.assert_channel(CH))
        run(s.assert_channel(OTHER))
        self.assertEqual(s.log, [f'channel {OTHER} confirmed'])

    def test_readiness(self) -> None:
        self.assertTrue(readiness(CH, CH)['ready'])
        r = readiness(OTHER, CH)
        self.assertFalse(r['ready'])
        self.assertIn('problem', r)
        self.assertFalse(readiness(None, CH)['ready'])
        self.assertFalse(readiness(CH, None)['ready'])


class Picker:
    """The list of videos in the card dialog: a search by a part of the title, the title alone on each card."""

    def __init__(self, titles: list[str]):
        self.titles = titles

    def locator(self, sel: str) -> 'Picker':
        return self

    def filter(self, has_text: str) -> 'Picker':
        return Picker([t for t in self.titles if has_text.lower() in ' '.join(t.split()).lower()])

    async def count(self) -> int:
        return len(self.titles)

    def nth(self, i: int) -> 'Picker':
        return Picker([self.titles[i]])

    async def inner_text(self) -> str:
        return self.titles[0]


class CardPicker(unittest.TestCase):
    def pick(self, title: str, *shown: str) -> str:
        return asyncio.run(asyncio.run(editor._pick_video(Picker(list(shown)), title)).inner_text())

    def test_only_the_exact_title_is_picked(self) -> None:
        part = 'A long conversation about small gardens, part '
        self.assertEqual(self.pick('Intro', 'Intro 2', 'My Intro', 'intro', 'Intro'), 'Intro')
        self.assertEqual(self.pick(part + '1', part + '10', part + '1', part + '2'), part + '1')
        self.assertEqual(self.pick('Two  spaces', 'Two spaces\n'), 'Two spaces\n')

    def test_no_exact_title_or_two_of_them_stop(self) -> None:
        for shown in ((), ('Intro 2',), ('Intro', 'Intro')):
            with self.subTest(shown), self.assertRaisesRegex(StudioError, 'stopped before save'):
                self.pick('Intro', *shown)


class CardTimes(unittest.TestCase):
    def test_a_second_card_at_the_same_time_is_refused(self) -> None:
        """Two cards at one moment cannot be told apart: the old one could be moved instead of the new one."""
        async def opened(s) -> list[int]:
            return [30]
        s = Session(Page())
        with patch.object(editor, '_open_cards', opened), self.assertRaisesRegex(StudioError, 'already has an info card at 0:00:30'):
            run(editor.run_card(s, 'examplevid1', 'Intro', 30, 'apply'))
        self.assertFalse(s.saved)


class Moments(unittest.TestCase):
    def test_edges_are_found_to_the_frame(self) -> None:
        for first, last, step in ((507, 1011, 25), (507, 1011, 1), (0, 1999, 50), (700, 700, 250)):
            looks = []

            async def same(n: int) -> bool:
                looks.append(n)
                return first <= n <= last
            with self.subTest(first=first, last=last, step=step):
                self.assertEqual(run(find.edge(same, 700, -1, step, 0)), (first, first - 1 if first else None))
                self.assertEqual(run(find.edge(same, 700, 1, step, 1999)), (last, last + 1 if last < 1999 else None))
                self.assertTrue(all(0 <= n <= 1999 for n in looks))


class Selectors(unittest.TestCase):
    def test_every_used_selector_is_defined(self) -> None:
        with open(editor.__file__, encoding='utf-8') as f:
            used = set(re.findall(r"""SEL\[['"](\w+)['"]\]""", f.read()))
        self.assertGreater(len(used), 15)
        self.assertEqual(used - set(editor.SEL), set())


if __name__ == '__main__':
    unittest.main(verbosity=2)
