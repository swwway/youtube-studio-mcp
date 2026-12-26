"""A render runs in its own process: it goes on when the MCP client closes. `python -m youtube_studio_mcp.media.job FOLDER`."""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from youtube_studio_mcp.core.config import Config
from youtube_studio_mcp.core.timing import fmt_ms
from youtube_studio_mcp.media.probe import MediaError, complaint, probe
from youtube_studio_mcp.media.render import RATE, Plan, command

ID = re.compile(r'^\d{8}-\d{6}-[0-9a-f]{6}$')
KEEP_DAYS = 14
SOUND_SLACK_S = 0.06  # AAC comes in packets of 21 ms


def _write(folder: Path, state: dict[str, Any]) -> None:
    tmp = folder / 'state.tmp'
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    tmp.replace(folder / 'state.json')


def _read(folder: Path) -> dict[str, Any]:
    return json.loads((folder / 'state.json').read_text(encoding='utf-8'))


def _alive(state: dict[str, Any], folder: Path) -> bool:
    """The process of this very job: a number alone may belong to somebody else by now."""
    pid = state.get('pid')
    if not pid:
        return time.time() - state['started'] < 30
    r = subprocess.run(['ps', '-ww', '-o', 'command=', '-p', str(pid)], capture_output=True, text=True)
    return folder.name in r.stdout


def check_output(cfg: Config, name: str) -> Path:
    path = Path(name)
    if not path.is_absolute() or path.suffix.lower() != '.mp4':
        raise MediaError('output: an absolute path that ends in .mp4')
    path = path.parent.resolve() / path.name
    if not path.parent.is_dir():
        raise MediaError(f'{path.parent}: no such folder')
    if path.exists():
        raise MediaError(f'{path} exists: a render never overwrites, choose another name')
    if cfg.owns(path):
        raise MediaError('refusing to write into the credentials directory')
    return path


def start(cfg: Config, plan: Plan, output: Path) -> dict[str, Any]:
    root = cfg.home / 'renders'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for old in [d for d in root.iterdir() if ID.match(d.name)]:
        state = _read(old) if (old / 'state.json').exists() else {}
        if state.get('state') == 'running' and _alive(state, old):
            raise MediaError(f'another render is running: {old.name}. Wait for it or cancel it with file_render_status')
        if time.time() - old.stat().st_mtime > KEEP_DAYS * 86400:
            shutil.rmtree(old)
    used = {c.media.path: c.media for c in plan.clips if not c.media.image}
    share = sum(m.size_bytes * min(sum(c.frames for c in plan.clips if c.media is m) / max(len(m.times), 1), 3) for m in used.values())
    need = int(share * 1.5) + 300 * 1024 ** 2
    if shutil.disk_usage(output.parent).free < need:
        raise MediaError(f'{output.parent}: less than {need // 1024 ** 2} MB free')
    folder = root / f'{time.strftime("%Y%m%d-%H%M%S")}-{secrets.token_hex(3)}'
    folder.mkdir(mode=0o700)
    part = output.with_name(f'.{output.stem}.{folder.name}.part')
    job = {'command': command(plan, folder, part), 'part': str(part), 'output': str(output), 'frames': plan.frames, 'samples': plan.samples,
           'width': plan.width, 'height': plan.height}
    (folder / 'job.json').write_text(json.dumps(job, ensure_ascii=False), encoding='utf-8')
    state = {'state': 'running', 'started': time.time(), 'output': str(output), 'frames': plan.frames}
    _write(folder, state)
    env = os.environ | {'PYTHONPATH': os.pathsep.join(p for p in sys.path if p)}
    with (folder / 'log.txt').open('wb') as log:
        p = subprocess.Popen([sys.executable, '-m', 'youtube_studio_mcp.media.job', str(folder)], stdin=subprocess.DEVNULL, stdout=log,
                             stderr=log, start_new_session=True, env=env)
    _PROCS[folder.name] = p
    return {'job_id': folder.name, 'state': 'running', 'output': str(output)}


_PROCS: dict[str, subprocess.Popen[bytes]] = {}  # reaped in status(), otherwise a finished job stays a zombie


