"""Studio layer without a browser: a fake page that behaves like the live Studio
(start typed past the current end is reset; fields may refuse a value).
Proves the safety logic: verify every field, stop before Save on any drift, rehearse never saves."""
from __future__ import annotations

import asyncio
import re
import unittest

from fakes import CH, OTHER  # noqa: F401  (puts src on sys.path)

from youtube_studio_mcp.studio_browser import editor
from youtube_studio_mcp.studio_browser.editor import aria_seconds, plan_cuts, studio_ts
from youtube_studio_mcp.studio_browser.session import SAVE_LIKE, StudioError, StudioSession, readiness


def aria(sec: int, short: bool = False) -> str:
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f' {m} минут {s} секунд 0 кадров' if short else f' {h} часов {m} минут {s} секунд 0 кадров'


class Field:
    def __init__(self, sec: int):
        self.sec = sec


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
            return aria(self._field().sec, self.page.short)
        if self.sel == editor.SEL['len_dialog_box'] and name == 'aria-checked':
            return str(self.page.ticked).lower()
        return None

    async def evaluate(self, js: str) -> bool:
        if self.sel == editor.SEL['len_dialog_apply']:
            return not self.page.ticked  # disabled until the box is ticked
        if self.sel == editor.SEL['trim']:
            return self.page.processing
        if self.sel == editor.SEL['save']:
            return self.page.processing or self.page.confirmed  # no pending edit after confirming: Save goes grey
        return False  # entry buttons enabled

    async def inner_text(self, **kw) -> str:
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
                 real_end: int | None = None, short: bool = False):
        self.start_reset, self.refuse = start_reset, refuse
        self.short = short  # video under 1 h: the field takes MM:SS:FF only 
        self.typed: list[str] = []
        self.editor = editor  # ok | slow (appears right after the wait times out) | missing
        # live: the length dialog | no_tick | stuck (stays open) | quiet (closes, no processing sign) | none
        self.save_dialog, self.real_end = save_dialog, real_end
        self.dialog_open = self.ticked = self.confirmed = self.cancelled = self.processing = False
        self.cut_fields: list[Field] = []
        self.fragments = 0
        self.keyboard = Keyboard()

    def locator(self, sel: str) -> Loc:
        return Loc(self, sel)

    async def wait_for_selector(self, sel: str, **kw) -> None:
        if sel == editor.SEL['trim'] and self.editor != 'ok':
            raise TimeoutError(sel)

    async def wait_for_timeout(self, ms: int) -> None:
        pass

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

    async def click(self, target, what: str, *, allow_save: bool = False) -> None:
        sel = target if isinstance(target, str) else getattr(target, 'sel', '')
        if allow_save:
            self.saved = True
        if sel == editor.SEL['new_cut']:
            self.page.cut_fields = [Field(0), Field(400)]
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
        parts = [int(x) for x in text.split(':')]
        if len(parts) != (3 if self.page.short else 4):
            return  # the wrong format: Studio keeps nothing it can read back
        h, m, s = ([0] + parts)[-4:-1]
        sec = h * 3600 + m * 60 + s
        f = loc._field()
        if self.page.refuse is not None and sec == self.page.refuse:
            return  # Studio ignored the value
        if loc.idx == 0 and self.page.start_reset and sec >= self.page.cut_fields[1].sec:
            f.sec = 0  # Studio's quirk: start past the current end is reset
            return
        f.sec = min(sec, self.page.real_end) if self.page.real_end else sec

    async def screenshot(self, tag: str) -> str:
        return f'/tmp/{tag}.png'


def run(coro):
    return asyncio.run(coro)


