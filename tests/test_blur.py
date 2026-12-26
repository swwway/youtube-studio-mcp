"""Blur areas without a browser: a fake preview with a draggable area. Proves that the area must cover the target,
that times are set after following, and that any mismatch stops before Save."""
from __future__ import annotations

import asyncio
import math
import unittest
from unittest.mock import patch

from fakes import FakeTime, call_tool, make_client, video, yes
from mcp.server.mcpserver.exceptions import ToolError

from youtube_studio_mcp.studio_browser import blur, editor, preview
from youtube_studio_mcp.studio_browser.blur import BSEL, misfit, plan_blurs, run_blurs, target_box
from youtube_studio_mcp.studio_browser.session import StudioError

FRAME = {'x': 1000.0, 'y': 100.0, 'width': 700.0, 'height': 400.0}


def area(**kw):
    return {'x': 50, 'y': 50, 'w': 20, 'h': 10} | kw


class Loc:
    def __init__(self, page, sel, i=0):
        self.page, self.sel, self.i = page, sel, i

    first = property(lambda self: self)
    last = property(lambda self: Loc(self.page, self.sel, -1))

    def nth(self, i):
        return Loc(self.page, self.sel, i)

    async def wait_for(self, **kw):
        pass

    async def count(self):
        p = self.page
        if self.sel == BSEL['times'] and p.tracking:  # following: the fields are away for a while
            p.tracking -= 1
            return 0
        return {BSEL['row']: len(p.areas), BSEL['times']: 2, BSEL['busy']: 0, editor.SEL['open_dialog']: 0}.get(self.sel, 1)

    async def evaluate(self, js):
        return (self.sel == editor.SEL['len_dialog_apply'] and not self.page.ticked) or \
            (self.sel == editor.SEL['save'] and self.page.save_disabled)

    async def inner_text(self, **kw):
        return ''

    async def get_attribute(self, name):
        p = self.page
        if name == 'aria-checked':
            return str(self.sel in p.checked or (self.sel == editor.SEL['len_dialog_box'] and p.ticked)).lower()
        return p.time.aria(p.time.label if self.sel == preview.PLAYHEAD else p.areas[-1]['t'][self.i])

    async def bounding_box(self):
        x0, y0, x1, y1 = self.page.areas[-1]['box']
        if self.sel == BSEL['area']:
            return {'x': x0, 'y': y0, 'width': x1 - x0, 'height': y1 - y0}
        side = self.sel.rsplit('-', 1)[1]
        cx = {'left': x0, 'right': x1}.get(side, (x0 + x1) / 2)
        cy = {'top': y0, 'bottom': y1}.get(side, (y0 + y1) / 2)
        return {'x': cx - 4, 'y': cy - 4, 'width': 8, 'height': 8}


class Mouse:
    def __init__(self, page):
        self.page, self.at, self.start = page, (0.0, 0.0), None

    async def move(self, x, y, steps=1):
        self.at = (x, y)

    async def down(self):
        self.start = self.at

    async def up(self):
        box, (sx, sy), (x, y) = self.page.areas[-1]['box'], self.start, self.at
        near = lambda a, b: abs(a - b) < 1
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        if near(sx, cx) and near(sy, cy):
            dx, dy = x - sx, y - sy
            self.page.areas[-1]['box'] = [box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy]
        elif not self.page.stuck:
            i = 0 if near(sx, box[0]) else 2 if near(sx, box[2]) else 1 if near(sy, box[1]) else 3
            box[i] = x if i in (0, 2) else y


class Page:
    def __init__(self, stuck=False, duration=90, seen=None, drift=False, time=None, tracks=3):
        self.stuck, self.drift, self.tracks, self.tracking = stuck, drift, tracks, 0
        self.time = time or FakeTime(25, duration * 1000)
        self.seen = [x * self.time.fps for x in seen] if seen else [0, self.time.last]
        self.areas, self.checked = [], set()
        self.mouse = Mouse(self)
        self.ticked = self.save_disabled = False
        self.body = ''

    def locator(self, sel, **kw):
        return Loc(self, sel)

    async def set_viewport_size(self, size):
        pass

    async def wait_for_selector(self, sel, **kw):
        pass

    async def wait_for_timeout(self, ms):
        pass

    async def inner_text(self, sel):
        return self.body

    async def evaluate(self, js, *a):
        return self.time.evaluate(js, *a)

    async def add_style_tag(self, **kw):
        pass


