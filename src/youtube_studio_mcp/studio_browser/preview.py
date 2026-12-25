"""The preview of Studio Editor: its clock, exact frames, a grid for coordinates.

A Studio time field counts frames in the real frame rate of the video. The moment T behind a typed label is not always
label / fps: on an uploaded file with B-frames or on a video that Studio has already edited it is 24-40 ms later and
drifts. The preview shows T, so it is measured on every video. What Studio does with T was read frame by frame from
saved test videos (25 and 30 fps, December 2026):
  cut   removes the frames with T(start) <= time <  T(end)
  blur  covers  the frames with T(start) <= time <= T(end); an area that follows an object, up to a frame more on each side
"""
from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from youtube_studio_mcp.core.timing import EPS_MS, fmt_ms
from youtube_studio_mcp.studio_browser.session import StudioError, StudioSession

PLAYHEAD = 'ytve-toolbar ytcp-media-timestamp-input input'
# The preview scales with the window; in a small one a blur area cannot be made smaller than about a third of the frame.
VIEWPORT = {'width': 1920, 'height': 1200}
LOAD_WAIT_S = 45
TOL_MS = 0.1  # T is read to the microsecond; a label only «almost» at a frame would leave this frame open
USUAL_FPS = (24, 25, 30, 48, 50, 60)
ARIA_TIME = re.compile(r'(?:(\d+)\s*(?:час|hour)\D*?)?(?:(\d+)\s*(?:мин|minute)\D*?)?(\d+)\s*(?:сек|second)'
                       r'(?:\D*?(\d+)\s*(?:кадр|frame))?', re.I)

FIND_JS = '''const find = r => { for (const e of r.querySelectorAll('*')) {
    if (e.tagName === 'VIDEO' && e.videoWidth && e.offsetWidth) return e;
    if (e.shadowRoot) { const v = find(e.shadowRoot); if (v) return v; } } return null; };
  const v = find(document);'''
FRAME_JS = '() => {' + FIND_JS + '''
  if (!v) return null;
  const b = v.getBoundingClientRect(), k = Math.min(b.width / v.videoWidth, b.height / v.videoHeight);
  const w = v.videoWidth * k, h = v.videoHeight * k;
  return {x: b.x + (b.width - w) / 2, y: b.y + (b.height - h) / 2, width: w, height: h,
          t: v.currentTime, length: v.duration, ready: v.readyState >= 2 && !v.seeking};
}'''
SEEK_JS = 'async t => {' + FIND_JS + '''
  if (!v) return null;
  v.pause();
  if (Math.abs(v.currentTime - t) > 1e-4) await new Promise(done => {
    v.addEventListener('seeked', done, {once: true}); v.currentTime = t; setTimeout(done, 15000); });
  return v.currentTime;
}'''
# the player's own buttons and shade lie over the bottom of the frame
HIDE_CONTROLS = ('ytcp-video-player-controls #toolbar-container, ytcp-video-player-controls #pause-overlay, '
                 'ytcp-video-player-controls #play-overlay { visibility: hidden !important }')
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


def aria_time(label: str | None) -> tuple[int, int] | None:
    """«0 hours 8 minutes 19 seconds 19 frames», «48 minutes 18 seconds», «5 seconds 7 frames» -> (seconds, frames)."""
    m = ARIA_TIME.search(label or '')
    return (int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3)), int(m.group(4) or 0)) if m else None


def label_parts(label: str | None) -> int:
    """How many numbers the time field of this video holds: it names hours from 1 h on and minutes from 1 min on."""
    m = ARIA_TIME.search(label or '')
    return 4 if not m or m.group(1) else 3 if m.group(2) else 2


def studio_label(seconds: int, frames: int = 0, parts: int = 4) -> str:
    """H:MM:SS:FF on a video of 1 h or longer, M:SS:FF on a shorter one, SS:FF under a minute: the field silently misreads the
    other formats, and under 10 min a second digit of the minutes pushes the last digit of the frames out."""
    m, s = divmod(int(seconds), 60)
    if parts == 2:
        return f'{m * 60 + s:02d}:{frames:02d}'
    return f'{m}:{s:02d}:{frames:02d}' if parts == 3 else f'{m // 60}:{m % 60:02d}:{s:02d}:{frames:02d}'


