"""One video file from many pieces. Everything is counted in frames of the output rate; sound is cut to the sample.

A clip is laid on a grid of output frames that starts at the zero of its file. With the rate of the source kept (the
default) a grid frame is a source frame; otherwise it is the nearest one, so an edge is off by half a frame at most.
"""
from __future__ import annotations

import math
import re
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from youtube_studio_mcp.core.timing import fmt_ms, merge_spans, nearest, parse_ms
from youtube_studio_mcp.media.probe import EPS_S, LEAD_S, ONE_PICTURE, SAFE, Media, MediaError, run

RATE = 48000
ARGUMENT_MAX = 100_000  # Linux takes 128 KB in one argument
JOIN_FADE = 240  # samples, 5 ms: a cut through a loud sound clicks without it
# A cell of a blur is wider than a letter: digits under a cell of their own size can be computed back.
CELL_MIN, CELL_SHARE, FRAME_SHARE = 16, 1.5, 12
PRESETS = {'high': ('18', 'medium'), 'normal': ('20', 'veryfast'), 'draft': ('30', 'ultrafast')}


@dataclass
class Clip:
    media: Media
    pieces: list[tuple[int, int]]  # kept frames [first, end) of the grid
    blurs: list[dict[str, Any]]
    volume_db: float
    mute: bool
    phase: Fraction = Fraction(0)  # frame n of the grid is the source at n / fps + phase

    @property
    def frames(self) -> int:
        return sum(b - a for a, b in self.pieces)


@dataclass
class Plan:
    clips: list[Clip]
    fps: Fraction
    width: int
    height: int
    fit: str
    texts: list[dict[str, Any]]
    music: dict[str, Any] | None
    fade_in: int
    fade_out: int
    quality: str

    @property
    def frames(self) -> int:
        return sum(c.frames for c in self.clips)

    @property
    def samples(self) -> int:
        return self.at_sample(self.frames)

    def at_sample(self, frame: int) -> int:
        return round(frame * RATE / self.fps)

    def ms(self, frame: int) -> float:
        return float(frame * 1000 / self.fps)

    def describe(self) -> dict[str, Any]:
        rows, look, out = [], set(), 0
        for i, c in enumerate(self.clips, 1):
            for a, b in c.pieces:
                seen = [(max(x['first'], a), min(x['last'] + 1, b)) for x in c.blurs]
                look |= {out + n - a + d for x, y in seen if x < y for n in (x, y) for d in (-1, 0)}
                row = {'clip': i, 'file': c.media.path.name, 'at': fmt_ms(self.ms(out))}
                if not c.media.image:
                    off = float(c.phase * 1000)
                    row |= {'source_start': fmt_ms(self.ms(a) + off), 'source_end': fmt_ms(self.ms(b) + off)}
                out += b - a
                rows.append(row | {'until': fmt_ms(self.ms(out))})
                look |= {out - 1, out} if out < self.frames else set()
        hidden = [{'clip': i, 'first_hidden_frame': fmt_ms(b['from_ms']), 'last_hidden_frame': fmt_ms(b['to_ms'])}
                  for i, c in enumerate(self.clips, 1) for b in c.blurs]
        return {'duration': fmt_ms(self.ms(self.frames)), 'frames': self.frames, 'fps': round(float(self.fps), 3), 'width': self.width,
                'height': self.height, 'timeline': rows, 'check_at': [fmt_ms(self.ms(n)) for n in sorted(look) if 0 <= n < self.frames]} | (
                {'blurs_exact_source_time': hidden} if hidden else {})


def _even(n: float) -> int:
    return max(2 * round(n / 2), 2)


