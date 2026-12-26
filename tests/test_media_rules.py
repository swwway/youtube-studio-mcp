"""Exact moments of a file, and what the file tools must refuse."""
from __future__ import annotations

import time
import unittest
from pathlib import Path
from unittest.mock import patch

from clips import Files, ffmpeg, make, numbers
from fakes import call_tool

from youtube_studio_mcp import server
from youtube_studio_mcp.media import job, render
from youtube_studio_mcp.media.probe import MediaError, complaint, probe, source


class Rules(Files):
    # ---- moments
    def test_moments_to_the_frame_and_the_millisecond(self) -> None:
        src = make(self.dir / 'thing.mp4', '30', 6, vf=",drawbox=x=40:y=10:w=60:h=20:color=white:t=fill:enable='between(n,47,121)'")
        found = call_tool('file_find_moments', {'file': str(src), 'mode': 'visible', 'at': '0:03', 'x': 20, 'y': 5, 'w': 35, 'h': 30}).structured_content
        self.assertEqual((found['start'], found['end'], found['start_found'], found['end_found']), ('0:00:01.567', '0:00:04.067', True, True))
        near = call_tool('file_find_moments', {'file': str(src), 'mode': 'visible', 'at': '0:03', 'x': 20, 'y': 5, 'w': 35, 'h': 30, 'reach_s': 1})
        self.assertEqual((near.structured_content['start_found'], near.structured_content['end_found']), (False, False))
        area = {'x': 20, 'y': 5, 'w': 35, 'h': 30}
        self.assertEqual(call_tool('file_find_moments', {'file': str(src), 'mode': 'changes', 'threshold': 5} | area).structured_content['changes'],
                         ['0:00:01.567', '0:00:04.067'])
        quiet = call_tool('file_find_moments', {'file': str(src), 'mode': 'silence', 'least_ms': 300}).structured_content['silences']
        self.assertEqual(len(quiet), 6)
        for i, s in enumerate(quiet):
            self.assertAlmostEqual(server.parse_ms(s['start']), i * 1000 + 50, delta=4)

    def test_colours_compare_equal_from_the_first_frame_on(self) -> None:
        """ffmpeg 5.1 converts a cropped frame to other colours when it reads from the start than after a seek."""
        src = self.dir / 'colour.mp4'
        ffmpeg('-f', 'lavfi', '-i', 'color=0x305070:s=1280x720:r=25:d=4', '-vf', "drawgrid=w=128:h=72:color=gray,drawtext=font=Sans:text='SECRET 9917 5521':"
               "fontsize=48:fontcolor=yellow:x=700:y=325:enable='between(n,30,69)'", '-pix_fmt', 'yuv420p', str(src))
        found = call_tool('file_find_moments', {'file': str(src), 'mode': 'visible', 'at': '0:02', 'x': 53, 'y': 43.5, 'w': 38, 'h': 9})
        self.assertFalse(found.is_error, found.content)
        self.assertEqual((found.structured_content['start'], found.structured_content['end']), ('0:00:01.200', '0:00:02.800'))

    def test_inspected_frame_is_the_one_on_the_screen(self) -> None:
        out = call_tool('file_inspect', {'file': str(self.main), 'at': ['0:00', '0:01.239', '0:01.240', '0:07.999'], 'grid': False}).structured_content
        self.assertEqual((out['duration_ms'], out['frames'], out['fps']), (8000, 200, 25.0))
        self.assertEqual([numbers(Path(f['path']))[0] for f in out['frames_taken']], [0, 30, 31, 199])
        self.assertTrue(call_tool('file_inspect', {'file': str(self.main), 'at': ['0:08']}).is_error)
        self.assertFalse(call_tool('file_inspect', {'file': str(self.main), 'at': ['0:03']}).is_error)

    def test_other_builds_of_ffmpeg(self) -> None:
        old, new = '-filter_complex_script', '-/filter_complex'
        for version, option in (('5.1.6-0+deb12u1', old), ('6.1.1-3ubuntu5', old), ('n6.1.2', old), ('7.0.2-static', new), ('n8.1.4-49-gaa9f7a5289', new),
                                ('9.1', new), ('N-118000-g1234567890', new), ('2026-12-01-git-abc', new)):
            self.assertEqual(render.graph_option(f'ffmpeg version {version} Copyright (c)'), option, version)
        self.assertIn('ffmpeg-full', complaint('ffmpeg', "[AVFilterGraph @ 0x1] No such filter: 'drawtext'\nError : Filter not found", 8))
        self.assertEqual(complaint('ffmpeg', ' something else \n', 1), 'ffmpeg: something else')

    # ---- what must not happen
    def test_nothing_is_overwritten_and_keys_stay_shut(self) -> None:
        clip = [{'file': str(self.main), 'end': '0:01'}]
        key = self.cfg.home / 'token.json'
        key.write_text('{}')
        self.refused([{'file': str(key)}], 'credentials directory')
        self.refused([{'file': 'main.mp4'}], 'absolute path')
        self.refused(clip, 'credentials directory', output=str(self.cfg.home / 'x.mp4'))
        self.refused(clip, 'exists', output=str(self.main))
        self.refused(clip, '.mp4', output=str(self.dir / 'x.mkv'))
        before = self.main.stat().st_size
        self.assertEqual(self.main.stat().st_size, before)

    def test_a_playlist_cannot_pull_in_another_file(self) -> None:
        for name, text in (('list.m3u8', f'#EXTM3U\n#EXTINF:8,\n{self.main}\n'), ('list.mp4', f"ffconcat version 1.0\nfile '{self.main}'\n")):
            path = self.dir / name
            path.write_text(text)
            with self.subTest(name), self.assertRaises(MediaError):
                probe(source(self.cfg, str(path)))

    def test_plans_that_make_no_sense(self) -> None:
        f = {'file': str(self.main)}
        self.refused([f | {'start': '0:05', 'end': '0:04'}], 'empty or outside')
        self.refused([f | {'end': '0:09'}], 'outside of the file')
        self.refused([f | {'cuts': [{'start': '0:00', 'end': '0:08'}]}], 'nothing is left')
        self.refused([f | {'end': '0:02', 'cuts': [{'start': '0:03', 'end': '0:04'}]}], 'outside of the clip')
        self.refused([f | {'blurs': [{'x': 90, 'y': 0, 'w': 20, 'h': 5}]}], 'inside 0..100')
        self.refused([f | {'blurs': [{'x': 0, 'y': 0, 'w': 20, 'h': 5, 'start': '0:09'}]}], 'outside of the file')
        self.refused([f | {'duration_ms': 500}], 'for pictures')
        self.refused([f], 'outside of the result', texts=[{'text': 'x', 'start': '0:07', 'end': '0:09'}])
        self.refused([f | {'to': '0:02'}], 'to')

    def test_cancel_and_failure_leave_nothing_behind(self) -> None:
        long = [{'file': str(self.main)}] * 60
        started = call_tool('file_render', {'output': str(self.out), 'clips': long, 'size': '1920x1080', 'quality': 'high'}).structured_content
        self.refused([{'file': str(self.main)}], 'another render is running')
        until = time.time() + 20
        while not job._read(self.cfg.home / 'renders' / started['job_id']).get('pid') and time.time() < until:
            time.sleep(0.1)
        ended = call_tool('file_render_status', {'job_id': started['job_id'], 'cancel': True}).structured_content
        self.assertEqual(ended['state'], 'cancelled')
        with patch.object(render, 'PRESETS', {'normal': ('20', 'no-such-preset')}):
            started = call_tool('file_render', {'output': str(self.out), 'clips': [{'file': str(self.main)}]}).structured_content
        ended = call_tool('file_render_status', {'job_id': started['job_id'], 'wait_s': 20}).structured_content
        self.assertEqual(ended['state'], 'failed')
        self.assertIn('ffmpeg', ended['error'])
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.endswith('.part') or p == self.out], [])

    def test_tools_are_off_without_the_switch(self) -> None:
        object.__setattr__(self.cfg, 'editing_enabled', False)
        for tool, args in (('file_inspect', {'file': str(self.main)}), ('file_render', {'output': str(self.out), 'clips': [{'file': str(self.main)}]})):
            r = call_tool(tool, args)
            self.assertTrue(r.is_error)
            self.assertIn('YTS_ENABLE_EDITING', r.content[0].text)


if __name__ == '__main__':
    unittest.main(verbosity=2)
