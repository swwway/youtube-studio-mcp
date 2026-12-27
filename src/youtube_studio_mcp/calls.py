"""One tool call from the command line, with the same rules as over MCP: the server runs inside this process.

Exit codes: 0 the tool answered, 1 the tool failed, 2 a wrong call (nothing was done), 3 the server broke, 4 refused: a rule of
the channel, or a question that nobody answered with yes. 0 does not mean «done»: the answer says what was done.
"""
from __future__ import annotations

import json
import math
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any, TextIO

import anyio
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from mcp import Client
from mcp.types import ElicitResult, Tool

from youtube_studio_mcp import server
from youtube_studio_mcp.core.config import Config
from youtube_studio_mcp.core.locks import alone


class WrongCall(Exception):
    pass


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(pairs)) < len(pairs):
        raise ValueError(f'a name is given twice: {[name for name, _ in pairs]}')
    return dict(pairs)


def arguments(raw: str) -> dict[str, Any]:
    try:
        text = Path(raw[1:]).read_text(encoding='utf-8') if raw.startswith('@') else raw
        value = json.loads(text, object_pairs_hook=_once)
        json.dumps(value, allow_nan=False)
    except (OSError, ValueError) as e:
        raise WrongCall(f'cannot read the arguments: {e}') from None
    if not isinstance(value, dict):
        raise WrongCall('the arguments are one JSON object')
    return value


def _signature(tool: Tool) -> str:
    need = tool.input_schema.get('required', [])
    return f"{tool.name}({', '.join(name + '*' * (name in need) for name in tool.input_schema.get('properties', {}))})"


def _find(tools: list[Tool], name: str) -> Tool:
    for tool in tools:
        if tool.name == name:
            return tool
    raise WrongCall(f'no tool {name!r}: see the command tools')


def _say(text: Any, stream: TextIO | None = None) -> None:
    """A reader that left (`| head`) must not turn a change that was made into a failure."""
    stream = stream or sys.stdout
    try:
        print(text, file=stream, flush=True)
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())


def printable(text: str) -> str:
    """The model writes titles, and a title must not redraw the question."""
    return ''.join(c if c.isprintable() else ' ' for c in text)


def _typed_yes(question: str) -> bool:
    print(f'{printable(question)}\nType yes to allow it: ', end='', file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().lower() == 'yes'


def _body(result: Any) -> Any:
    body = result.structured_content
    if body is None:
        return [getattr(part, 'text', str(part)) for part in result.content]
    return body['result'] if body.keys() == {'result'} else body


async def _show(name: str | None) -> int:
    async with Client(server.mcp) as client:
        tools = (await client.list_tools()).tools
    if name is None:
        _say('\n'.join(map(_signature, tools)))
    else:
        tool = _find(tools, name)
        _say(f'{tool.description}\n{json.dumps(tool.input_schema, ensure_ascii=False, indent=1)}')
    return 0


async def _run(cfg: Config, name: str, raw: str, said_yes: bool) -> int:
    asked: list[str] = []
    answers: list[bool] = []

    async def ask(_context: Any, params: Any) -> ElicitResult:
        asked.append(printable(params.message))
        answers.append(said_yes or sys.stdin.isatty() and await anyio.to_thread.run_sync(_typed_yes, params.message))
        return ElicitResult(action='accept', content={'confirm': True}) if answers[-1] else ElicitResult(action='decline')

    async with Client(server.mcp, elicitation_callback=ask) as client:
        tool = _find((await client.list_tools()).tools, name)
        args = arguments(raw)
        if wrong := best_match(Draft202012Validator(tool.input_schema).iter_errors(args)):
            raise WrongCall(f'{wrong.json_path}: {wrong.message}; the arguments: tools {name}')
        hints = tool.annotations
        changes = not (hints and (hints.read_only_hint or hints.open_world_hint is False))
        cfg.ensure_home()
        with alone(cfg.home / 'calls.lock', math.inf, lambda: _say('waiting: another change of the channel is running', sys.stderr)) if changes else nullcontext():
            result = await client.call_tool(name, args)
    body = _body(result)
    _say(json.dumps(body, ensure_ascii=False, indent=1))
    if not all(answers):
        _say('not done, it needs the yes of the user: ' + ' / '.join(asked), sys.stderr)
        return 4
    for question in asked:
        _say(f'the user said yes: {question}', sys.stderr)
    policy = body.get('policy') if isinstance(body, dict) else None
    if policy and policy.get('verdict') != 'ALLOW':
        _say(f"not done, {policy.get('verdict')}: {policy.get('reason')}", sys.stderr)
        return 4
    return int(bool(result.is_error))


def _finish(work: Any, *args: Any) -> int:
    server.drop_tools_that_are_off()
    try:
        return anyio.run(work, *args)
    except Exception as e:
        cause: Any = e
        while getattr(cause, 'exceptions', None):  # BaseExceptionGroup has no name in Python 3.10
            cause = cause.exceptions[0]
        if isinstance(cause, WrongCall):
            _say(cause, sys.stderr)
            return 2
        _say(f'the server broke: {cause!r}', sys.stderr)
        return 3


def show_tools(name: str | None) -> int:
    return _finish(_show, name)


def call(cfg: Config, name: str, raw: str, said_yes: bool = False) -> int:
    return _finish(_run, cfg, name, raw, said_yes)