class StudioLogic(unittest.TestCase):
    def test_time_formats(self) -> None:
        self.assertEqual(studio_ts(4000), '1:06:40:00')
        self.assertEqual(aria_seconds(' 1 часов 6 минут 40 секунд 0 кадров'), 4000)
        self.assertEqual(aria_seconds('Время начала показа: 0 hours 10 minutes 0 seconds 0 frames'), 600)
        self.assertIsNone(aria_seconds(None))
        self.assertEqual(studio_ts(1830, hours=False), '30:30:00')
        self.assertEqual(aria_seconds(' 30 минут 30 секунд 0 кадров'), 1830)

    def test_video_under_an_hour_gets_minutes_format(self) -> None:
        s = Session(Page(short=True))
        cuts = plan_cuts(2400, trim_start='0:45', cuts=[{'start': '30:20', 'end': '30:30'}])['cuts']
        out = run(editor.run_cuts(s, 'examplevid2', cuts, 'rehearse'))
        self.assertFalse(out['saved'])
        self.assertEqual(s.page.fragments, 2)
        self.assertIn('30:30:00', s.page.typed)
        self.assertTrue(all(t.count(':') == 2 for t in s.page.typed))
        long_s = Session(Page())
        run(editor.run_cuts(long_s, 'examplevid1', plan_cuts(4000, cuts=[{'start': '30:20', 'end': '30:30'}])['cuts'], 'rehearse'))
        self.assertIn('0:30:30:00', long_s.page.typed)

    def test_plan_cuts_merges_and_validates(self) -> None:
        p = plan_cuts(4000, trim_start='0:05', trim_end='1:06:00', cuts=[{'start': '10:00', 'end': '10:30'},
                                                                        {'start': '10:20', 'end': '11:00'}])
        self.assertEqual([(c['start_s'], c['end_s']) for c in p['cuts']], [(0, 5), (600, 660), (3960, 4000)])
        with self.assertRaises(ValueError):
            plan_cuts(4000, cuts=[{'start': '1:30:00', 'end': '1:31:00'}])
        with self.assertRaises(ValueError):
            plan_cuts(None, trim_start='0:05')
        with self.assertRaises(ValueError):
            plan_cuts(100, trim_start='1:40')

    def test_rehearse_cuts_handles_reset_and_never_saves(self) -> None:
        s = Session(Page(start_reset=True))
        plan = plan_cuts(4000, trim_start='0:05', cuts=[{'start': '10:00', 'end': '10:30'}])
        out = run(editor.run_cuts(s, 'examplevid1', plan['cuts'], 'rehearse'))
        self.assertFalse(out['saved'])
        self.assertFalse(s.saved)
        self.assertEqual(s.page.fragments, 2)
        typed = [m for m in s.log if m.startswith('click')]
        self.assertIn('click approve cut #2', typed)

    def test_drift_stops_before_save_even_in_apply(self) -> None:
        s = Session(Page(refuse=630))
        plan = plan_cuts(4000, cuts=[{'start': '10:00', 'end': '10:30'}])
        with self.assertRaises(StudioError) as e:
            run(editor.run_cuts(s, 'examplevid1', plan['cuts'], 'apply'))
        self.assertIn('stopped before save', str(e.exception))
        self.assertFalse(s.saved)

    def test_apply_saves_only_after_all_steps(self) -> None:
        s = Session(Page())
        out = run(editor.run_cuts(s, 'examplevid1', plan_cuts(4000, trim_start='0:05')['cuts'], 'apply'))
        self.assertTrue(s.saved and out['saved'])

    def test_length_dialog_is_ticked_and_confirmed(self) -> None:
        s = Session(Page())
        out = run(editor.run_cuts(s, 'examplevid1', plan_cuts(4000, cuts=[{'start': '20:00', 'end': '23:00'}])['cuts'], 'apply'))
        self.assertTrue(s.page.confirmed and not s.page.dialog_open)
        self.assertIs(out['saved'], True)
        self.assertIn('editor shows processing', out['saved_evidence'])
        self.assertLess(s.log.index('click tick «cannot be undone»'), s.log.index('click confirm changes'))

    def test_length_dialog_failures_never_claim_saved(self) -> None:
        cuts = plan_cuts(4000, cuts=[{'start': '20:00', 'end': '23:00'}])['cuts']
        s = Session(Page(save_dialog='no_tick'))
        with self.assertRaises(StudioError):
            run(editor.run_cuts(s, 'examplevid1', cuts, 'apply'))
        self.assertTrue(s.page.cancelled and not s.page.confirmed)
        with self.assertRaises(StudioError) as e:
            run(editor.run_cuts(Session(Page(save_dialog='stuck')), 'examplevid1', cuts, 'apply'))
        self.assertIn('result unknown', str(e.exception))
        self.assertIn('do not re-run', str(e.exception))  # the safety line the agent reads
        quiet = run(editor.run_cuts(Session(Page(save_dialog='quiet')), 'examplevid1', cuts, 'apply'))
        self.assertIsNone(quiet['saved'])  # a grey Save alone is no proof 
        self.assertIn('warning', quiet)

    def test_rehearse_never_opens_the_length_dialog(self) -> None:
        s = Session(Page())
        run(editor.run_cuts(s, 'examplevid1', plan_cuts(4000, cuts=[{'start': '20:00', 'end': '23:00'}])['cuts'], 'rehearse'))
        self.assertFalse(s.page.dialog_open or s.page.ticked or s.page.confirmed or s.saved)

    def test_save_like_buttons_need_the_confirmed_step(self) -> None:
        def press(target: str = 'button', allow_save: bool = False, **button: str) -> bool:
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
                run(s.click(target, 'test', allow_save=allow_save))
            except StudioError:
                self.assertEqual(pressed, [])
            return bool(pressed)
        for button in ({'id': 'save-button'}, {'aria_label': 'Сохранить'}, {'text': 'Publish'}, {'target': '#done-button'}):
            with self.subTest(button):
                self.assertFalse(press(**button))
                self.assertTrue(press(**button, allow_save=True))
        self.assertTrue(press(id='trim-button', text='Trim'))
        self.assertTrue(press(text='How to save money on groceries every week'))

    def test_dialog_clicks_pass_the_save_guard(self) -> None:
        # the box and Cancel are ordinary clicks, only the confirm button needs allow_save
        self.assertIsNone(SAVE_LIKE.search('checkbox Я понимаю, что отменить эти изменения будет нельзя'))
        self.assertIsNone(SAVE_LIKE.search('cancel-button  Отмена'))
        self.assertIsNotNone(SAVE_LIKE.search('apply-button  Подтвердить изменения'))

    def test_cut_to_the_end_accepts_studio_rounding(self) -> None:
        # API 3700 s, Studio stops the end field at 3699 s
        p = plan_cuts(3700, trim_end='1:00:00')
        self.assertTrue(p['cuts'][0]['to_end'])
        out = run(editor.run_cuts(Session(Page(real_end=3699)), 'x', p['cuts'], 'rehearse'))
        self.assertIs(out['saved'], False)
        with self.assertRaises(StudioError):  # a middle cut gets no slack
            run(editor.run_cuts(Session(Page(real_end=3699)), 'x', plan_cuts(3702, cuts=[{'start': '1:00:00', 'end': '1:01:40'}])['cuts'], 'rehearse'))

    def test_slow_editor_is_ready_not_unknown_ui(self) -> None:
        self.assertEqual(run(editor.open_editor(Session(Page(editor='slow')), 'examplevid1'))['state'], 'ready')
        self.assertEqual(run(editor.open_editor(Session(Page(editor='missing')), 'examplevid1'))['state'], 'unknown_ui')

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


class Selectors(unittest.TestCase):
    def test_every_used_selector_is_defined(self) -> None:
        with open(editor.__file__, encoding='utf-8') as f:
            used = set(re.findall(r"""SEL\[['"](\w+)['"]\]""", f.read()))
        self.assertGreater(len(used), 15)
        self.assertEqual(used - set(editor.SEL), set())


if __name__ == '__main__':
    unittest.main(verbosity=2)
