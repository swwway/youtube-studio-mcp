"""Studio Editor blur (custom areas) and frames for finding coordinates.

Coordinates are percent of the video frame, origin top left. Once an area is added, Studio offers no way back to
Trim without saving: a blur and a cut are two plans and two saves.
"""
from __future__ import annotations

from typing import Any

from youtube_studio_mcp.core.seo import fmt_ts, parse_ts
from youtube_studio_mcp.studio_browser.editor import SEL, _finish, _set_time, aria_seconds, open_editor
from youtube_studio_mcp.studio_browser.session import StudioError, StudioSession

PANEL = 'ytve-blur-editor-options-panel'
OVERLAY = 'ytve-blur-editor-preview-overlay-item'
BSEL = {
    'custom': '#text-item-1:visible', 'add_more': f'{PANEL} #add-blur-icon-button', 'row': 'ytve-blur-row',
    'area': f'{OVERLAY} #surface.edit-overlay', 'times': f'{PANEL} ytcp-media-timestamp-input input:visible',
    'busy': f'{PANEL} #time-spinner:visible', 'playhead': 'ytve-toolbar ytcp-media-timestamp-input input',
    'rect': f'{PANEL} #shape-radio-button-rectangle', 'oval': f'{PANEL} #shape-radio-button-oval',
    'track': f'{PANEL} #track-type', 'fix': f'{PANEL} #fix-type',
}
# The preview scales with the window; in a small one the area cannot be made smaller than about a third of the frame.
VIEWPORT = {'width': 1920, 'height': 1200}
MAX_AREAS = 10
FOLLOW_WAIT_S = 600
MIN_PX = (14.0, 9.0)
SLACK_PX = 5.0
FRAMES_MAX = 8
LENGTH_SLACK_S = 1.5

FRAME_JS = '''() => {
  const find = r => { for (const e of r.querySelectorAll('*')) {
    if (e.tagName === 'VIDEO' && e.videoWidth && e.offsetWidth) return e;
    if (e.shadowRoot) { const v = find(e.shadowRoot); if (v) return v; } } return null; };
  const v = find(document); if (!v) return null;
  const b = v.getBoundingClientRect(), k = Math.min(b.width / v.videoWidth, b.height / v.videoHeight);
  const w = v.videoWidth * k, h = v.videoHeight * k;
  return {x: b.x + (b.width - w) / 2, y: b.y + (b.height - h) / 2, width: w, height: h,
          t: v.currentTime, length: v.duration, ready: v.readyState >= 2 && !v.seeking};
}'''
GRID_JS = '''f => {
  const old = document.getElementById('mcp-grid'); if (old) old.remove();
  if (!f) return;
  const g = document.createElement('div'); g.id = 'mcp-grid';
  g.style.cssText = `position:fixed;left:${f.x}px;top:${f.y}px;width:${f.width}px;height:${f.height}px;z-index:2147483647;pointer-events:none`;
  for (let i = 0; i < 100; i += 10) for (const side of ['left', 'top']) {
    const l = document.createElement('div');
    l.style.cssText = `position:absolute;${side}:${i}%;` + (side === 'left' ? 'top:0;height:100%;border-left' : 'left:0;width:100%;border-top') +
      ':1px solid rgba(255,0,80,.65);font:bold 10px sans-serif;color:#fff;text-shadow:0 0 2px #000,0 0 2px #000';
    l.textContent = i; g.appendChild(l);
  }
  document.body.appendChild(g);
}'''


