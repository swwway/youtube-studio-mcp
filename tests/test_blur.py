"""Blur areas without a browser: a fake preview with a draggable area. Proves that the area must cover the target,
that times are set after following, and that any mismatch stops before Save."""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from fakes import call_tool, make_client, video
from mcp.server.mcpserver.exceptions import ToolError

from youtube_studio_mcp.studio_browser import blur, editor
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
        sec = p.playhead if self.sel == BSEL['playhead'] else p.areas[-1]['t'][self.i]
        return f' {sec // 60} минут {sec % 60} секунд 0 кадров'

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
    def __init__(self, stuck=False, duration=90, seen_until=None, drift=False):
        self.stuck, self.duration, self.drift = stuck, duration, drift
        self.seen_until = duration - 1 if seen_until is None else seen_until
        self.areas, self.checked, self.playhead = [], set(), 0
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
        return FRAME | {'t': self.playhead, 'length': self.duration, 'ready': True}


class Session:
    def __init__(self, page):
        self.page, self.log, self.saved = page, [], False

    def note(self, m):
        self.log.append(m)

    async def goto(self, url):
        pass

    async def click(self, target, what, *, allow_save=False):
        sel = target if isinstance(target, str) else target.sel
        self.note(what)
        self.saved |= allow_save
        p = self.page
        p.ticked |= sel == editor.SEL['len_dialog_box']
        if sel == BSEL['custom']:
            p.areas.append({'box': [1050.0, 150.0, 1200.0, 235.0], 't': [0, p.duration - 1]})
        for pair in (('rect', 'oval'), ('track', 'fix')):
            if sel in (BSEL[pair[0]], BSEL[pair[1]]):
                p.checked = p.checked - {BSEL[x] for x in pair} | {sel}
        if sel == BSEL['track']:
            p.areas[-1]['t'] = [0, p.seen_until]

    async def type_text(self, loc, text, what):
        m, s, _ = (int(x) for x in text.split(':'))
        if loc.sel == BSEL['playhead']:
            self.page.playhead = m * 60 + s
        else:
            t, sec = self.page.areas[-1]['t'], m * 60 + s
            t[loc.i] = 0 if loc.i == 0 and sec >= t[1] else sec
            if loc.i == 1 and self.page.drift:
                t[0] = 0
        self.note(what)

    async def screenshot(self, tag, clip=None):
        return tag


def run(blurs, mode='rehearse', **page):
    s = Session(Page(**page))
    return s, asyncio.run(run_blurs(s, 'episodevid1', plan_blurs(90, blurs), mode, 90))


class Plan(unittest.TestCase):
    def test_defaults_cover_the_whole_video(self):
        p = plan_blurs(90, [area()])[0]
        self.assertEqual((p['start_s'], p['end_s'], p['to_end'], p['shape'], p['follow']), (0, 90, True, 'rect', False))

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
        self.assertEqual([a['t'] for a in s.page.areas], [[20, 40], [50, 70]])
        for a, want in zip(s.page.areas, ((1350, 300, 1490, 340), (1035, 120, 1175, 160))):
            for got, exp in zip(a['box'], want):
                self.assertAlmostEqual(got, exp, delta=1.5)
        self.assertEqual(len(out['blur_screenshots']), 2)

    def test_following_does_not_lose_the_times(self):
        s, _ = run([area(start='0:50', end='1:10', follow=True)])
        self.assertEqual(s.page.areas[0]['t'], [50, 70])
        self.assertIn(BSEL['track'], s.page.checked)

    def test_object_lost_before_the_planned_start(self):
        s, _ = run([area(start='0:50', end='1:10', follow=True)], seen_until=30)
        self.assertEqual(s.page.areas[0]['t'], [50, 70])

    def test_time_that_drifts_after_typing_stops_before_save(self):
        s = Session(Page(drift=True))
        with self.assertRaisesRegex(StudioError, 'Studio keeps 0-40 s'):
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
        async def ready(s, vid):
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
        self.assertEqual(plan['blurs'][0]['end_s'], 90)
        for rehearsal, opens in ((None, False), ({'state': 'processing'}, False), ({'saved': False}, True)):
            async def run_blurs(*args):
                return dict(rehearsal)
            with self.subTest(rehearsal=rehearsal), patch.object(mcp_server, '_studio', studio), \
                    patch.object(mcp_server, 'run_blurs', run_blurs):
                if rehearsal:
                    call_tool('studio_apply_editor_changes', {'preview_token': plan['preview_token']})
                out = call_tool('studio_apply_editor_changes', {'preview_token': plan['preview_token'], 'mode': 'apply',
                                                                'confirm': True}).structured_content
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
            out = call_tool('studio_apply_editor_changes', {'preview_token': token, 'mode': 'apply', 'confirm': True})
        self.assertTrue(out.is_error)
        self.assertIn('make a new plan', out.content[0].text)

    def test_cuts_in_a_busy_editor_are_not_awaited(self):
        from youtube_studio_mcp import server as mcp_server
        c, _ = make_client([video('episodevid1', 'PT1M30S', 'unlisted')])
        mcp_server.init(c.cfg, c)
        plan = call_tool('studio_trim_or_cut_plan', {'video_id': 'episodevid1', 'cuts': [{'start': '0:10', 'end': '0:20'}]})
        token = plan.structured_content['preview_token']
        c.store.mark_rehearsed(token)

        async def run_cuts(s, vid, cuts, mode):
            return {'state': 'processing'}
        with patch.object(mcp_server, '_studio', studio), patch.object(mcp_server, 'run_cuts', run_cuts):
            out = call_tool('studio_apply_editor_changes', {'preview_token': token, 'mode': 'apply', 'confirm': True})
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
                    out = call_tool('studio_apply_editor_changes', {'preview_token': token, 'mode': 'apply', 'confirm': True})
                self.assertEqual(out.is_error, breaks)
                if not breaks:
                    self.assertEqual(out.structured_content, {'saved': True, 'video_id': 'episodevid1'})
                self.assertEqual(c.video_details('episodevid1')['duration_s'], 89)
                self.assertEqual(c.store.list_snapshots(c.cfg.channel_id), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
