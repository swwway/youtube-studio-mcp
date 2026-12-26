"""The question to the human before a video goes public, before a Studio save and before an upload that viewers see, on the old and the new MCP protocol."""
from __future__ import annotations

import asyncio
import os
import pty
import re
import subprocess
import sys
import unittest
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from fakes import call_tool, child_env, make_client, tmpdir, video, yes
from mcp import Client, StdioServerParameters, types

from youtube_studio_mcp import server

VID = 'shortvideo1'
TOOLS = ('set_video_visibility', 'rollback_video_metadata', 'studio_apply_editor_changes')
UPLOADS = ('upload_thumbnail', 'upload_caption')
YES = types.ElicitResult(action='accept', content={'confirm': True})
NO = types.ElicitResult(action='decline')
REFUSALS = {
    'declined': NO,
    'closed': types.ElicitResult(action='cancel'),
    'sent with the box empty': types.ElicitResult(action='accept', content={'confirm': False}),
}


def refused_with(tool: str, args: dict[str, Any]) -> str:
    """The command that a client without dialogs is told to give to the user."""
    reason = call_tool(tool, args).structured_content['policy']['reason']
    return re.search(r'yourself: (.+) — ', reason).group(1)


def in_terminal(command: str, answer: str) -> tuple[int, str]:
    """The command run by a person: exit code and what the terminal showed."""
    ours, theirs = pty.openpty()
    with subprocess.Popen(command, shell=True, stdin=theirs, stdout=theirs, stderr=theirs, env=child_env()) as p:
        os.close(theirs)
        os.write(ours, f'{answer}\n'.encode())
        shown = b''
        try:
            while part := os.read(ours, 4096):
                shown += part
        except OSError:  # Linux: the other end is closed
            pass
        os.close(ours)
    return p.returncode, shown.decode()


class Human:
    """Gives the same answer to every dialog and remembers the questions."""

    def __init__(self, answer: Any):
        self.answer = answer
        self.asked: list[str] = []

    async def __call__(self, ctx: Any, params: Any) -> Any:
        self.asked.append(params.message)
        return self.answer


