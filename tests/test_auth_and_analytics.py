"""OAuth state check, token file mode, analytics rows, retention mapped to chapters."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from fakes import RetentionAnalytics, make_client, tmpdir, video

from youtube_studio_mcp.api_layer.oauth import AuthRequired, _write_private, finish_auth, install_client_secret
from youtube_studio_mcp.core.config import load_config


class OAuthState(unittest.TestCase):
    def test_only_a_desktop_client_file_is_taken(self) -> None:
        cfg, source = self.cfg(), Path(tmpdir('secret-')) / 'client_secret_1.json'
        for text in ('{', '1', 'null', '[]', '"installed"', '{"web": {}}', '{"installed": 1}'):
            with self.subTest(text):
                source.write_text(text)
                with self.assertRaises(AuthRequired):
                    install_client_secret(cfg, source)
                self.assertEqual(source.read_text(), text)
                self.assertFalse(cfg.client_secret_path.exists())

    def cfg(self):
        cfg = load_config({'YTS_HOME': tmpdir('auth-')})
        cfg.ensure_home()
        cfg.pending_auth_path.write_text(json.dumps({'state': 'S-good', 'code_verifier': 'v'}))
        return cfg

    def test_state_from_another_login_is_refused(self) -> None:
        with self.assertRaises(AuthRequired) as e:
            finish_auth(self.cfg(), 'http://localhost:8765/?state=S-old&code=abc')
        self.assertIn('state mismatch', str(e.exception))

    def test_token_file_is_private_even_over_a_stale_tmp(self) -> None:
        p = Path(tmpdir('tok-')) / 'token.json'
        p.with_suffix('.tmp').write_text('{}')
        p.with_suffix('.tmp').chmod(0o644)
        _write_private(p, {'refresh_token': 'x'})
        self.assertEqual(oct(p.stat().st_mode & 0o777), '0o600')

    def test_downloaded_secret_is_moved_and_the_installed_one_is_never_deleted(self) -> None:
        cfg, source = self.cfg(), Path(tmpdir('downloads-')) / 'client_secret_1.json'
        source.write_text('{"installed": {}}')
        installed = install_client_secret(cfg, source)
        self.assertFalse(source.exists())
        self.assertEqual(oct(installed.stat().st_mode & 0o777), '0o600')
        source.symlink_to(installed)
        for same in (installed, source):
            self.assertEqual(install_client_secret(cfg, same).read_text(), '{"installed": {}}')

    def test_secret_behind_a_link_is_refused_and_left_alone(self) -> None:
        cfg, folder = self.cfg(), Path(tmpdir('downloads-'))
        real, link = folder / 'client_secret_1.json', folder / 'link.json'
        real.write_text('{"installed": {}}')
        for make in (link.symlink_to, link.hardlink_to):
            make(real)
            with self.assertRaisesRegex(AuthRequired, 'is a link'):
                install_client_secret(cfg, link)
            self.assertTrue(real.exists() and link.exists())
            self.assertFalse(cfg.client_secret_path.exists())
            link.unlink()

    def test_matching_state_reaches_the_code_check(self) -> None:
        with self.assertRaises(AuthRequired) as e:
            finish_auth(self.cfg(), 'http://localhost:8765/?state=S-good')
        self.assertIn('no ?code=', str(e.exception))


class Analytics(unittest.TestCase):
    def test_channel_totals_come_from_rows(self) -> None:
        c, _ = make_client([video('episodevid1', 'PT10M')])
        self.assertEqual(c.channel_analytics()['totals'].get('views'), 42)

    def test_previous_period_is_adjacent_and_equal(self) -> None:
        c, _ = make_client([])
        out = c.channel_analytics('2026-12-08', '2026-12-14', compare_previous=True)
        self.assertEqual(out['previous']['period'], ['2026-12-01', '2026-12-07'])
        self.assertEqual(out['previous']['change_pct'], {'views': 0.0})
        self.assertNotIn('previous', c.channel_analytics('2026-12-08', '2026-12-14'))

    def test_breakdown_filters_by_video_and_source(self) -> None:
        c, _ = make_client([video('episodevid1', 'PT10M')])
        out = c.analytics_breakdown('search_terms', 'episodevid1', end_date='2026-12-20')
        q = c._yta.calls[-1]
        self.assertEqual(q['filters'], 'video==episodevid1;insightTrafficSourceType==YT_SEARCH')
        self.assertEqual(out['period'], ['2026-12-01', '2026-12-20'])
        self.assertIn('untrusted', out)
        for bad in (('nonsense', None), ('video', 'episodevid1')):
            with self.assertRaises(ValueError):
                c.analytics_breakdown(*bad)

    def test_retention_point_names_its_chapter(self) -> None:
        desc = 'Intro.\n\n0:00 Начало\n6:00 Середина\n12:00 Итог'
        c, _ = make_client([video('episodevid1', 'PT16M40S', description=desc)])
        c._yta = RetentionAnalytics()
        curve = c.video_analytics('episodevid1')['retention_5pct']
        self.assertEqual(curve, [{'at': '8:20', 'pct_of_video': 50, 'still_watching': 0.4, 'vs_similar': 0.6,
                                  'chapter': 'Середина'}])


if __name__ == '__main__':
    unittest.main(verbosity=2)