def _box(m: Media, b: dict[str, Any], x: float, y: float) -> tuple[int, int, int, int]:
    """Percent -> pixels, outwards to even numbers: half of the picture's colours are stored."""
    wide, high = m.width // 2 * 2, m.height // 2 * 2
    x0, y0 = math.floor(wide * x / 200 + 1e-6) * 2, math.floor(high * y / 200 + 1e-6) * 2
    x1 = min(math.ceil(wide * (x + b['w']) / 200 - 1e-6) * 2, wide)
    y1 = min(math.ceil(high * (y + b['h']) / 200 - 1e-6) * 2, high)
    return x0, y0, max(x1 - x0, 2), max(y1 - y0, 2)


def _hidden(m: Media, start: int, end: int | None, fps: Fraction, last: int) -> dict[str, Any]:
    """Grid frames [first, stop) that show any source frame seen between start and end; what lies on the border between two is hidden."""
    if m.image:
        first, stop = math.floor(start * fps / 1000 + Fraction(1, 20)), last if end is None else math.ceil(end * fps / 1000 - Fraction(1, 20))
        return {'first': first, 'stop': min(stop, last), 'from_ms': float(first * 1000 / fps), 'to_ms': float((min(stop, last) - 1) * 1000 / fps)}
    a, off = m.shown_at(start / 1000), float(m.phase(fps))
    b = len(m.times) - 1 if end is None else max(m.shown_at(end / 1000 - 2 * EPS_S), a)
    first = math.floor((m.times[a] - off) * fps + 0.45) if a else 0
    stop = math.ceil((m.times[b + 1] - off) * fps - 0.45) if b + 1 < len(m.times) else last
    return {'first': first, 'stop': min(max(stop, first + 1), last), 'from_ms': m.times[a] * 1000, 'to_ms': m.times[b] * 1000}


def _blurs(m: Media, given: list[dict[str, Any]], fps: Fraction, last: int) -> list[dict[str, Any]]:
    out, off = [], m.phase(fps)
    for i, b in enumerate(given, 1):
        name = f'{m.path.name}, blur #{i}'
        for p in [b, *(b.get('path') or [])]:
            if p['x'] < 0 or p['y'] < 0 or p['x'] + b['w'] > 100.01 or p['y'] + b['h'] > 100.01:
                raise MediaError(f'{name}: x, y, w, h are percent of the frame and must stay inside 0..100')
        start = parse_ms(b['start']) if b.get('start') else 0
        end = parse_ms(b['end']) if b.get('end') else None
        whole = last * 1000 / fps + off * 1000
        hidden = _hidden(m, start, end, fps, last)
        if start >= whole or (end is not None and end <= start) or hidden['first'] >= hidden['stop']:
            raise MediaError(f'{name}: {b.get("start") or "0:00"} - {b.get("end") or "end"} is empty or outside of the file')
        path = sorted((nearest((Fraction(parse_ms(p['at']), 1000) - off) * fps), p['x'], p['y']) for p in b.get('path') or [])
        if len({p[0] for p in path}) < len(path):
            raise MediaError(f'{name}: two points of the path are at the same frame')
        out.append(b | hidden | {'last': hidden['stop'] - 1, 'points': path})
    return out