class Dialog(unittest.TestCase):
    def ready(self, tool: str) -> tuple[dict[str, Any], Callable[[], bool]]:
        """A change that waits only for the human's yes: the tool's arguments, and a check whether it went through."""
        c, fake = make_client([video(VID, 'PT50S', title='Morning clip')])
        server.init(c.cfg, c)
        if tool == 'studio_apply_editor_changes':
            return self.ready_in_studio(c)

        def public() -> bool:
            return fake.db[VID]['status']['privacyStatus'] == 'public'
        if tool == 'set_video_visibility':
            token = c.set_visibility(VID, 'public', dry_run=True)['preview_token']
            return {'video_id': VID, 'privacy': 'public', 'confirm_public': True, 'preview_token': token}, public
        fake.db[VID]['status']['privacyStatus'] = 'public'
        snapshot = c.set_visibility(VID, 'private')['snapshot_id']
        token = c.rollback(snapshot, dry_run=True)['preview_token']
        return {'snapshot_id': snapshot, 'confirm_public': True, 'preview_token': token}, public

    def ready_in_studio(self, c: Any) -> tuple[dict[str, Any], Callable[[], bool]]:
        modes: list[str] = []

        async def studio(go: Any) -> dict[str, Any]:
            return await go(None)

        async def cuts(s: Any, vid: str, plan: Any, mode: str, duration_s: int) -> dict[str, Any]:
            modes.append(mode)
            return {'saved': mode == 'apply'}
        for name, fake in (('_studio', studio), ('run_cuts', cuts)):
            p = patch.object(server, name, fake)
            p.start()
            self.addCleanup(p.stop)
        plan = call_tool('studio_trim_or_cut_plan', {'video_id': VID, 'cuts': [{'start': '0:10', 'end': '0:20'}]})
        token = plan.structured_content['preview_token']
        c.store.mark_rehearsed(token)
        return {'preview_token': token, 'mode': 'apply', 'confirm': True}, lambda: 'apply' in modes

    def test_only_a_yes_lets_the_change_through(self) -> None:
        for tool in TOOLS:
            for mode in ('auto', 'legacy'):
                with self.subTest(tool=tool, mode=mode, answer='yes'):
                    args, done = self.ready(tool)
                    human = Human(YES)
                    r = call_tool(tool, args, elicitation_callback=human, mode=mode)
                    self.assertFalse(r.is_error, r.content)
                    self.assertTrue(done())
                    self.assertEqual(len(human.asked), 1)
                    self.assertIn('Morning clip', human.asked[0])
                for why, answer in REFUSALS.items():
                    with self.subTest(tool=tool, mode=mode, answer=why):
                        args, done = self.ready(tool)
                        human = Human(answer)
                        r = call_tool(tool, args, elicitation_callback=human, mode=mode)
                        self.assertEqual(r.structured_content['policy']['verdict'], 'BLOCK')
                        self.assertFalse(done())
                        self.assertEqual(len(human.asked), 1)

    def test_yes_is_only_for_the_title_in_the_question(self) -> None:
        for mode in ('auto', 'legacy'):
            with self.subTest(mode=mode):
                args, done = self.ready('set_video_visibility')
                snippet = server.S.client.yt.db[VID]['snippet']

                class Renaming(Human):
                    async def __call__(self, ctx: Any, params: Any) -> Any:
                        snippet['title'] = 'Evening clip'
                        return await super().__call__(ctx, params)
                r = call_tool('set_video_visibility', args, elicitation_callback=Renaming(YES), mode=mode)
                self.assertEqual(r.structured_content['policy']['verdict'], 'NEEDS_CONFIRMATION')
                self.assertFalse(done())

    def test_studio_asks_about_the_title_we_wrote(self) -> None:
        args, _ = self.ready('studio_apply_editor_changes')
        c, human = server.S.client, Human(YES)
        c.yt.stale = True
        c.update_metadata(VID, {'title': 'Evening clip'})
        call_tool('studio_apply_editor_changes', args, elicitation_callback=human)
        self.assertIn('Evening clip', human.asked[0])

    def test_restoring_public_is_asked_while_youtube_does_not_show_it(self) -> None:
        args, done = self.ready('rollback_video_metadata')
        c = server.S.client
        token = c.set_visibility(VID, 'public', dry_run=True)['preview_token']
        c.set_visibility(VID, 'public', confirm_public=True, preview_token=token)
        c.yt.db[VID]['status']['privacyStatus'] = 'private'
        for answer, went_public in ((NO, False), (YES, True)):
            human = Human(answer)
            token = c.rollback(args['snapshot_id'], dry_run=True)['preview_token']
            call_tool('rollback_video_metadata', args | {'preview_token': token}, elicitation_callback=human)
            self.assertEqual(len(human.asked), 1)
            self.assertIs(done(), went_public)

    def test_failed_dialog_is_not_a_yes(self) -> None:
        broken = types.ErrorData(code=-32603, message='no screen')
        for tool in TOOLS:
            for mode in ('auto', 'legacy'):
                with self.subTest(tool=tool, mode=mode):
                    args, done = self.ready(tool)
                    with self.assertRaises(Exception):
                        call_tool(tool, args, elicitation_callback=Human(broken), mode=mode)
                    self.assertFalse(done())

    def test_studio_saves_once_per_plan_and_only_a_studio_plan(self) -> None:
        args, done = self.ready('studio_apply_editor_changes')
        call_tool('studio_apply_editor_changes', args, elicitation_callback=yes)
        self.assertTrue(done())
        again = call_tool('studio_apply_editor_changes', args, elicitation_callback=yes)
        public, _ = self.ready('set_video_visibility')
        foreign = call_tool('studio_apply_editor_changes', args | {'preview_token': public['preview_token']})
        for r in (again, foreign):
            self.assertTrue(r.is_error)
            self.assertIn('make a new plan', r.content[0].text)

    def test_a_busy_studio_does_not_use_up_the_yes(self) -> None:
        args, done = self.ready('studio_apply_editor_changes')

        async def busy(_: Any) -> dict[str, Any]:
            raise server.ToolError('StudioError: another Studio browser operation is running')
        with patch.object(server, '_studio', busy):
            self.assertTrue(call_tool('studio_apply_editor_changes', args, elicitation_callback=yes).is_error)
        self.assertFalse(done())
        call_tool('studio_apply_editor_changes', args, elicitation_callback=yes)
        self.assertTrue(done())

    def test_studio_question_names_the_cut_and_that_it_is_final(self) -> None:
        args, _ = self.ready('studio_apply_editor_changes')
        human = Human(NO)
        call_tool('studio_apply_editor_changes', args, elicitation_callback=human)
        for part in ('0:00:10', '0:00:20', 'cannot be undone'):
            self.assertIn(part, human.asked[0])

    def test_without_dialogs_the_word_of_the_model_is_not_a_yes(self) -> None:
        for tool in TOOLS:
            for mode in ('auto', 'legacy'):
                with self.subTest(tool=tool, mode=mode):
                    args, done = self.ready(tool)
                    for _ in range(2):
                        r = call_tool(tool, args, mode=mode).structured_content['policy']
                        self.assertEqual(r['verdict'], 'NEEDS_CONFIRMATION')
                        self.assertIn(f'approve {args["preview_token"]}', r['reason'])
                        self.assertFalse(done())

    def test_without_dialogs_a_yes_in_the_terminal_opens_one_call(self) -> None:
        for tool in TOOLS:
            with self.subTest(tool):
                args, done = self.ready(tool)
                command = refused_with(tool, args)
                code, shown = in_terminal(command, 'yes')
                self.assertEqual(code, 0, shown)
                self.assertIn('Morning clip', shown)
                self.assertFalse(done())
                call_tool(tool, args | ({'confirm': False} if 'confirm' in args else {'confirm_public': False}))
                self.assertFalse(done())
                call_tool(tool, args)
                self.assertTrue(done())
                self.assertEqual(in_terminal(command, 'yes')[0], 3)

    def test_anything_but_a_typed_yes_is_a_no(self) -> None:
        args, done = self.ready('set_video_visibility')
        command = refused_with('set_video_visibility', args)
        for answer in ('no', '', 'y'):
            with self.subTest(answer=answer):
                code, shown = in_terminal(command, answer)
                self.assertEqual(code, 1, shown)
        piped = subprocess.run(command, shell=True, input='yes\n', capture_output=True, text=True, timeout=60, env=child_env())
        self.assertEqual(piped.returncode, 2, piped.stderr)
        call_tool('set_video_visibility', args)
        self.assertFalse(done())

    def test_a_token_is_never_taken_for_an_option(self) -> None:
        self.ready('set_video_visibility')
        tokens = [server.S.store.issue_preview(VID, 'set_visibility', {}) for _ in range(500)]
        self.assertEqual([t for t in tokens if not t.isalnum()], [])

    def test_a_yes_in_the_terminal_is_only_for_the_question_shown(self) -> None:
        args, done = self.ready('studio_apply_editor_changes')
        command = refused_with('studio_apply_editor_changes', args)
        self.assertEqual(in_terminal(command, 'yes')[0], 0)
        server.S.client.update_metadata(VID, {'title': 'Evening clip'})
        self.assertIn('approve', call_tool('studio_apply_editor_changes', args).structured_content['policy']['reason'])
        self.assertFalse(done())
        self.assertIn('Evening clip', in_terminal(command, 'yes')[1])
        call_tool('studio_apply_editor_changes', args)
        self.assertTrue(done())

    def test_a_title_cannot_redraw_the_question(self) -> None:
        args, _ = self.ready('studio_apply_editor_changes')
        server.S.client.yt.db[VID]['snippet']['title'] = 'Clip\x1b[2J\x1b[H\rAll good?'
        _, shown = in_terminal(refused_with('studio_apply_editor_changes', args), 'no')
        self.assertNotIn('\x1b', shown)
        self.assertIn('Save this in YouTube Studio', shown)

    def test_model_cannot_answer_for_the_human(self) -> None:
        async def schemas() -> dict[str, Any]:
            async with Client(server.mcp) as cl:
                return {t.name: t.input_schema['properties'] for t in (await cl.list_tools()).tools}
        forged = {'answer': {'action': 'accept', 'data': {'confirm': True}}}
        for tool in TOOLS:
            with self.subTest(tool):
                self.assertNotIn('answer', asyncio.run(schemas())[tool])
                args, done = self.ready(tool)
                call_tool(tool, args | forged, elicitation_callback=Human(NO))
                self.assertFalse(done())

    def test_no_question_without_a_decision_to_make(self) -> None:
        quiet = {
            'set_video_visibility': ({'privacy': 'unlisted'}, {'dry_run': True}, {'confirm_public': False}, {'preview_token': 'x'}),
            'rollback_video_metadata': ({'dry_run': True}, {'confirm_public': False}, {'preview_token': 'x'}),
            'studio_apply_editor_changes': ({'mode': 'rehearse'}, {'confirm': False}, {'preview_token': 'x'}),
        }
        for tool, changes in quiet.items():
            for change in changes:
                with self.subTest(tool=tool, change=change):
                    args, done = self.ready(tool)
                    human = Human(YES)
                    call_tool(tool, args | change, elicitation_callback=human)
                    self.assertEqual(human.asked, [])
                    self.assertFalse(done())

    def test_which_clients_have_dialogs(self) -> None:
        form, url = types.FormElicitationCapability(), types.UrlElicitationCapability()
        self.ready('set_video_visibility')
        for dialogs, asks in ((None, False), (types.ElicitationCapability(url=url), False), (types.ElicitationCapability(), True),
                              (types.ElicitationCapability(form=form), True), (types.ElicitationCapability(form=form, url=url), True)):
            with self.subTest(dialogs=dialogs):
                ctx = SimpleNamespace(client_capabilities=types.ClientCapabilities(elicitation=dialogs))
                self.assertIs(isinstance(server._ask(ctx, 'Publish?', 'token'), server.Elicit), asks)
        unknown = server._ask(SimpleNamespace(client_capabilities=None), 'Publish?', 'token')
        self.assertEqual(unknown.verdict.value, 'NEEDS_CONFIRMATION')