class Session:
    def __init__(self, page):
        self.page, self.log, self.saved = page, [], False

    def note(self, m):
        self.log.append(m)

    async def goto(self, url):
        pass

    async def click(self, target, what, *, allow_save=False, content=False):
        sel = target if isinstance(target, str) else target.sel
        self.note(what)
        self.saved |= allow_save
        p = self.page
        p.ticked |= sel == editor.SEL['len_dialog_box']
        if sel == BSEL['custom']:
            p.areas.append({'box': [1050.0, 150.0, 1200.0, 235.0], 't': [0, p.time.last]})
        for pair in (('rect', 'oval'), ('track', 'fix')):
            if sel in (BSEL[pair[0]], BSEL[pair[1]]):
                p.checked = p.checked - {BSEL[x] for x in pair} | {sel}
        if sel == BSEL['track']:
            p.areas[-1]['t'], p.tracking = list(p.seen), p.tracks

    async def type_text(self, loc, text, what):
        if loc.sel == preview.PLAYHEAD:
            self.page.time.type(text)
        elif (label := self.page.time.parse(text)) is not None:
            t = self.page.areas[-1]['t']
            t[loc.i] = 0 if loc.i == 0 and label >= t[1] else label
            if loc.i == 1 and self.page.drift:
                t[0] = 0
        self.note(what)

    async def screenshot(self, tag, clip=None):
        return tag


def run(blurs, mode='rehearse', duration=90, **page):
    s = Session(Page(duration=duration, **page))
    return s, asyncio.run(run_blurs(s, 'episodevid1', plan_blurs(duration, blurs), mode, duration))


def hidden(time, label_a, label_z, follow=False):
    """What Studio hides, by the rule read from saved videos."""
    lo, hi = time.moment(label_a) - (1000 / time.rate if follow else 0), time.moment(label_z)
    return [t for t in time.frames() if lo - 0.01 <= t <= hi + 0.01]


class Plan(unittest.TestCase):
    def test_defaults_cover_the_whole_video(self):
        p = plan_blurs(90, [area()])[0]
        self.assertEqual((p['start_ms'], p['end_ms'], p['to_end'], p['shape'], p['follow']), (0, 90000, True, 'rect', False))

    def test_bad_areas_are_refused(self):
        for bad in (area(x=90), area(y=95), area(w=0), area(x=-1), area(start='0:40', end='0:20'), area(end='2:00')):
            with self.assertRaises(ValueError):
                plan_blurs(90, [bad])
        for blurs in ([], [area()] * (blur.MAX_AREAS + 1)):
            with self.assertRaises(ValueError):
                plan_blurs(90, blurs)
        with self.assertRaises(ValueError):
            plan_blurs(None, [area()])

    def test_tiny_target_is_widened_inside_the_frame(self):
        x0, y0, x1, y1 = target_box(FRAME, area(x=99.5, y=99.5, w=0.5, h=0.5))
        self.assertAlmostEqual(x1 - x0, blur.MIN_PX[0])
        self.assertAlmostEqual(y1 - y0, blur.MIN_PX[1])
        self.assertLessEqual(x1, 1700)
        self.assertLessEqual(y1, 500)

    def test_misfit_names_an_uncovered_side(self):
        want = (100.0, 100.0, 200.0, 150.0)
        self.assertIsNone(misfit({'x': 99, 'y': 99, 'width': 102, 'height': 52}, want))
        self.assertIn('left', misfit({'x': 110, 'y': 100, 'width': 90, 'height': 50}, want) or '')
        self.assertIn('right', misfit({'x': 100, 'y': 100, 'width': 140, 'height': 50}, want) or '')