def _clip(m: Media, c: dict[str, Any], fps: Fraction, i: int) -> Clip:
    name = f'clip #{i} ({m.path.name})'
    if m.image:
        if not c.get('duration_ms'):
            raise MediaError(f'{name}: a picture needs duration_ms')
        if c.get('start') or c.get('end') or c.get('cuts'):
            raise MediaError(f'{name}: start, end and cuts are for videos')
        n = max(nearest(c['duration_ms'] * fps / 1000), 1)
        return Clip(m, [(0, n)], _blurs(m, c.get('blurs') or [], fps, n), 0.0, True)
    if not m.video:
        raise MediaError(f'{name}: no picture in the file; sound alone goes to music')
    if c.get('duration_ms'):
        raise MediaError(f'{name}: duration_ms is for pictures; give start and end')
    whole = round(m.duration_s * 1000)
    start, end = parse_ms(c['start']) if c.get('start') else 0, parse_ms(c['end']) if c.get('end') else whole
    if not 0 <= start < end <= whole + 1:
        raise MediaError(f'{name}: {fmt_ms(start)} - {fmt_ms(end)} is empty or outside of the file ({fmt_ms(whole)})')
    off = m.phase(fps)
    limit = round((Fraction(m.duration_s).limit_denominator(10 ** 6) - off) * fps)

    def grid(ms: int) -> int:
        return min(max(nearest((Fraction(ms, 1000) - off) * fps), 0), limit)
    cuts = [(parse_ms(x['start']), parse_ms(x['end'])) for x in c.get('cuts') or []]
    for s, e in cuts:
        if not start <= s < e <= end:
            raise MediaError(f'{name}: the cut {fmt_ms(s)} - {fmt_ms(e)} is empty or outside of the clip')
        if (e - s) * fps < 1000 - fps or grid(s) == grid(e):  # the times are rounded to 1 ms
            raise MediaError(f'{name}: the cut {fmt_ms(s)} - {fmt_ms(e)} is shorter than one frame ({float(1000 / fps):.1f} ms)')
    pieces, at = [], grid(start)
    for a, b in merge_spans([(grid(s), grid(e)) for s, e in cuts]):
        if a > at:
            pieces.append((at, a))
        at = max(at, b)
    if grid(end) > at:
        pieces.append((at, grid(end)))
    if not pieces:
        raise MediaError(f'{name}: nothing is left after the cuts')
    return Clip(m, pieces, _blurs(m, c.get('blurs') or [], fps, limit), c.get('volume_db') or 0.0, bool(c.get('mute')) or not m.audio, off)


def plan_render(media: dict[str, Media], clips: list[dict[str, Any]], *, texts: list[dict[str, Any]] | None = None,
                music: dict[str, Any] | None = None, size: str | None = None, fit: str = 'contain', fps: float | None = None,
                fade_in_ms: int = 0, fade_out_ms: int = 0, quality: str = 'normal') -> Plan:
    if not clips:
        raise MediaError('give at least one clip')
    lead = next((media[c['file']] for c in clips if media[c['file']].video and not media[c['file']].image), None)
    rate = Fraction(fps).limit_denominator(1001) if fps else (lead.fps if lead else Fraction(30))
    if fps:
        near = min((Fraction(24000, 1001), Fraction(30000, 1001), Fraction(60000, 1001)), key=lambda r: abs(float(r) - fps))
        rate = near if abs(float(near) - fps) < 0.01 else rate
    first = media[clips[0]['file']] if not lead else lead
    wide, high = (int(x) for x in size.split('x')) if size else (first.width, first.height)
    plan = Plan([_clip(media[c['file']], c, rate, i) for i, c in enumerate(clips, 1)], rate, _even(wide), _even(high), fit, [], None,
                nearest(fade_in_ms * rate / 1000), nearest(fade_out_ms * rate / 1000), quality)
    if plan.frames < 2:
        raise MediaError('the result would be a single frame: a video needs two or more')
    if plan.fade_in + plan.fade_out > plan.frames:
        raise MediaError('the fades are longer than the video')
    for i, t in enumerate(texts or [], 1):
        a = nearest(parse_ms(t['start']) * rate / 1000) if t.get('start') else 0
        b = nearest(parse_ms(t['end']) * rate / 1000) if t.get('end') else plan.frames
        if not 0 <= a < b <= plan.frames:
            raise MediaError(f'text #{i} is empty or outside of the result ({fmt_ms(plan.ms(plan.frames))})')
        plan.texts.append(t | {'first': a, 'last': b - 1})
    if music:
        if not media[music['file']].audio:
            raise MediaError('the music file has no sound')
        plan.music = music | {'media': media[music['file']]}
    return plan