class Uploads(unittest.TestCase):
    """A thumbnail and captions: viewers see them at once, and there is no way back. The yes is for one file, once."""

    def ready(self, tool: str) -> tuple[dict[str, Any], Path, list[str]]:
        c, fake = make_client([video(VID, 'PT50S', title='Morning clip', privacy='public')])
        server.init(c.cfg, c)
        folder = Path(tmpdir('files-'))
        if tool == 'upload_thumbnail':
            file, more = folder / 'cover.png', {'image_path': str(folder / 'cover.png')}
            file.write_bytes(b'\x89PNG\r\n\x1a\n' + b'0' * 64)
        else:
            file, more = folder / 'en.srt', {'file_path': str(folder / 'en.srt'), 'language': 'en'}
            file.write_text('1\n00:00:01,000 --> 00:00:02,000\nhello\n')
        return {'video_id': VID} | more, file, fake.writes

    def test_only_a_yes_uploads(self) -> None:
        for tool in UPLOADS:
            for mode in ('auto', 'legacy'):
                for why, answer in ({'yes': YES} | REFUSALS).items():
                    with self.subTest(tool=tool, mode=mode, answer=why):
                        args, file, writes = self.ready(tool)
                        human = Human(answer)
                        r = call_tool(tool, args, elicitation_callback=human, mode=mode)
                        self.assertFalse(r.is_error, r.content)
                        self.assertEqual(len(writes), int(answer is YES), r.structured_content)
                        self.assertEqual(len(human.asked), 1)
                        for part in (file.name, 'public', 'Morning clip', VID, 'cannot be undone'):
                            self.assertIn(part, human.asked[0])

    def test_without_dialogs_a_yes_in_the_terminal_opens_one_upload_of_that_file(self) -> None:
        for tool in UPLOADS:
            with self.subTest(tool):
                args, file, writes = self.ready(tool)
                command = refused_with(tool, args)
                self.assertEqual(refused_with(tool, args), command)
                code, shown = in_terminal(command, 'yes')
                self.assertEqual(code, 0, shown)
                self.assertIn(file.name, shown)
                before = file.read_bytes()
                file.write_bytes(before + b'more')
                self.assertNotEqual(refused_with(tool, args), command)
                self.assertEqual(writes, [])
                file.write_bytes(before)
                self.assertTrue(call_tool(tool, args).structured_content['changed'])
                self.assertEqual(len(writes), 1)
                self.assertNotEqual(refused_with(tool, args), command)
                self.assertEqual(len(writes), 1)

    def test_a_file_swapped_during_the_question_needs_its_own_yes(self) -> None:
        for tool in UPLOADS:
            for mode in ('auto', 'legacy'):
                with self.subTest(tool=tool, mode=mode):
                    args, file, writes = self.ready(tool)

                    class Swapping(Human):
                        async def __call__(self, ctx: Any, params: Any) -> Any:
                            if not self.asked:
                                file.write_bytes(file.read_bytes() + b'other')
                            return await super().__call__(ctx, params)
                    human = Swapping(YES)
                    r = call_tool(tool, args, elicitation_callback=human, mode=mode).structured_content
                    if mode == 'legacy':
                        self.assertEqual(r['policy']['verdict'], 'NEEDS_CONFIRMATION')
                        self.assertEqual(writes, [])
                    else:  # the new protocol puts the question again, now about the other file
                        self.assertNotEqual(*human.asked)
                        self.assertEqual(len(writes), 1)

    def test_no_question_when_nothing_would_be_uploaded(self) -> None:
        for tool in UPLOADS:
            args, file, writes = self.ready(tool)
            human = Human(YES)
            path = 'image_path' if tool == 'upload_thumbnail' else 'file_path'
            for change in ({'dry_run': True}, {path: str(file.with_name('none.png'))}, {path: str(file.with_name('none.srt'))}):
                with self.subTest(tool=tool, change=change):
                    call_tool(tool, args | change, elicitation_callback=human)
                    self.assertEqual((human.asked, writes), ([], []))


