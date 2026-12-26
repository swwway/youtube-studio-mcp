"""What is in a media file, to the frame. Zero of the timeline = start of the file, as players and ffmpeg count it."""
from __future__ import annotations

import json
import math
import shutil
import subprocess
from bisect import bisect_right
from dataclasses import dataclass, field
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from statistics import median
from typing import Any

from youtube_studio_mcp.core.config import Config
from youtube_studio_mcp.core.timing import EPS_MS, fmt_ms

# a playlist or a «concat» file could pull in any other file or address
SAFE = ['-protocol_whitelist', 'file', '-format_whitelist',
        'mov,matroska,avi,flv,mpeg,mpegts,mp3,wav,flac,ogg,aac,image2,png_pipe,jpeg_pipe,webp_pipe']
RATES = [Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30), Fraction(48), Fraction(50),
         Fraction(60000, 1001), Fraction(60)]
JITTER_S = 0.0025  # Matroska stores whole milliseconds
EPS_S = EPS_MS / 1000
REPACK = 'Save it as .mp4 or .mkv first: ffmpeg -i <file> -crf 16 <new>.mkv'
CONTAINERS = {'mov', 'matroska'}  # the others are searched by a guess and may lack times: a render would show other frames than planned
LEAD_S = 1.0  # read before the wanted frame: a seek may lose the first frames after a keyframe and damages the first sound
HOLE_MIN_S, HOLE_MAX_S = 0.02, 0.1
PICTURES = {'.png', '.jpg', '.jpeg', '.webp', '.bmp'}
ONE_PICTURE = ['-f', 'image2', '-pattern_type', 'none']  # otherwise «100%d.png» is a numbered series


class MediaError(ValueError):
    pass


def complaint(tool: str, err: str, code: int) -> str:
    if "No such filter: 'drawtext'" in err:
        return ('this ffmpeg is built without drawtext and cannot write words on a picture. '
                'On macOS: brew install ffmpeg-full, then put its bin folder first in the PATH of the server')
    return f'{tool}: {err.strip()[-800:] or code}'


