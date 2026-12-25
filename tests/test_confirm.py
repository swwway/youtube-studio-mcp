"""The question to the human before a video goes public and before a Studio save, on the old and the new MCP protocol."""
from __future__ import annotations

import asyncio
import sys
import unittest
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from fakes import call_tool, child_env, make_client, tmpdir, video
from mcp import Client, StdioServerParameters, types

from youtube_studio_mcp import server

VID = 'shortvideo1'
TOOLS = ('set_video_visibility', 'rollback_video_metadata', 'studio_apply_editor_changes')
YES = types.ElicitResult(action='accept', content={'confirm': True})
NO = types.ElicitResult(action='decline')
REFUSALS = {
    'declined': NO,
    'closed': types.ElicitResult(action='cancel'),
    'sent with the box empty': types.ElicitResult(action='accept', content={'confirm': False}),
}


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
        call_tool('studio_apply_editor_changes', args)
        self.assertTrue(done())
        again = call_tool('studio_apply_editor_changes', args)
        public, _ = self.ready('set_video_visibility')
        foreign = call_tool('studio_apply_editor_changes', args | {'preview_token': public['preview_token']})
        for r in (again, foreign):
            self.assertTrue(r.is_error)
            self.assertIn('make a new plan', r.content[0].text)

    def test_studio_question_names_the_cut_and_that_it_is_final(self) -> None:
        args, _ = self.ready('studio_apply_editor_changes')
        human = Human(NO)
        call_tool('studio_apply_editor_changes', args, elicitation_callback=human)
        for part in ('0:00:10', '0:00:20', 'cannot be undone'):
            self.assertIn(part, human.asked[0])

    def test_client_without_dialogs_needs_the_flag(self) -> None:
        for tool in TOOLS:
            with self.subTest(tool):
                args, done = self.ready(tool)
                call_tool(tool, args | ({'confirm': False} if 'confirm' in args else {'confirm_public': False}))
                self.assertFalse(done())
                call_tool(tool, args)
                self.assertTrue(done())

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
        for dialogs, asks in ((None, False), (types.ElicitationCapability(url=url), False), (types.ElicitationCapability(), True),
                              (types.ElicitationCapability(form=form), True), (types.ElicitationCapability(form=form, url=url), True)):
            with self.subTest(dialogs=dialogs):
                ctx = SimpleNamespace(client_capabilities=types.ClientCapabilities(elicitation=dialogs))
                self.assertIs(isinstance(server._ask(ctx, 'Publish?'), server.Elicit), asks)
        self.assertNotIsInstance(server._ask(SimpleNamespace(client_capabilities=None), 'Publish?'), server.Elicit)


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