class Run(unittest.TestCase):
    def test_rehearsal_places_two_areas_and_never_saves(self):
        s, out = run([area(start='0:20', end='0:40'), area(x=5, y=5, start='0:50', end='1:10', shape='oval')])
        self.assertIs(out['saved'], False)
        self.assertFalse(s.saved)
        self.assertEqual([a['t'] for a in s.page.areas], [[500, 999], [1250, 1749]])
        self.assertEqual(out['blurs_exact'][0], {'first_hidden_frame': '0:00:20.000', 'last_hidden_frame': '0:00:39.960'})
        self.assertEqual(out['check_at'][:4], ['0:00:19.960', '0:00:20.000', '0:00:39.960', '0:00:40.000'])
        for a, want in zip(s.page.areas, ((1350, 300, 1490, 340), (1035, 120, 1175, 160))):
            for got, exp in zip(a['box'], want):
                self.assertAlmostEqual(got, exp, delta=1.5)
        self.assertEqual([(x['blur'], x['at']) for x in out['blur_screenshots']][:3],
                         [(1, '0:00:20.000'), (1, '0:00:29.960'), (1, '0:00:39.960')])

    def test_every_frame_of_the_plan_is_hidden_and_hardly_more(self):
        """The rates and the shifts that live videos have, 29.97 included; times that do not stand on a frame too."""
        for time in (FakeTime(25), FakeTime(30, shift=lambda k: 33 - k * 0.007), FakeTime(30, rate=30000 / 1001), FakeTime(60, 90_016),
                     FakeTime(30, shift=lambda k: 30 + 6 * math.sin(k / 300))):
            for start, end in (('0:20', '0:40'), ('0:20.280', '0:40.480'), ('0:00', '0:05.017'), ('0:33.333', '0:33.367')):
                for follow in (False, True):
                    s, out = run([area(start=start, end=end, follow=follow)], time=time)
                    got = hidden(time, *s.page.areas[0]['t'], follow)
                    lo, hi = (blur.parse_ms(x) for x in (start, end))
                    step = 1000 / time.rate
                    need = [t for t in time.frames() if t + step > lo + 1.5 and t < hi - 1.5]
                    with self.subTest(fps=time.rate, start=start, end=end, follow=follow):
                        self.assertLessEqual(set(need), set(got))
                        self.assertLessEqual(len(got) - len(need), 3 if follow else 2)
                        if not follow:
                            self.assertEqual(out['blurs_exact'][0], {'first_hidden_frame': preview.fmt_ms(got[0]),
                                                                     'last_hidden_frame': preview.fmt_ms(got[-1])})

    def test_blur_to_the_end_tells_what_studio_really_kept(self):
        """The end field stops one or two labels before the end; one short still hides the last frame, two short do not."""
        for rate, short, end in ((25, 0, None), (25, 1, None), (25, 2, None), (25, 2, '0:59:59.990'), (30000 / 1001, 1, None)):
            time = FakeTime(round(rate), 3_600_000, rate=rate)
            time.last -= short
            s = Session(Page(time=time))
            work = run_blurs(s, 'episodevid1', plan_blurs(3600, [area(start='0:20') | ({'end': end} if end else {})]), 'apply', 3600)
            with self.subTest(rate=rate, short=short, end=end):
                if short == 2:
                    with self.assertRaisesRegex(StudioError, '(the last 1 frame.* stay open|Studio shows 0:59:59:23).*stopped before save'):
                        asyncio.run(work)
                    self.assertFalse(s.saved)
                else:
                    asyncio.run(work)
                    self.assertEqual(hidden(time, *s.page.areas[0]['t'])[-1], time.frames()[-1])

    def test_following_does_not_lose_the_times(self):
        s, _ = run([area(start='0:50', end='1:10', follow=True)])
        self.assertEqual(s.page.areas[0]['t'], [1250, 1749])
        self.assertIn(BSEL['track'], s.page.checked)

    def test_object_followed_for_a_shorter_time_than_planned_stops(self):
        """Outside of the stretch where Studio sees the object nothing would hide it."""
        for seen in ((0, 30), (0, 60), (55, 89)):
            s = Session(Page(seen=seen))
            with self.subTest(seen), self.assertRaisesRegex(StudioError, 'only during .* — stopped before save'):
                asyncio.run(run_blurs(s, 'episodevid1', plan_blurs(90, [area(start='0:50', end='1:10', follow=True)]), 'apply', 90))
            self.assertFalse(s.saved)

    def test_fields_that_vanish_late_are_awaited(self):
        s = Session(Page(tracks=40))
        asyncio.run(blur._wait_tracking(s, 'blur'))
        self.assertEqual(s.page.tracking, 0)

    def test_time_that_drifts_after_typing_stops_before_save(self):
        s = Session(Page(drift=True))
        with self.assertRaisesRegex(StudioError, 'Studio keeps 0:00:00-0:39:24, planned 0:20:00-0:39:24'):
            asyncio.run(run_blurs(s, 'episodevid1', plan_blurs(90, [area(start='0:20', end='0:40')]), 'apply', 90))
        self.assertFalse(s.saved)

    def test_area_that_does_not_fit_stops_before_save(self):
        s = Session(Page(stuck=True))
        with self.assertRaises(StudioError):
            asyncio.run(run_blurs(s, 'episodevid1', plan_blurs(90, [area(w=5, h=5)]), 'apply', 90))
        self.assertFalse(s.saved)

    def test_video_of_another_length_stops_before_save(self):
        s = Session(Page(duration=60))
        with self.assertRaisesRegex(StudioError, 'make a new plan'):
            asyncio.run(run_blurs(s, 'episodevid1', plan_blurs(90, [area(start='0:50', end='0:55')]), 'apply', 90))
        self.assertFalse(s.saved)

    def test_apply_saves_after_the_checks(self):
        s, _ = run([area(start='0:20', end='0:40')], 'apply')
        self.assertTrue(s.saved)
        self.assertLess(s.log.index('blur #1 end'), s.log.index('save'))