@dataclass
class Clock:
    """The time fields of one video. A label is a whole number of frames since 0:00."""
    fps: int
    parts: int  # numbers in the time field, see label_parts
    length_ms: float
    half_ms: float
    points: list[tuple[int, float]] = field(default_factory=list)  # measured (label, T in ms), ascending

    def text(self, label: int) -> str:
        return studio_label(*divmod(label, self.fps), self.parts)

    def read(self, aria: str | None) -> int | None:
        t = aria_time(aria)
        return None if t is None else t[0] * self.fps + t[1]

    @property
    def last_label(self) -> int:
        return self.frame_at(self.length_ms)

    @property
    def frame_ms(self) -> float:
        """Studio's rate drifts by up to 0.03 % from the true one after an edit; more than that is another rate (29.97)."""
        slope = self._slope(self.points[0], self.points[-1]) if len(self.points) > 1 else 1000 / self.fps
        return 1000 / self.fps if abs(slope * self.fps / 1000 - 1) < 0.0005 else slope

    @staticmethod
    def _slope(a: tuple[int, float], b: tuple[int, float]) -> float:
        return (b[1] - a[1]) / (b[0] - a[0])

    def moment(self, label: int) -> float:
        """T of a label, ms: between the measured points along a straight line."""
        if label <= 0:
            return 0.0
        if len(self.points) < 2:
            return label * 1000 / self.fps + (self.points[0][1] - self.points[0][0] * 1000 / self.fps if self.points else 0)
        i = next((i for i, p in enumerate(self.points[1:-1], 1) if label <= p[0]), len(self.points) - 1)
        a, b = self.points[i - 1], self.points[i]
        return a[1] + (label - a[0]) * self._slope(a, b)

    def nearest(self, ms: float) -> int:
        guess = round(ms * self.fps / 1000)
        for _ in range(3):  # the drift of a long video is more than a few frames
            guess += round((ms - self.moment(guess)) * self.fps / 1000)
        near = [k for k in range(max(guess - 2, 0), guess + 3)]
        return min(near, key=lambda k: abs(self.moment(k) - ms))

    def frame_at(self, ms: float) -> int:
        """Number of the frame that is on the screen at this moment."""
        return int((ms + EPS_MS) / self.frame_ms)

    def frame_start(self, n: int) -> float:
        return n * self.frame_ms

    def first_frame(self, label: int) -> int:
        """The first frame at or after the moment of a label."""
        return max(math.ceil((self.moment(label) - TOL_MS) / self.frame_ms), 0)

    def label_for(self, n: int) -> int:
        """The last label whose moment is not after the start of frame n: with it a cut begins or ends exactly at this frame."""
        if n <= 0:
            return 0
        k = self.nearest(self.frame_start(n)) + 1
        while k > 0 and self.moment(k) > self.frame_start(n) + TOL_MS:
            k -= 1
        return k

    def cover(self, start_ms: float, end_ms: float) -> tuple[int, int]:
        """Labels of a blur which covers every frame shown in [start, end): never less, at most a frame more."""
        first, last = self.frame_at(start_ms), max(self.frame_at(end_ms - 2 * EPS_MS), self.frame_at(start_ms))
        a = self.label_for(first)
        b = self.nearest(self.frame_start(last))
        while self.moment(b) < self.frame_start(last) - TOL_MS:
            b += 1
        return a, max(b, a + 1)

    @property
    def straight(self) -> bool:
        """The measured points lie on a line: every moment between them is known without another look."""
        a, b = self.points[0], self.points[-1]
        return len(self.points) > 2 and all(abs(a[1] + (k - a[0]) * self._slope(a, b) - t) < TOL_MS / 2 for k, t in self.points)

    def describe(self) -> dict[str, Any]:
        return {'fps': round(1000 / self.frame_ms, 3), 'frame_ms': round(self.frame_ms, 1), 'length': fmt_ms(self.length_ms),
                'label_shift_ms': [round(t - k * 1000 / self.fps, 1) for k, t in self.points]}


async def frame(s: StudioSession, wait_s: int = LOAD_WAIT_S) -> dict[str, Any]:
    """Place, moment and length of the preview, once its picture is there."""
    f = None
    for _ in range(wait_s * 4):
        f = await s.page.evaluate(FRAME_JS)
        if f and f['ready']:
            return f
        await s.page.wait_for_timeout(250)
    raise StudioError(f'the preview showed {"no picture" if f else "no video"} in {wait_s} s — stopped before save')


async def _type_label(s: StudioSession, text: str) -> tuple[int, int] | None:
    loc = s.page.locator(PLAYHEAD).first
    await s.type_text(loc, text, 'playhead')
    return aria_time(await loc.get_attribute('aria-label'))


async def _fps(s: StudioSession, parts: int) -> int:
    """The field turns 99 frames into seconds and frames by its own rate. That is a guess: on an edited video the answer is
    1-3 frames less. The rate is the one whose last frame of a second stays as typed and whose next one does not."""
    shown = await _type_label(s, studio_label(0, 99, parts))
    if not shown or not shown[0]:
        raise StudioError(f'the time field shows {shown} for 99 frames: frame rate unknown — stopped before save')
    guess = (99 - shown[1]) / shown[0]
    order = sorted({*(f for f in USUAL_FPS if abs(f - guess) < 4), *(max(round(guess) + d, 2) for d in (0, -1, 1))},
                   key=lambda f: (f not in USUAL_FPS, abs(f - guess)))
    for fps in order:
        if await _type_label(s, studio_label(1, fps - 1, parts)) == (1, fps - 1) and \
                await _type_label(s, studio_label(1, fps, parts)) != (1, fps):
            return fps
    raise StudioError(f'the frame rate of the time field is not one of {order} — stopped before save')