def plan_blurs(duration_s: int | None, blurs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not duration_s:
        raise ValueError('video duration unknown (still processing?): cannot plan a blur')
    if not 1 <= len(blurs) <= MAX_AREAS:
        raise ValueError(f'give 1 to {MAX_AREAS} blur areas')
    out = []
    for i, b in enumerate(blurs, 1):
        x, y, w, h = (float(b[k]) for k in ('x', 'y', 'w', 'h'))
        if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > 100.01 or y + h > 100.01:
            raise ValueError(f'blur #{i}: x, y, w, h are percent of the frame and must stay inside 0..100')
        start = parse_ts(b['start']) if b.get('start') else 0
        end = parse_ts(b['end']) if b.get('end') else duration_s
        if not 0 <= start < end <= duration_s:
            raise ValueError(f'blur #{i}: {fmt_ts(start)}-{fmt_ts(end)} is outside 0:00-{fmt_ts(duration_s)} or empty')
        out.append({'x': x, 'y': y, 'w': w, 'h': h, 'start_s': start, 'end_s': end, 'to_end': end == duration_s,
                    'start': fmt_ts(start, True), 'end': fmt_ts(end, True), 'shape': b.get('shape') or 'rect', 'follow': bool(b.get('follow'))})
    return out


def target_box(frame: dict[str, float], b: dict[str, Any]) -> tuple[float, float, float, float]:
    """Percent -> page pixels (left, top, right, bottom), widened to the smallest area Studio allows, kept in the frame."""
    out = []
    for origin, size, pos, length, least in ((frame['x'], frame['width'], b['x'], b['w'], MIN_PX[0]),
                                             (frame['y'], frame['height'], b['y'], b['h'], MIN_PX[1])):
        lo, hi = origin + size * pos / 100, origin + size * (pos + length) / 100
        if hi - lo < least:
            mid = min(max((lo + hi) / 2, origin + least / 2), origin + size - least / 2)
            lo, hi = mid - least / 2, mid + least / 2
        out.append((lo, hi))
    return out[0][0], out[1][0], out[0][1], out[1][1]


def misfit(got: dict[str, float], want: tuple[float, float, float, float], under: float = 1.5) -> str | None:
    """None when the area covers the target (up to `under` px short) and exceeds it by at most SLACK_PX per side."""
    edges = {'left': want[0] - got['x'], 'top': want[1] - got['y'], 'right': got['x'] + got['width'] - want[2],
             'bottom': got['y'] + got['height'] - want[3]}
    bad = {k: round(v, 1) for k, v in edges.items() if not -under <= v <= SLACK_PX}
    return f'px beyond the target per side: {bad}' if bad else None


async def _frame(s: StudioSession) -> dict[str, Any]:
    f = await s.page.evaluate(FRAME_JS)
    if not f:
        raise StudioError('no video preview in the editor — stopped before save')
    return f


async def _seek(s: StudioSession, sec: int, slack: int = 0) -> dict[str, Any]:
    await _set_time(s, s.page.locator(BSEL['playhead']).first, sec, 'playhead', slack)
    for _ in range(40):
        f = await _frame(s)
        if f['ready'] and abs(f['t'] - sec) < 1.5:
            await s.page.wait_for_timeout(400)
            return f
        await s.page.wait_for_timeout(500)
    raise StudioError(f'the preview did not reach {fmt_ts(sec)} in 20 s — stopped before save')


async def _drag(s: StudioSession, start: tuple[float, float], end: tuple[float, float]) -> None:
    m = s.page.mouse
    await m.move(*start)
    await m.down()
    await m.move((start[0] + end[0]) / 2, (start[1] + end[1]) / 2, steps=6)
    await m.move(*end, steps=6)
    await s.page.wait_for_timeout(150)
    await m.up()
    await s.page.wait_for_timeout(400)


async def _choose(s: StudioSession, sel: str, what: str) -> None:
    loc = s.page.locator(sel).first
    await s.click(loc, what)
    await s.page.wait_for_timeout(500)
    if await loc.get_attribute('aria-checked') != 'true':
        raise StudioError(f'{what}: the option did not get checked — stopped before save')


async def _box(loc: Any) -> dict[str, float]:
    b = await loc.bounding_box()
    if not b:
        raise StudioError('the blur area is not on the preview — stopped before save')
    return b


async def _place(s: StudioSession, frame: dict[str, Any], b: dict[str, Any], what: str) -> None:
    left, top, right, bottom = want = target_box(frame, b)
    area = s.page.locator(BSEL['area']).last
    g = await _box(area)
    await _drag(s, (g['x'] + g['width'] / 2, g['y'] + g['height'] / 2), ((left + right) / 2, (top + bottom) / 2))
    for _ in range(3):
        for side, pos in (('left', left), ('right', right), ('top', top), ('bottom', bottom)):
            h = await _box(s.page.locator(f'{OVERLAY} #drag-{side}').last)
            cx, cy = h['x'] + h['width'] / 2, h['y'] + h['height'] / 2
            to = (pos, cy) if side in ('left', 'right') else (cx, pos)
            if abs(to[0] - cx) + abs(to[1] - cy) > 0.6:
                await _drag(s, (cx, cy), to)
        problem = misfit(await _box(area), want)
        if not problem:
            s.note(f'{what} placed')
            return
    raise StudioError(f'{what}: the area does not match the target, {problem} — stopped before save')


async def _wait_tracking(s: StudioSession, what: str) -> None:
    await s.page.wait_for_timeout(1_500)
    quiet = 0
    for _ in range(FOLLOW_WAIT_S):
        idle = await s.page.locator(BSEL['times']).count() == 2 and not await s.page.locator(BSEL['busy']).count()
        quiet = quiet + 1 if idle else 0
        if quiet >= 2:
            return
        await s.page.wait_for_timeout(1_000)
    raise StudioError(f'{what}: Studio did not finish following the object in {FOLLOW_WAIT_S} s — stopped before save')


async def run_blurs(s: StudioSession, video_id: str, blurs: list[dict[str, Any]], mode: str, duration_s: int) -> dict[str, Any]:
    await s.page.set_viewport_size(VIEWPORT)
    st = await open_editor(s, video_id)
    if st['state'] != 'ready':
        return st
    await _seek(s, 0)
    length = (await _frame(s)).get('length')
    if not length or abs(length - duration_s) > LENGTH_SLACK_S:
        raise StudioError(f'the video is {length} s long in the editor, the plan was made for {duration_s} s: times would '
                          'land elsewhere — stopped before save, make a new plan')
    shots = []
    for i, b in enumerate(blurs, 1):
        what = f'blur #{i}'
        await _seek(s, b['start_s'])
        if i == 1:
            await s.click(SEL['blur'], 'Blur')
        else:
            await s.click(BSEL['add_more'], 'one more blur')
        await s.page.wait_for_timeout(700)
        await s.click(BSEL['custom'], 'custom blur')
        await s.page.locator(BSEL['times']).nth(1).wait_for(timeout=30_000)
        rows = await s.page.locator(BSEL['row']).count()
        if rows != i:
            raise StudioError(f'{what}: the timeline has {rows} blur row(s) — stopped before save')
        await _choose(s, BSEL['fix'], f'{what} fixed position')
        await _choose(s, BSEL[b['shape']], f'{what} {b["shape"]}')
        await _place(s, await _frame(s), b, what)  # the open panel shrinks the preview: measure only now
        if b['follow']:  # before the times: following resets them to the whole stretch where Studio sees the object
            await _choose(s, BSEL['track'], f'{what} follow the object')
            await _wait_tracking(s, what)
        times = s.page.locator(BSEL['times'])
        cur_end = aria_seconds(await times.nth(1).get_attribute('aria-label')) or 0
        order = [(0, b['start_s'], 'start'), (1, b['end_s'], 'end')]
        for k, sec, name in reversed(order) if b['start_s'] >= cur_end else order:
            shown = aria_seconds(await times.nth(k).get_attribute('aria-label'))
            if shown != sec and not (name == 'end' and b['to_end'] and shown is not None and shown >= sec - 1):
                await _set_time(s, times.nth(k), sec, f'{what} {name}', 1 if name == 'end' and b['to_end'] else 0)
        got = [aria_seconds(await times.nth(k).get_attribute('aria-label')) for k in (0, 1)]
        end_ok = got[1] is not None and b['end_s'] - (1 if b['to_end'] else 0) <= got[1] <= b['end_s']
        if got[0] != b['start_s'] or not end_ok:
            raise StudioError(f'{what}: Studio keeps {got[0]}-{got[1]} s, planned {b["start_s"]}-{b["end_s"]} s — stopped before save')
        frame = await _seek(s, (b['start_s'] + b['end_s']) // 2)
        if not b['follow'] and (problem := misfit(await _box(s.page.locator(BSEL['area']).last), target_box(frame, b))):
            raise StudioError(f'{what}: the area moved after placing, {problem} — stopped before save')
        shots.append(await s.screenshot(f'{video_id}-blur{i}'))
    return await _finish(s, video_id, 'blur', mode) | {'blur_screenshots': shots}


async def run_frames(s: StudioSession, video_id: str, at: list[int], grid: bool) -> dict[str, Any]:
    await s.page.set_viewport_size(VIEWPORT)
    st = await open_editor(s, video_id)
    if st['state'] != 'ready':
        return st
    frames = []
    for sec in at:
        f = await _seek(s, sec)
        await s.page.mouse.move(5, 5)
        await s.page.evaluate(GRID_JS, f if grid else None)
        clip = {k: f[k] for k in ('x', 'y', 'width', 'height')}
        frames.append({'at': fmt_ts(sec, True), 'path': await s.screenshot(f'{video_id}-frame-{sec}', clip=clip)})
    return {'state': 'ready', 'frames': frames}
