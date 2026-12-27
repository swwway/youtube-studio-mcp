"""`tools` and `call`: the server from the command line, with its questions and exit codes."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fakes import CH, child_env, make_client, tmpdir, video

from youtube_studio_mcp import calls, cli, server
from youtube_studio_mcp.core.locks import alone

VID = 'shortvideo1'


class Shell(unittest.TestCase):
    """A process of its own, from a folder that has nothing to do with the package."""

    def run_cli(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, '-m', 'youtube_studio_mcp.cli', *args], capture_output=True, text=True, timeout=60,
                              cwd='/', stdin=subprocess.DEVNULL, env=child_env(YTS_HOME=tmpdir('call-'), YOUTUBE_CHANNEL_ID=CH) | env)

    def test_tools(self) -> None:
        r = self.run_cli('tools')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('upload_video(file_path*, title*, privacy*,', r.stdout)
        self.assertNotIn('studio_', r.stdout)
        self.assertIn('studio_frames(', self.run_cli('tools', YTS_ENABLE_STUDIO='1').stdout)
        one = self.run_cli('tools', 'delete_video')
        self.assertIn('Always BLOCKED', one.stdout)
        self.assertEqual(self.run_cli('tools', 'nothing').returncode, 2)

    def test_exit_codes(self) -> None:
        for code, args in ((0, ('get_quota_status',)), (1, ('list_videos',)), (2, ('nothing',)), (4, ('delete_video', '{"video_id": "abcdefghijk"}'))):
            with self.subTest(args):
                r = self.run_cli('call', *args)
                self.assertEqual(r.returncode, code, r.stderr)
        self.assertEqual(self.run_cli('call', 'get_quota_status', YOUTUBE_CHANNEL_ID='wrong').returncode, 2)

    def test_a_reader_that_left_changes_no_exit_code(self) -> None:
        p = subprocess.Popen([sys.executable, '-m', 'youtube_studio_mcp.cli', 'tools'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=child_env(YTS_HOME=tmpdir('call-')))
        assert p.stdout and p.stderr
        p.stdout.close()
        self.assertEqual((p.stderr.read(), p.wait(60)), (b'', 0))
        p.stderr.close()

    def test_there_is_no_option_for_a_yes(self) -> None:
        self.assertEqual(self.run_cli('call', 'delete_video', '{"video_id": "abcdefghijk"}', '--owner-yes').returncode, 2)


class Calls(unittest.TestCase):
    def setUp(self) -> None:
        self.client, self.fake = make_client([video(VID, 'PT50S', title='Morning \x1b[2Jclip')])
        server.init(self.client.cfg, self.client)
        self.cover = Path(tmpdir('call-')) / 'cover.png'
        self.cover.write_bytes(b'\x89PNG\r\n\x1a\n')
        p = mock.patch.object(server, 'drop_tools_that_are_off')
        p.start()
        self.addCleanup(p.stop)

    def call(self, tool: str, args: Any = '{}', typed: str | None = None, **more: Any) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO(typed or '')
        stdin.isatty = lambda: typed is not None  # type: ignore[method-assign]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(sys, 'stdin', stdin):
            code = calls.call(self.client.cfg, tool, args if isinstance(args, str) else json.dumps(args), **more)
        return code, out.getvalue(), err.getvalue()

    def test_a_wrong_call_does_nothing(self) -> None:
        good = {'video_id': VID, 'title': 'New'}
        for args in (good | {'dryrun': True}, {'title': 'New'}, good | {'title': 5}, '[]', '{', '@/no/such/file',
                     f'{{"video_id": "{VID}", "title": "A", "title": "B"}}', '{"video_id": NaN}'):
            with self.subTest(args):
                self.assertEqual(self.call('update_video_metadata', args)[0], 2)
        self.assertEqual((self.fake.writes, self.fake.calls), ([], []))

    def test_an_edit_and_arguments_from_a_file(self) -> None:
        file = self.cover.with_name('args.json')
        file.write_text(json.dumps({'video_id': VID, 'title': 'Новое'}))
        code, out, _ = self.call('update_video_metadata', f'@{file}')
        self.assertEqual((code, json.loads(out)['changed'], self.fake.db[VID]['snippet']['title']), (0, True, 'Новое'))

    def test_only_a_yes_of_a_person_does_what_cannot_be_undone(self) -> None:
        args = {'video_id': VID, 'image_path': str(self.cover)}
        for typed, more, code in ((None, {}, 4), ('no\n', {}, 4), ('', {}, 4), ('yes\n', {}, 0), (None, {'said_yes': True}, 0)):
            with self.subTest(typed=typed, more=more):
                self.fake.writes.clear()
                got, _, err = self.call('upload_thumbnail', args, typed, **more)
                self.assertEqual((got, len(self.fake.writes)), (code, int(code == 0)), err)
                self.assertIn('cannot be undone', err)
                self.assertEqual('the user said yes' in err, code == 0)
                self.assertNotIn('\x1b', err)

    def test_the_yes_comes_from_the_program_and_not_from_the_arguments(self) -> None:
        with mock.patch.object(calls, 'call', return_value=0) as call:
            for said in (False, True):
                with mock.patch.object(sys, 'argv', ['x', 'call', 'delete_video']), mock.patch.dict('os.environ', {'YTS_HOME': tmpdir('c-')}):
                    cli.main(said_yes=said) if said else cli.main()
        self.assertEqual([c.args[-1] for c in call.call_args_list], [False, True])

    def test_changes_wait_for_each_other_and_reads_do_not(self) -> None:
        lock = self.client.cfg.home / 'calls.lock'
        done: list[tuple[int, str, str]] = []
        with alone(lock, 0):
            self.assertEqual(self.call('get_video_details', {'video_id': VID})[0], 0)
            code = threading.Thread(target=lambda: done.append(self.call('update_video_metadata', {'video_id': VID, 'title': 'New'})))
            code.start()
            code.join(1.5)
            self.assertEqual((done, self.fake.writes), ([], []))
        code.join(10)
        self.assertEqual(done[0][0], 0)
        self.assertIn('waiting', done[0][2])


if __name__ == '__main__':
    unittest.main(verbosity=2)