async def go_to(s: StudioSession, clock: Clock, label: int) -> float:
    """Playhead to a label through its field. Returns the moment T that Studio means by it, ms."""
    loc = s.page.locator(PLAYHEAD).first
    text = clock.text(label)
    await s.type_text(loc, text, 'playhead')
    if (got := clock.read(await loc.get_attribute('aria-label'))) != label:
        raise StudioError(f'playhead: Studio shows {got} frames after typing {text} (expected {label}) — stopped before save')
    want, before = label * 1000 / clock.fps, None
    for _ in range(LOAD_WAIT_S * 4):
        f = await frame(s)
        if before == f['t'] and abs(f['t'] * 1000 - want) < 500 + want * 0.0015:
            return f['t'] * 1000 - clock.half_ms if label else 0.0
        before = f['t']
        await s.page.wait_for_timeout(200)
    raise StudioError(f'the preview did not reach {text} — stopped before save')


async def exact(s: StudioSession, clock: Clock, pick: Callable[[], tuple[int, int]]) -> tuple[int, int]:
    """The labels that `pick` chooses by the clock, with the clock measured at these very labels."""
    labels = pick()
    for _ in range(4):
        unknown = [k for k in labels if 0 < k < clock.last_label and k not in dict(clock.points)]
        if clock.straight or not unknown:
            return labels
        for k in unknown:
            clock.points = sorted([*clock.points, (k, await go_to(s, clock, k))])
        labels = pick()
    raise StudioError(f'the clock of the preview does not settle at {[clock.text(k) for k in labels]} — stopped before save')


async def read_clock(s: StudioSession, fine: bool = True) -> Clock:
    """fine=False: the frame rate only, for looking at frames; the moments behind the labels stay rough."""
    loc = s.page.locator(PLAYHEAD).first
    label = await loc.get_attribute('aria-label')
    parts = label_parts(label)
    await _type_label(s, studio_label(0, 0, parts))  # the preview loads only after the playhead is set
    await frame(s)
    fps = await _fps(s, parts)
    await _type_label(s, studio_label(0, 0, parts))
    f, clock = await frame(s), None
    for _ in range(20):
        if f['t'] < 0.2:
            clock = Clock(fps, parts, f['length'] * 1000, f['t'] * 1000)
            break
        await s.page.wait_for_timeout(250)
        f = await frame(s)
    if not clock:
        raise StudioError('the preview does not return to 0:00 — stopped before save')
    async def measure(*labels: int) -> None:
        for k in sorted({k for k in labels if 0 < k < clock.last_label} - dict(clock.points).keys()):
            clock.points = sorted([*clock.points, (k, await go_to(s, clock, k))])
    # the middle goes first: at 29.97 the last label is known only from the measured step
    await measure(fps, clock.last_label // 2)
    last = clock.last_label
    await measure(last - fps, *((last // 4, last * 3 // 4) if fine and f['length'] > 600 else ()))
    s.note(f'clock {clock.describe()}')
    return clock


def check_length(clock: Clock, duration_s: int) -> None:
    """YouTube's API gives the length in whole seconds, rounded up."""
    if not -500 <= duration_s * 1000 - clock.length_ms <= 1100:
        raise StudioError(f'the video is {fmt_ms(clock.length_ms)} long in the editor, the plan was made for {duration_s} s: times '
                          'would land elsewhere — stopped before save, make a new plan')


async def show(s: StudioSession, clock: Clock, n: int) -> dict[str, Any]:
    """Frame number n on the screen, by the clock of the video itself, not by a Studio field."""
    n = min(max(n, 0), max(clock.frame_at(clock.length_ms) - 1, 0))
    await s.page.evaluate(SEEK_JS, (clock.frame_start(n) + clock.frame_ms / 2) / 1000)
    f = await frame(s)
    if clock.frame_at(f['t'] * 1000) != n:
        raise StudioError(f'the preview shows {fmt_ms(f["t"] * 1000)} instead of {fmt_ms(clock.frame_start(n))} — stopped')
    await s.page.wait_for_timeout(150)
    return f | {'n': n}


def clip_of(f: dict[str, Any], area: dict[str, float] | None = None) -> dict[str, float]:
    a = area or {'x': 0, 'y': 0, 'w': 100, 'h': 100}
    return {'x': f['x'] + f['width'] * a['x'] / 100, 'y': f['y'] + f['height'] * a['y'] / 100,
            'width': f['width'] * a['w'] / 100, 'height': f['height'] * a['h'] / 100}


async def bare(s: StudioSession) -> None:
    await s.page.add_style_tag(content=HIDE_CONTROLS)