# ---------------- the graph ----------------
def _along(points: list[tuple[int, float, float]], k: int, axis: int, size: int, box: int, fps: Fraction) -> str:
    """Position over time along straight lines between the points, before the first and after the last one unmoved. By the time of
    the frame: filters disagree whether their first frame is number 0 or 1."""
    def px(p: tuple[int, float, float]) -> float:
        return min(max(size * p[axis] / 100, 0), size - box)
    n = f'round(t*{fps})'
    parts = [f'{px(points[0]):.2f}', *(f'{px(p):.2f}+({n}-({p[0] - k}))*({(px(q) - px(p)) / (q[0] - p[0]):.6f})' for p, q in zip(points, points[1:])),
             f'{px(points[-1]):.2f}']

    def choose(lo: int, hi: int) -> str:
        """Halving: ffmpeg refuses an expression nested or chained about 100 deep."""
        if lo == hi:
            return parts[lo]
        mid = (lo + hi) // 2
        return f'if(lt({n},{points[mid][0] - k}),{choose(lo, mid)},{choose(mid + 1, hi)})'
    return f'2*floor(({choose(0, len(points))})/2)'


def _hide(style: str, w: int, h: int, frame_h: int) -> str:
    if style == 'solid':
        return 'drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill'
    cell = max(min(min(w, h) / CELL_SHARE, frame_h / FRAME_SHARE), CELL_MIN)
    small = f'scale={max(round(w / cell), 1)}:{max(round(h / cell), 1)}:flags=area'
    return f'{small},scale={w}:{h}:flags={"neighbor" if style == "pixels" else "bicubic"}'


def _colours(m: Media) -> str:
    if m.matrix not in ('', 'unknown', 'reserved') and not m.image:
        return ''
    return f':in_color_matrix={"bt709" if m.image or m.height >= 720 else "bt601"}'


def _picture(plan: Plan, c: Clip, i: int, k: int) -> list[str]:
    m, f = c.media, plan.fps
    end = c.pieces[-1][1] - k
    shift = f'setpts=PTS-{float(c.phase):.6f}/TB,' if c.phase else ''
    grid = f'{shift}fps={f}:start_time=0,tpad=stop=-1:stop_mode=clone,trim=end_frame={end}'
    planes = 'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p' if m.image else 'format=yuv420p'
    square = '' if m.square else f'scale={m.width}:{m.height},'
    lines, now = [f'[{i}:V:0]{grid},{square}setsar=1,crop=trunc(iw/2)*2:trunc(ih/2)*2:0:0,{planes}[p{i}_0]'], f'p{i}_0'
    for j, b in enumerate(c.blurs):
        if b['last'] < k or b['first'] >= c.pieces[-1][1]:
            continue
        x, y, w, h = _box(m, b, b['x'], b['y'])
        px, py = str(x), str(y)
        if b['points']:
            wide, high = m.width // 2 * 2, m.height // 2 * 2
            px, py = _along(b['points'], k, 1, wide, w, f), _along(b['points'], k, 2, high, h, f)
        nxt = f'p{i}_{j + 1}'
        lines.append(f"[{now}]split[{nxt}a][{nxt}b]")
        lines.append(f"[{nxt}b]crop={w}:{h}:'{px}':'{py}',{_hide(b.get('style') or 'blur', w, h, m.height)}[{nxt}c]")
        lines.append(f"[{nxt}a][{nxt}c]overlay=x='{px}':y='{py}':eval=frame:enable='between(n,{b['first'] - k},{b['last'] - k})'[{nxt}]")
        now = nxt
    keep = '+'.join(f'between(n,{a - k},{b - 1 - k})' for a, b in c.pieces)
    wh = f'{plan.width}:{plan.height}'
    side = 'decrease' if plan.fit == 'contain' else 'increase'
    fitted = f'pad={wh}:(ow-iw)/2:(oh-ih)/2' if plan.fit == 'contain' else f'crop={wh}'
    lines.append(f"[{now}]select='{keep}',setpts=N/({f}*TB),scale={wh}:force_original_aspect_ratio={side}:force_divisible_by=2"
                 f"{_colours(m)}:out_color_matrix=bt709:out_range=tv,{fitted},setsar=1,format=yuv420p[v{i}]")
    return lines