class SaveGuards(unittest.TestCase):
    def test_disabled_save_stops_even_the_rehearsal_with_studios_reason(self):
        s = Session(Page())
        s.page.save_disabled, s.page.body = True, 'Подсказки\nНельзя продвигать одно и то же видео\nОтменить изменения\nСохранить'
        with self.assertRaisesRegex(StudioError, 'Нельзя продвигать одно и то же видео»'):
            asyncio.run(editor._finish(s, 'episodevid1', 'card', 'rehearse'))

    def test_processing_text_seen_before_save_proves_nothing(self):
        s = Session(Page())
        s.page.body = 'Видео обрабатывается'
        self.assertTrue(asyncio.run(editor._saved_evidence(s)))
        self.assertEqual(asyncio.run(editor._save(s))['saved'], None)

    def test_reopened_editor_is_the_proof(self):
        async def ready(s, vid, tool):
            return {'state': 'ready'}

        async def read(s):
            return [30]

        async def broken(s):
            raise StudioError('stopped before save')
        for read_back, want, before, saved in ((read, [30], [], True), (read, [30, 50], [30], None),
                                               (read, [30], [30], None), (broken, [30], [], None)):
            out = {'saved': None, 'warning': 'x'}
            with patch.object(editor, 'open_editor', ready):
                asyncio.run(editor._prove_saved(Session(Page()), 'episodevid1', out, 'cards', read_back, want, before))
            self.assertIs(out['saved'], saved)
            self.assertEqual('warning' in out, saved is None)


async def studio(go):
    return await go(None)


