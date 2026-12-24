"""CLI: status without network, auth-init without a client secret, whoami channel mismatch."""
from __future__ import annotations

import json
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

from fakes import CH, OTHER, FakeYouTube, child_env, tmpdir

from youtube_studio_mcp.core.config import ConfigError, load_config


def run(*args: str, home: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, '-m', 'youtube_studio_mcp.cli', *args], capture_output=True, text=True, timeout=60,
                          env=child_env(YTS_HOME=home, YOUTUBE_CHANNEL_ID=CH) | env)


class Cli(unittest.TestCase):
    def test_status_offline(self) -> None:
        home = tmpdir('yts-cli-')
        r = run('status', home=home)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out['channel_id'], CH)
        self.assertFalse(out['auth']['authorized'])
        self.assertEqual(out['quota']['data_api_budget'], 10_000)

    def test_auth_init_without_secret(self) -> None:
        r = run('auth-init', home=tmpdir('yts-cli-'))
        self.assertEqual(r.returncode, 2)
        self.assertIn('client_secret.json', r.stderr)

    def test_wrong_secret_file_is_a_message_not_a_traceback(self) -> None:
        home = Path(tmpdir('yts-cli-'))
        (home / 'broken.json').write_text('<html>')
        for name, why in (('missing.json', 'no such file'), ('.', 'no such file'), ('broken.json', 'is not the JSON file')):
            with self.subTest(name):
                r = run('auth-init', '--client-secret', str(home / name), home=str(home / 'config'))
                self.assertEqual(r.returncode, 2)
                self.assertIn(why, r.stderr)
                self.assertNotIn('Traceback', r.stderr)

    def test_bad_config_is_a_message_not_a_traceback(self) -> None:
        r = run('status', home=tmpdir('yts-cli-'), YTS_CDP_ENDPOINT='http://10.0.0.5:9222')
        self.assertEqual(r.returncode, 2)
        self.assertIn('loopback', r.stderr)
        self.assertNotIn('Traceback', r.stderr)

    def test_browser_address_is_loopback_only(self) -> None:
        for bad in ('http://0.0.0.0:9222', 'http://127.0.0.1.example.com:9222', 'http://localhost@example.com:9222',
                    'http://127.0.0.1:9222/path', 'https://example.com', 'ws://127.0.0.1:9222'):
            with self.subTest(bad), self.assertRaises(ConfigError):
                load_config({'YTS_CDP_ENDPOINT': bad})
        for good in ('http://127.0.0.1:9222', 'http://localhost:9333'):
            self.assertEqual(load_config({'YTS_CDP_ENDPOINT': good}).cdp_endpoint, good)

    def test_whoami_detects_wrong_channel(self) -> None:
        from youtube_studio_mcp import cli
        cfg = load_config({'YTS_HOME': tmpdir('yts-cli-'), 'YOUTUBE_CHANNEL_ID': CH})
        for token_channel, code in ((OTHER, 4), (CH, 0)):
            fake_discovery = types.SimpleNamespace(build=lambda *a, _c=token_channel, **k: FakeYouTube([], _c))
            with mock.patch.dict(sys.modules, {'googleapiclient.discovery': fake_discovery}), \
                    mock.patch.object(cli.oauth, 'load_credentials', return_value=None):
                self.assertEqual(cli._whoami(cfg), code)


if __name__ == '__main__':
    unittest.main(verbosity=2)