def status(cfg: Config, job_id: str, wait_s: float = 0, cancel: bool = False) -> dict[str, Any]:
    folder = cfg.home / 'renders' / job_id
    if not ID.match(job_id) or not (folder / 'state.json').exists():
        raise MediaError(f'no render {job_id}')
    until = time.time() + (max(wait_s, 15) if cancel else wait_s)
    while True:
        if p := _PROCS.get(job_id):
            p.poll()
        alive = _alive(_read(folder), folder)
        state = _read(folder)  # after the look at the process: a job that has just ended has written its result
        if state['state'] == 'running' and not alive:
            state |= {'state': 'failed', 'error': 'the render process is gone (stopped from outside or out of memory)'}
            Path(json.loads((folder / 'job.json').read_text(encoding='utf-8'))['part']).unlink(missing_ok=True)
            _write(folder, state)
        if state['state'] == 'running' and cancel and state.get('pid'):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(state['pid'], signal.SIGTERM)
            cancel = False
        if state['state'] != 'running' or time.time() >= until:
            break
        time.sleep(0.5)
    out = {'job_id': job_id} | {k: v for k, v in state.items() if k not in ('pid', 'started')}
    if state['state'] == 'running':
        done = _frames_done(folder)
        spent = time.time() - state['started']
        out |= {'frames_done': done, 'percent': round(100 * done / state['frames'], 1),
                'seconds_left': round(spent * (state['frames'] - done) / done) if done else None}
    return out


def _frames_done(folder: Path) -> int:
    try:
        found = re.findall(r'^frame=\s*(\d+)', (folder / 'progress.txt').read_text(), re.M)
    except OSError:
        return 0
    return int(found[-1]) if found else 0


def _verify(job: dict[str, Any], part: Path) -> dict[str, Any]:
    m = probe(part)
    problems = []
    if len(m.times) != job['frames']:
        problems.append(f'{len(m.times)} frames instead of {job["frames"]}')
    if (m.width, m.height) != (job['width'], job['height']):
        problems.append(f'{m.width}x{m.height} instead of {job["width"]}x{job["height"]}')
    if not m.audio:
        problems.append('no sound track')
    elif abs(m.sound_s - job['samples'] / RATE) > SOUND_SLACK_S:
        problems.append(f'the sound is {fmt_ms(m.sound_s * 1000)} long instead of {fmt_ms(job["samples"] * 1000 / RATE)}')
    if problems:
        raise MediaError('the result is not what was planned: ' + '; '.join(problems))
    return {'duration': fmt_ms(m.duration_s * 1000), 'frames': len(m.times), 'fps': round(float(m.fps), 3), 'width': m.width, 'height': m.height,
            'sound': fmt_ms(m.sound_s * 1000), 'size_bytes': m.size_bytes}


def _publish(part: Path, output: Path) -> None:
    try:
        os.link(part, output)  # fails when the name was taken meanwhile; a rename would overwrite
    except FileExistsError:
        raise MediaError(f'{output} appeared during the render: nothing overwritten') from None
    except OSError:  # a disk without hard links
        if output.exists():
            raise MediaError(f'{output} appeared during the render: nothing overwritten') from None
        part.rename(output)


def main(folder: Path) -> int:
    job, state = json.loads((folder / 'job.json').read_text(encoding='utf-8')), _read(folder)
    part, output = Path(job['part']), Path(job['output'])

    def stop(*_: Any) -> None:
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    child = None
    try:
        state['pid'] = os.getpid()  # from here on a cancel can arrive
        _write(folder, state)
        os.nice(19)
        with contextlib.suppress(OSError):  # Linux: if memory runs out, the render goes first
            Path('/proc/self/oom_score_adj').write_text('1000')
        child = subprocess.Popen(job['command'], cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        err = child.communicate()[1].decode(errors='replace')
        if child.returncode:
            raise MediaError(complaint('ffmpeg', err, child.returncode))
        facts = _verify(job, part)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a cancel that comes too late must not deny a finished file
        _publish(part, output)
        state |= {'state': 'done', 'result': facts} | ({'ffmpeg_messages': err.strip()[-800:]} if err.strip() else {})
    except KeyboardInterrupt:
        state |= {'state': 'cancelled'}
    except Exception as e:
        state |= {'state': 'failed', 'error': f'{type(e).__name__}: {e}'}
    finally:
        if child and child.poll() is None:
            child.kill()
            child.wait()
        part.unlink(missing_ok=True)
    state['took_s'] = round(time.time() - state['started'], 1)
    _write(folder, state)
    return 0 if state['state'] == 'done' else 1


if __name__ == '__main__':
    sys.exit(main(Path(sys.argv[1])))