def run(args: list[str], timeout: int = 600, cwd: Path | None = None) -> str:
    """stdout of ffmpeg or ffprobe; stderr is added for ffmpeg filters that report there."""
    if not shutil.which(args[0]):
        raise MediaError(f'{args[0]} is not installed: the file tools need ffmpeg 5 or newer')
    try:
        r = subprocess.run(args, capture_output=True, timeout=timeout, cwd=cwd, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise MediaError(f'{args[0]} did not finish in {timeout} s: take a shorter stretch') from None
    err = r.stderr.decode(errors='replace')
    if r.returncode:
        raise MediaError(complaint(args[0], err, r.returncode))
    return r.stdout.decode(errors='replace') + (err if args[0] == 'ffmpeg' else '')


def source(cfg: Config, name: str) -> Path:
    path = Path(name)
    if not path.is_absolute():
        raise MediaError(f'{name}: give an absolute path')
    path = path.resolve()
    if not path.is_file():
        raise MediaError(f'{path}: no such file')
    if cfg.owns(path):
        raise MediaError('refusing to read a file from the credentials directory')
    return path


@dataclass
class Media:
    path: Path
    size_bytes: int
    duration_s: float
    sound_s: float = 0.0  # where the sound ends
    hole_s: float = HOLE_MIN_S  # a longer step in the times of the sound is a hole to fill with silence, a shorter one is jitter
    video: bool = False
    image: bool = False
    audio: bool = False
    width: int = 0  # as shown: rotated, square pixels
    height: int = 0
    fps: Fraction = Fraction(0)
    constant: bool = True
    square: bool = True
    matrix: str = ''
    warnings: list[str] = field(default_factory=list)
    times: list[float] = field(default_factory=list, repr=False)  # when each frame appears, s

    def shown_at(self, t: float) -> int:
        """Number of the frame on the screen at this moment."""
        return max(bisect_right(self.times, t + EPS_S) - 1, 0)

    def phase(self, fps: Fraction) -> Fraction:
        """How far the frames stand off the grid k / fps, s: less than one step. An uneven or another rate has no single answer."""
        if not self.constant or not self.times or abs(self.fps - fps) / fps > Fraction(1, 2500):
            return Fraction(0)
        first = Fraction(self.times[0]).limit_denominator(10 ** 6)
        off = first - math.floor(first * fps + Fraction(1, 20)) / fps
        return off if off > EPS_S else Fraction(0)

    def from_frame(self, n: int) -> tuple[list[str], str]:
        """Input options and a filter that make frame n the first one: from a point halfway between it and the frame before."""
        if not n:
            return [], ''
        at = (self.times[n - 1] + self.times[n]) / 2
        seek = max(at - LEAD_S, 0)
        return (['-ss', f'{seek:.6f}'] if seek else []), f'trim=start={at - seek:.6f},'

    def facts(self) -> dict[str, Any]:
        out: dict[str, Any] = {'file': str(self.path), 'size_bytes': self.size_bytes, 'audio': self.audio}
        if self.image:
            return out | {'image': True, 'width': self.width, 'height': self.height}
        out |= {'duration': fmt_ms(self.duration_s * 1000), 'duration_ms': round(self.duration_s * 1000)}
        if self.video:
            out |= {'width': self.width, 'height': self.height, 'fps': round(float(self.fps), 3), 'frames': len(self.times),
                    'frame_ms': round(1000 / float(self.fps), 2), 'constant_frame_rate': self.constant}
        return out | ({'warnings': self.warnings} if self.warnings else {})


def _fraction(text: str | None, default: Fraction = Fraction(0)) -> Fraction:
    try:
        return Fraction((text or '').replace(':', '/'))
    except (ValueError, ZeroDivisionError):
        return default


def usual_rate(rate: Fraction) -> Fraction:
    near = min(RATES, key=lambda r: abs(r - rate))
    return near if abs(near - rate) / near < Fraction(1, 2500) else rate


def _packets(path: Path, streams: list[int], zero: float) -> list[list[tuple[float, float]]]:
    """For each of the streams: (start, length) of every packet that is shown or heard, s."""
    raw = run(['ffprobe', '-v', 'error', *SAFE, '-show_entries', 'packet=stream_index,pts_time,duration_time,flags', '-of', 'csv=p=0', f'file:{path}'])
    found: dict[str, list[tuple[float, float]]] = {str(n): [] for n in streams}
    for row in (line.split(',') for line in raw.splitlines()):
        if len(row) < 4 or row[0] not in found or 'D' in row[3]:
            continue
        if row[1] in ('', 'N/A'):
            raise MediaError(f'{path.name}: some frames have no time. {REPACK}')
        found[row[0]].append((float(row[1]) - zero, 0.0 if row[2] in ('', 'N/A') else float(row[2])))
    return [sorted(x) for x in found.values()]


def _hear(m: Media, packets: list[tuple[float, float]]) -> None:
    """After a hole all later sound stays behind; with jitter it comes back within a few packets. Filling jitter would tear the sound."""
    m.sound_s = max((t + length for t, length in packets), default=0.0)
    if len(packets) < 3:
        return
    usual = median(b[0] - a[0] for a, b in zip(packets, packets[1:]))
    behind, played = [], 0.0
    for t, length in packets:
        behind.append(t - played)
        played += length or usual
    back = 0.0
    for i in range(0, len(behind), 32):
        high = behind[i]
        for x in behind[i:i + 64]:
            high = max(high, x)
            back = max(back, high - x)
    m.hole_s = min(max(HOLE_MIN_S, back * 1.1 + 0.002), HOLE_MAX_S)
    if m.hole_s > HOLE_MIN_S:
        m.warnings.append(f'the times of the sound jitter by {back * 1000:.0f} ms: the sound may be off the picture by as much')


def probe(path: Path) -> Media:
    """Two hours of video take about 10 s to read: a file that has not changed is read once."""
    stat = path.stat()
    return _probe(path, stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=8)
def _probe(path: Path, mtime_ns: int, size: int) -> Media:
    still = ONE_PICTURE if path.suffix.lower() in PICTURES else []
    data = json.loads(run(['ffprobe', '-v', 'error', *SAFE, *still, '-show_format', '-show_streams', '-of', 'json', f'file:{path}']))
    fmt, streams = data.get('format', {}), data.get('streams', [])
    zero = float(fmt.get('start_time') or 0)
    m = Media(path, size, float(fmt.get('duration') or 0))
    sounds = [s['index'] for s in streams if s.get('codec_type') == 'audio']
    m.audio = bool(sounds)
    v = next((s for s in streams if s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic')), None)
    if not v:
        if not m.audio:
            raise MediaError(f'{path.name}: neither a picture nor a sound')
        _hear(m, _packets(path, sounds[:1], zero)[0])
        m.duration_s = m.sound_s
        return m
    m.video, m.width, m.height, m.matrix = True, int(v['width']), int(v['height']), v.get('color_space') or ''
    sar = _fraction(v.get('sample_aspect_ratio'), Fraction(1)) or Fraction(1)
    if sar != 1:
        m.square, m.width = False, round(m.width * sar)
    turn = next((int(d['rotation']) for d in v.get('side_data_list', []) if 'rotation' in d), 0)
    if turn % 180:
        m.width, m.height = m.height, m.width
    if not still and ('image2' in fmt.get('format_name', '') or fmt.get('format_name', '').endswith('_pipe')):
        raise MediaError(f'{path.name}: a picture must end in {", ".join(sorted(PICTURES))}')
    m.image = bool(still)
    if m.image:
        m.audio = False
        return m
    if not CONTAINERS & set(fmt.get('format_name', '').split(',')):
        raise MediaError(f'{path.name}: {fmt.get("format_long_name") or "this container"} has no exact index of its frames. {REPACK}')
    shown, *heard = _packets(path, [v['index'], *sounds[:1]], zero)
    m.times = [t for t, _ in shown]
    if len(m.times) < 2:
        raise MediaError(f'{path.name}: fewer than two frames with a time')
    mean = (m.times[-1] - m.times[0]) / (len(m.times) - 1)
    # a drift within the jitter from an even step means a constant rate, whatever the header says
    m.constant = all(abs(t - m.times[0] - i * mean) < max(JITTER_S, mean * 0.1) for i, t in enumerate(m.times))
    claimed = _fraction(v.get('r_frame_rate'))
    exact = Fraction(1 / mean).limit_denominator(1001)
    m.fps = usual_rate(exact) if m.constant else (usual_rate(claimed) if 10 <= claimed <= 60 else Fraction(30))
    m.duration_s = m.times[-1] + (float(1 / m.fps) if m.constant else max(mean, shown[-1][1]))
    if m.audio:
        _hear(m, heard[0])
        if m.sound_s - m.duration_s > 0.5:  # less is the padding of the sound to whole packets
            m.duration_s = m.sound_s
    if len(sounds) > 1:
        m.warnings.append(f'{len(sounds)} sound tracks: only the first one is used')
    if not m.constant:
        m.warnings.append('the frame rate varies (screen or phone recording): edits land within half an output frame')
    if v.get('color_transfer') in ('smpte2084', 'arib-std-b67'):
        m.warnings.append('HDR picture: a render makes it SDR without tone mapping, colours will look washed out')
    return m