def _even_sound(m: Media) -> str:
    """By default ffmpeg leaves holes under 0.1 s out, and everything after them sounds too early."""
    return f'aresample={RATE}:async=1:min_hard_comp={m.hole_s:.3f}:first_pts=0,aformat=sample_fmts=fltp:channel_layouts=stereo'


def _sound(plan: Plan, c: Clip, i: int, k: int, out: int) -> tuple[list[str], int]:
    """Pieces as long as their frames, counted from the start of the result: rounding never adds up."""
    lines, labels = [], []
    if not c.mute:
        labels_in = ''.join(f'[s{i}_{j}]' for j in range(len(c.pieces)))
        ahead = round(c.phase * RATE)
        whole = plan.at_sample(c.pieces[-1][1]) - plan.at_sample(k) + ahead + 1
        # the silence goes before the split: a piece after the end of the sound would get none
        lines.append(f'[{i}:a:0]{_even_sound(c.media)},'
                     f'volume={c.volume_db}dB,apad=whole_len={whole},asplit={len(c.pieces)}{labels_in}')
    for j, (a, b) in enumerate(c.pieces):
        count = plan.at_sample(out + b - a) - plan.at_sample(out)
        out += b - a
        if c.mute:
            chain = f'anullsrc=r={RATE}:cl=stereo,atrim=end_sample={count},aformat=sample_fmts=fltp'
        else:
            s, fade = plan.at_sample(a) - plan.at_sample(k) + ahead, min(JOIN_FADE, count // 4)
            chain = (f'[s{i}_{j}]atrim=start_sample={s}:end_sample={s + count},asetpts=N/SR/TB,'
                     f'afade=t=in:ns={fade},afade=t=out:ss={count - fade}:ns={fade}')
        lines.append(f'{chain}[a{i}_{j}]')
        labels.append(f'[a{i}_{j}]')
    lines.append(f'{"".join(labels)}concat=n={len(labels)}:v=0:a=1[a{i}]')
    return lines, out


def _font(folder: Path) -> str:
    """A bold sans of this computer, copied next to the graph: its path needs no escaping then."""
    if shutil.which('fc-match'):
        found = subprocess.run(['fc-match', '-f', '%{file}', 'sans:bold'], capture_output=True, text=True).stdout
        if Path(found).is_file():
            shutil.copyfile(found, folder / 'font')
            return 'fontfile=font'
    return 'font=Sans'


def _texts(plan: Plan, folder: Path) -> str:
    """The words go through files: nothing in them can become a part of the graph."""
    parts, font = [], _font(folder) if plan.texts else ''
    for i, t in enumerate(plan.texts):
        rows = t['text'].splitlines() or ['']
        px = max(round(plan.height * (t.get('size') or 6) / 100), 8)
        for j, row in enumerate(rows):
            (folder / f'text{i}_{j}.txt').write_text(row, encoding='utf-8')
            y = f'h*{t.get("y", 85)}/100-{px * 1.3 * len(rows) / 2:.1f}+{px * 1.3 * j:.1f}'
            box = f':box=1:boxcolor=black@0.55:boxborderw={max(px // 4, 2)}' if t.get('box', True) else f':borderw={max(px // 14, 1)}'
            color = (t.get('color') or 'white').replace('#', '0x')
            parts.append(f"drawtext={font}:textfile=text{i}_{j}.txt:expansion=none:fontsize={px}:fontcolor={color}"
                         f"{box}:x='w*{t.get('x', 50)}/100-text_w/2':y='{y}':enable='between(n,{t['first']},{t['last']})'")
    return ''.join(f',{p}' for p in parts)


def graph_option(version: str) -> str:
    """How to read the graph from a file: ffmpeg 7 brought a new spelling, a later one dropped the old."""
    major = re.match(r'ffmpeg version n?(\d+)\.', version)
    return '-filter_complex_script' if major and int(major[1]) < 7 else '-/filter_complex'


def command(plan: Plan, folder: Path, output: Path) -> list[str]:
    """ffmpeg arguments, to be run inside `folder`."""
    inputs, graph, out, f = [], [], 0, plan.fps
    for i, c in enumerate(plan.clips):
        m, first, end = c.media, c.pieces[0][0], c.pieces[-1][1]
        if m.image:
            k = 0
            inputs += [*SAFE, *ONE_PICTURE, '-loop', '1', '-framerate', str(f), '-t', f'{float((end + 2) / f):.6f}']
        else:
            shown, lead = math.floor(m.times[m.shown_at(float(first / f + c.phase))] * f), math.ceil(LEAD_S * f)
            k = max(min(first, shown) - lead, 0)
            inputs += [*SAFE, *(['-ss', f'{float(k / f):.6f}'] if k else []), '-t', f'{float((end - k + lead) / f):.6f}']
        inputs += ['-i', f'file:{m.path}']
        graph += _picture(plan, c, i, k)
        lines, out = _sound(plan, c, i, k, out)
        graph += lines
    n = len(plan.clips)
    fades = (f',fade=t=in:s=0:n={plan.fade_in}' if plan.fade_in else '') + (
        f',fade=t=out:s={plan.frames - plan.fade_out}:n={plan.fade_out}' if plan.fade_out else '')
    joined = ''.join(f'[v{i}]' for i in range(n))
    graph.append(f'{joined}concat=n={n}:v=1:a=0,setpts=N/({f}*TB){_texts(plan, folder)}{fades},format=yuv420p[v]')
    after = (f',afade=t=in:ns={plan.at_sample(plan.fade_in)}' if plan.fade_in else '') + (
        f',afade=t=out:ss={plan.samples - plan.at_sample(plan.fade_out)}:ns={plan.at_sample(plan.fade_out)}' if plan.fade_out else '')
    speech = ''.join(f'[a{i}]' for i in range(n)) + f'concat=n={n}:v=0:a=1'
    if plan.music:
        start = parse_ms(plan.music['start']) if plan.music.get('start') else 0
        inputs += [*SAFE, '-stream_loop', '-1', '-i', f'file:{plan.music["path"]}']
        s = round(start * RATE / 1000)
        graph.append(f'{speech}[speech]')
        graph.append(f'[{n}:a:0]{_even_sound(plan.music["media"])},'
                     f'atrim=start_sample={s}:end_sample={s + plan.samples},asetpts=PTS-STARTPTS,volume={plan.music.get("volume_db", -18)}dB[music]')
        graph.append(f'[speech][music]amix=inputs=2:duration=first:normalize=0{after}[a]')
    else:
        graph.append(f'{speech}{after}[a]')
    crf, preset = PRESETS[plan.quality]
    whole = ['-filter_complex', ';'.join(graph)]
    if len(whole[1]) > ARGUMENT_MAX:
        (folder / 'graph.txt').write_text(whole[1], encoding='utf-8')
        whole = [graph_option(run(['ffmpeg', '-version'])), 'graph.txt']
    return ['ffmpeg', '-hide_banner', '-nostdin', '-n', '-v', 'error', '-progress', 'progress.txt', *inputs, *whole,
            '-map', '[v]', '-map', '[a]', '-r', str(f), '-c:v', 'libx264', '-crf', crf, '-preset', preset, '-pix_fmt', 'yuv420p',
            '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-color_range', 'tv',
            '-c:a', 'aac', '-b:a', '192k', '-ar', str(RATE), '-movflags', '+faststart', '-map_metadata', '-1', '-f', 'mp4', f'file:{output}']