class PlanTool(unittest.TestCase):
    def test_token_runs_only_after_a_rehearsal(self):
        from youtube_studio_mcp import server as mcp_server
        c, _ = make_client([video('episodevid1', 'PT1M30S')])
        mcp_server.init(c.cfg, c)
        plan = mcp_server.studio_blur_plan('episodevid1', [mcp_server.BlurIn(**area())])
        self.assertEqual(plan['blurs'][0]['end_ms'], 90000)
        for rehearsal, opens in ((None, False), ({'state': 'processing'}, False), ({'saved': False}, True)):
            async def run_blurs(*args):
                return dict(rehearsal)
            with self.subTest(rehearsal=rehearsal), patch.object(mcp_server, '_studio', studio), \
                    patch.object(mcp_server, 'run_blurs', run_blurs):
                if rehearsal:
                    call_tool('studio_apply_editor_changes', {'preview_token': plan['preview_token']})
                out = call_tool('studio_apply_editor_changes', {'preview_token': plan['preview_token'], 'mode': 'apply',
                                                                'confirm': True}, elicitation_callback=yes).structured_content
                self.assertEqual(out.get('policy', {}).get('verdict'), None if opens else 'NEEDS_CONFIRMATION')

    def test_plan_for_another_length_is_refused(self):
        from youtube_studio_mcp import server as mcp_server
        items = [video('episodevid1', 'PT1M30S')]
        c, _ = make_client(items)
        mcp_server.init(c.cfg, c)
        token = mcp_server.studio_blur_plan('episodevid1', [mcp_server.BlurIn(**area(start='0:50', end='0:55'))])['preview_token']
        c.store.mark_rehearsed(token)
        shorter = video('episodevid1', 'PT1M')
        with patch.object(c, 'get_video', lambda *a, **k: shorter):
            out = call_tool('studio_apply_editor_changes', {'preview_token': token, 'mode': 'apply', 'confirm': True},
                            elicitation_callback=yes)
        self.assertTrue(out.is_error)
        self.assertIn('make a new plan', out.content[0].text)

    def test_cuts_in_a_busy_editor_are_not_awaited(self):
        from youtube_studio_mcp import server as mcp_server
        c, _ = make_client([video('episodevid1', 'PT1M30S', 'unlisted')])
        mcp_server.init(c.cfg, c)
        plan = call_tool('studio_trim_or_cut_plan', {'video_id': 'episodevid1', 'cuts': [{'start': '0:10', 'end': '0:20'}]})
        token = plan.structured_content['preview_token']
        c.store.mark_rehearsed(token)

        async def run_cuts(s, vid, cuts, mode, duration_s):
            return {'state': 'processing'}
        with patch.object(mcp_server, '_studio', studio), patch.object(mcp_server, 'run_cuts', run_cuts):
            out = call_tool('studio_apply_editor_changes', {'preview_token': token, 'mode': 'apply', 'confirm': True},
                            elicitation_callback=yes)
        self.assertEqual(out.structured_content, {'state': 'processing', 'saved': False, 'video_id': 'episodevid1'})

    def test_after_a_studio_save_the_video_is_read_again_and_there_is_nothing_to_undo(self):
        from youtube_studio_mcp import server as mcp_server
        for breaks in (False, True):
            with self.subTest(breaks=breaks):
                c, fake = make_client([video('episodevid1', 'PT1M30S')])
                mcp_server.init(c.cfg, c)
                token = mcp_server.studio_blur_plan('episodevid1', [mcp_server.BlurIn(**area())])['preview_token']
                c.store.mark_rehearsed(token)
                c.video_details('episodevid1')

                async def run_blurs(*args):
                    fake.db['episodevid1']['contentDetails']['duration'] = 'PT1M29S'
                    if breaks:
                        raise ToolError('no screenshot')
                    return {'saved': True}
                with patch.object(mcp_server, '_studio', studio), patch.object(mcp_server, 'run_blurs', run_blurs):
                    out = call_tool('studio_apply_editor_changes', {'preview_token': token, 'mode': 'apply', 'confirm': True},
                            elicitation_callback=yes)
                self.assertEqual(out.is_error, breaks)
                if not breaks:
                    self.assertEqual(out.structured_content.pop('verify')[:33], 'a blur does not change the length')
                    self.assertEqual(out.structured_content, {'saved': True, 'video_id': 'episodevid1'})
                self.assertEqual(c.video_details('episodevid1')['duration_s'], 89)
                self.assertEqual(c.store.list_snapshots(c.cfg.channel_id), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