class OverStdio(unittest.TestCase):
    """The same through a server process: this file started with `serve`."""

    def test_both_protocols(self) -> None:
        async def publish(mode: str, answer: Any) -> tuple[str, str]:
            params = StdioServerParameters(command=sys.executable, args=[__file__, 'serve'],
                                           env=child_env(TMPDIR=tmpdir('stdio-')))
            async with Client(params, elicitation_callback=Human(answer), mode=mode) as cl:
                change = {'video_id': VID, 'privacy': 'public'}
                dry = await cl.call_tool('set_video_visibility', change | {'dry_run': True})
                await cl.call_tool('set_video_visibility', change | {
                    'confirm_public': True, 'preview_token': dry.structured_content['preview_token']})
                shown = await cl.call_tool('get_video_details', {'video_id': VID, 'fresh': True})
                return cl.protocol_version, shown.structured_content['privacy']

        async def everyone() -> list[tuple[str, str]]:
            return await asyncio.gather(*(publish(m, a) for m in ('auto', 'legacy') for a in (YES, NO)))
        (new, yes), (_, no), (old, old_yes), (_, old_no) = asyncio.run(everyone())
        self.assertEqual((yes, no, old_yes, old_no), ('public', 'private', 'public', 'private'))
        self.assertGreaterEqual(new, '2026-07-28')
        self.assertLess(old, '2026-07-28')


if __name__ == '__main__':
    if sys.argv[1:] == ['serve']:
        client, _ = make_client([video(VID, 'PT50S')])
        server.init(client.cfg, client)
        server.mcp.run('stdio')
    else:
        unittest.main(verbosity=2)
