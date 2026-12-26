"""Files as recorders really write them: another container, a late start, sound shorter than the picture, two sound tracks."""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from clips import Files, W, beeps, ffmpeg, make, numbers, pixels
from fakes import call_tool

from youtube_studio_mcp.media import job
from youtube_studio_mcp.media.probe import MediaError, probe


class Sources(Files):
    # ---- containers
    def test_containers_without_an_index_of_frames_are_refused(self) -> None:
        """A seek in them lands on the next keyframe and AVI lacks times: the render would show other frames and call it done."""
        for name in ('rec.ts', 'rec.flv', 'rec.avi'):
            path = make(self.dir / name, seconds=2)
            with self.subTest(name):
                self.refused([{'file': str(path), 'start': '0:01'}], '.mp4 or .mkv')
                self.assertTrue(call_tool('file_inspect', {'file': str(path), 'at': ['0:01']}).is_error)

    def test_seek_into_an_open_group_of_frames(self) -> None:
        src = make(self.dir / 'open.mp4', extra=('-x264-params', 'open-gop=1:keyint=50:min-keyint=50:scenecut=0:bframes=3'))
        for start in ('0:01.920', '0:02', '0:03.960'):
            self.out.unlink(missing_ok=True)
            first = round(sum(float(x) * y for x, y in zip(start.split(':'), (60, 1))) * 25)
            self.make_video([{'file': str(src), 'start': start, 'end': '0:05'}])
            self.assertEqual(numbers(self.out), list(range(first, 125)))
            shot = call_tool('file_inspect', {'file': str(src), 'at': [start], 'grid': False}).structured_content['frames_taken'][0]
            self.assertEqual(numbers(Path(shot['path'])), [first])

    # ---- time that does not begin at zero
    def test_late_start_is_not_counted_as_length(self) -> None:
        for name in ('late.mkv', 'late.mp4'):
            src = self.dir / name
            ffmpeg('-i', str(self.main), '-c', 'copy', '-output_ts_offset', '5', str(src))
            with self.subTest(name):
                self.assertAlmostEqual(probe(src).duration_s, 8.0, delta=0.03)
                self.out.unlink(missing_ok=True)
                self.make_video([{'file': str(src), 'start': '0:06'}])
                self.assertEqual(numbers(self.out)[-1], 199)
                self.assertAlmostEqual(len(numbers(self.out)), 50, delta=1)

    def test_picture_that_starts_inside_a_frame_keeps_its_exact_times(self) -> None:
        """The picture is 21 ms behind the sound: the grid is laid on the frames, not between them."""
        src = self.dir / 'shifted.mkv'
        ffmpeg('-i', str(self.main), '-itsoffset', '0.021', '-i', str(self.main), '-map', '1:v', '-map', '0:a', '-c:v', 'copy',
               '-c:a', 'pcm_s16le', str(src))
        self.assertAlmostEqual(probe(src).times[0], 0.021, delta=0.0015)
        plan = self.make_video([{'file': str(src), 'start': '0:01.021', 'end': '0:04.021', 'blurs': [
            {'x': 0, 'y': 50, 'w': 100, 'h': 50, 'start': '0:02.021', 'end': '0:03.021', 'style': 'solid'}]}], quality='high')
        self.assertEqual(plan['blurs_exact_source_time'], [{'clip': 1, 'first_hidden_frame': '0:00:02.021', 'last_hidden_frame': '0:00:02.981'}])
        self.assertEqual(plan['timeline'][0]['source_start'], '0:00:01.021')
        got = pixels(self.out)
        dark = [i for i, f in enumerate(got) if max(f[W * 80:W * 81]) < 40 or (f[W * 80 + 8] < 40 and max(f[W * 70:W * 71]) < 40)]
        self.assertEqual(dark, list(range(25, 50)))
        self.assertEqual([n for i, n in enumerate(numbers(self.out)) if i not in dark], [*range(25, 50), *range(75, 100)])
        for beep, exp in zip(beeps(self.out), (0, 979, 1979, 2979), strict=True):  # still 21 ms before the picture it had; the first is half over
            self.assertAlmostEqual(beep, exp, delta=2)

    # ---- sound
    def test_sound_shorter_than_the_picture_becomes_silence(self) -> None:
        src = self.dir / 'short-sound.mp4'
        ffmpeg('-i', str(self.main), '-c', 'copy', '-t', '3', '-vn', str(self.dir / 'three.m4a'))
        ffmpeg('-i', str(self.main), '-i', str(self.dir / 'three.m4a'), '-map', '0:v', '-map', '1:a', '-c', 'copy', str(src))
        self.assertAlmostEqual(probe(src).sound_s, 3, delta=0.05)
        self.make_video([{'file': str(src), 'start': '0:04', 'end': '0:06'}, {'file': str(src), 'start': '0:01', 'end': '0:07',
                         'cuts': [{'start': '0:02', 'end': '0:04'}]}, {'file': str(self.main), 'end': '0:02'}])
        self.assertEqual(numbers(self.out), [*range(100, 150), *range(25, 50), *range(100, 175), *range(0, 50)])
        for beep, exp in zip(beeps(self.out), (2000, 6000, 7000), strict=True):
            self.assertAlmostEqual(beep, exp, delta=2)
        self.assertAlmostEqual(probe(self.out).sound_s, 8, delta=0.03)

    def test_result_with_a_sound_of_another_length_is_not_called_done(self) -> None:
        short = self.dir / 'bad.mp4'
        ffmpeg('-i', str(self.main), '-c:v', 'copy', '-af', 'atrim=end=1', str(short))
        with self.assertRaisesRegex(MediaError, 'the sound is'):
            job._verify({'frames': 200, 'width': 192, 'height': 108, 'samples': 8 * 48000}, short)

    def test_second_sound_track_is_named(self) -> None:
        src = self.dir / 'two.mkv'
        ffmpeg('-i', str(self.main), '-map', '0:v', '-map', '0:a', '-map', '0:a', '-c', 'copy', str(src))
        self.assertIn('2 sound tracks', ' '.join(call_tool('file_inspect', {'file': str(src)}).structured_content['warnings']))

    def test_fragmented_file_keeps_sound_with_its_picture(self) -> None:
        """Recorders write mp4 in fragments: its first sound packet stands alone, 59 ms before the rest."""
        for flags in ('frag_keyframe+default_base_moof', 'frag_keyframe+empty_moov+default_base_moof'):
            src = make(self.dir / 'frag.mp4', extra=('-movflags', flags, '-g', '60'))
            for clip in ({'end': '0:04'}, {'start': '0:01.480', 'end': '0:04.480'}, {'start': '0:03.500', 'end': '0:06.500'}):
                with self.subTest(flags=flags, clip=clip):
                    self.out.unlink(missing_ok=True)
                    self.make_video([{'file': str(src)} | clip])
                    shown = numbers(self.out)
                    for beep in beeps(self.out):
                        if beep > 200:  # not the first one: a clip may cut it in half, and frame 0 is shown before its time
                            at = next(i for i, n in enumerate(shown) if n % 25 == 0 and abs(i * 40 - beep) < 500)
                            self.assertAlmostEqual(beep, at * 40, delta=2)

    def test_jitter_of_the_sound_is_not_torn_and_a_hole_is_filled(self) -> None:
        """Both are steps in the times of the packets: with jitter the sound comes back at once, after a hole it stays behind."""
        def quiet(path: Path) -> int:
            raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-ac', '1', '-ar', '48000', '-f', 's16le', '-'], check=True, capture_output=True).stdout
            loud = [abs(int.from_bytes(raw[i:i + 2], 'little', signed=True)) > 300 for i in range(0, len(raw), 2)][4800:-4800]
            return sum(not any(loud[i:i + 48]) for i in range(0, len(loud), 48))  # whole ms of silence inside a steady tone
        tone, jitter = self.dir / 'tone.mkv', self.dir / 'jitter.mkv'
        ffmpeg('-i', str(self.main), '-f', 'lavfi', '-i', 'sine=f=440:r=48000:d=8', '-map', '0:v', '-map', '1:a', '-c:v', 'copy', '-af', 'volume=12dB',
               '-c:a', 'pcm_s16le', str(tone))
        for name, late in (('alternating', "if(mod(floor(N/1024),2),720,-720)"), ('random', "1440*(random(0)-0.5)")):
            ffmpeg('-i', str(tone), '-af', f"asettb=1/48000,asetnsamples=1024,asetpts='PTS+720+{late}'", '-c:v', 'copy', '-c:a', 'pcm_s16le', str(jitter))
            for more in ({}, {'music': {'file': str(jitter), 'volume_db': 0}}):
                with self.subTest(name, music=bool(more)):
                    self.out.unlink(missing_ok=True)
                    plan = self.make_video([{'file': str(jitter), 'start': '0:02', 'mute': bool(more)}], **more)
                    self.assertEqual(quiet(self.out), 0)
                    self.assertIn('jitter', ' '.join(plan['warnings']))
        hole = self.dir / 'hole.mkv'
        for ms in (30, 60, 150):
            self.out.unlink(missing_ok=True)
            ffmpeg('-i', str(self.main), '-af', f"asettb=1/48000,asetnsamples=480,asetpts='PTS+if(gte(PTS,168000),{ms * 48},0)'", '-c:v', 'copy',
                   '-c:a', 'pcm_s16le', str(hole))
            self.make_video([{'file': str(hole), 'end': '0:06'}])
            for beep, exp in zip(beeps(self.out), (0, 1000, 2000, 3000, 4000 + ms, 5000 + ms), strict=True):
                self.assertAlmostEqual(beep, exp, delta=2)

    # ---- cuts and blurs between two frames
    def test_cut_shorter_than_a_frame_is_refused(self) -> None:
        for start, end in (('0:01.002', '0:01.012'), ('0:01.019', '0:01.021'), ('0:01.000', '0:01.019')):
            self.refused([{'file': str(self.main), 'cuts': [{'start': start, 'end': end}]}], 'shorter than one frame')
        self.refused([{'file': str(self.main), 'start': '0:01', 'end': '0:01.040'}], 'single frame')
        self.make_video([{'file': str(self.main), 'start': '0:01', 'end': '0:01.120', 'cuts': [{'start': '0:01.040', 'end': '0:01.080'}]}])
        self.assertEqual(numbers(self.out), [25, 27])

    def test_edges_of_a_blur_are_among_the_frames_to_check(self) -> None:
        plan = self.make_video([{'file': str(self.main), 'start': '0:01', 'end': '0:04', 'cuts': [{'start': '0:02.200', 'end': '0:02.400'}], 'blurs': [
            {'x': 0, 'y': 50, 'w': 50, 'h': 50, 'start': '0:02', 'end': '0:03'}]}])
        self.assertEqual(plan['check_at'], [f'0:00:0{t}' for t in ('0.960', '1.000', '1.160', '1.200', '1.760', '1.800')])

    def test_path_of_a_hundred_points_and_many_of_them(self) -> None:
        path = [{'at': f'0:{i // 25:02d}.{i % 25 * 40:03d}', 'x': i * 0.7, 'y': 10} for i in range(100)]
        self.make_video([{'file': str(self.main), 'end': '0:04.400', 'blurs': [
            {'x': 0, 'y': 10, 'w': 25, 'h': 20, 'style': 'solid', 'path': path}] * 8}])
        got = pixels(self.out)
        for n in (0, 1, 37, 50, 99, 109):
            dark = [x for x in range(W) if got[n][W * 20 + x] < 40]
            self.assertAlmostEqual(dark[0], min(n, 99) * 0.007 * W, delta=2)

    def test_cancel_right_after_the_start_is_heard(self) -> None:
        for _ in range(3):
            job_id = call_tool('file_render', {'output': str(self.out), 'clips': [{'file': str(self.main)}] * 30}).structured_content['job_id']
            self.assertEqual(call_tool('file_render_status', {'job_id': job_id, 'cancel': True}).structured_content['state'], 'cancelled')
            self.assertFalse(self.out.exists())

    def test_blur_at_another_rate_hides_whole_source_frames(self) -> None:
        """A 25 fps frame lies over 2-3 frames at 60 fps: from its first one, wherever inside it the blur begins."""
        self.make_video([{'file': str(self.main), 'start': '0:00', 'end': '0:03', 'blurs': [
            {'x': 0, 'y': 50, 'w': 100, 'h': 50, 'start': '0:01.030', 'end': '0:02.050', 'style': 'solid'}]}], fps=60)
        seen = {n for n, f in zip(numbers(self.out), pixels(self.out)) if max(f[W * 70:W * 71]) > 40}
        self.assertEqual(seen & set(range(25, 52)), set())
        self.assertLessEqual({24, 52}, seen)


if __name__ == '__main__':
    unittest.main(verbosity=2)
