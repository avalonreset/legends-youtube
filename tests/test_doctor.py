import argparse
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from legends_ytdlp.batch import create_batch_from_urls, preflight_batch, preflight_ok
from legends_ytdlp.cli import cmd_doctor, cmd_run
from legends_ytdlp.doctor import Check, ejs_check, js_runtime_check, overall_ok, run_doctor
from legends_ytdlp.mullvad import MullvadStatus, MullvadSetting
from legends_ytdlp.process import CommandResult
from legends_ytdlp.tools import ToolInfo


class OptionalVpnTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name in ['ytdlp', 'ffmpeg']:
            self.stack.enter_context(patch('legends_ytdlp.doctor.find_' + name,
                return_value=ToolInfo(name, Path(name), 'test', True, 'ready')))

    def test_ordinary_doctor_does_not_probe_vpn_or_account(self):
        with patch('legends_ytdlp.doctor.find_mullvad') as tool, \
             patch('legends_ytdlp.doctor.mullvad_status') as status, \
             patch('legends_ytdlp.doctor.read_env_file') as account:
            self.assertTrue(overall_ok(run_doctor()))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cmd_doctor(argparse.Namespace(production=False, require_connected=False)), 0)
            tool.assert_not_called()
            status.assert_not_called()
            account.assert_not_called()

    def test_explicit_connected_doctor_requires_missing_vpn(self):
        with patch('legends_ytdlp.doctor.find_mullvad', return_value=ToolInfo('mullvad', None, None, False, 'missing')), \
             patch('legends_ytdlp.doctor.mullvad_status', return_value=MullvadStatus(False, False, '', 'missing')), \
             patch('legends_ytdlp.doctor.read_env_file', return_value={}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cmd_doctor(argparse.Namespace(production=False, require_connected=True)), 1)

    def test_production_doctor_still_checks_vpn_posture(self):
        with patch('legends_ytdlp.doctor.find_mullvad', return_value=ToolInfo('mullvad', Path('mullvad'), 'test', True, 'ready')), \
             patch('legends_ytdlp.doctor.mullvad_status', return_value=MullvadStatus(True, True, 'Connected')), \
             patch('legends_ytdlp.doctor.read_env_file', return_value={'MULLVAD_ACCOUNT_NUMBER': 'fixture'}), \
             patch('legends_ytdlp.doctor.find_js_runtime', return_value=ToolInfo('js', Path('node'), 'test', True, 'ready')):
            with contextlib.ExitStack() as stack:
                for name in ['lockdown_setting', 'split_tunnel_setting', 'lan_setting', 'auto_connect_setting']:
                    stack.enter_context(patch('legends_ytdlp.doctor.' + name, return_value=MullvadSetting(True, 'off', 'on')))
                checks = run_doctor(production=True)
                self.assertIn('mullvad lockdown', [check.name for check in checks])
                self.assertFalse(overall_ok(checks, require_connected=True))

    def test_optional_failures_ignored_but_required_tool_failure_preserved(self):
        vpn = [Check(name, False, 'missing') for name in ['mullvad', '.env account', 'mullvad connected', 'mullvad lockdown']]
        self.assertTrue(overall_ok(vpn))
        self.assertFalse(overall_ok(vpn, require_connected=True))
        self.assertFalse(overall_ok(vpn + [Check('yt-dlp', False, 'missing')]))

    def test_default_preflight_and_run_work_without_vpn(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch('legends_ytdlp.batch.BATCHES_DIR', Path(tmp) / 'batches'), \
             patch('legends_ytdlp.batch.REPORTS_DIR', Path(tmp) / 'reports'), \
             patch('legends_ytdlp.doctor.find_mullvad') as vpn, \
             patch('legends_ytdlp.doctor.read_env_file') as account, \
             patch('legends_ytdlp.cli.shutdown_connection') as shutdown, \
             patch('legends_ytdlp.cli.recover_connection') as recover:
            paths = create_batch_from_urls(urls=['https://example.com/fixture'], name='no-vpn', output_dir=str(Path(tmp) / 'out'))
            self.assertTrue(preflight_ok(preflight_batch(paths.manifest)))
            args = argparse.Namespace(manifest=str(paths.manifest), with_vpn=False, dry_run=False,
                bulk=False, recover_vpn=True, vpn_recovery_attempts=0, vpn_recovery_wait=0,
                yes=True, show_output=False, keep_vpn=False)
            with patch('legends_ytdlp.cli.run_batch', return_value=CommandResult(('yt-dlp',), 0, '', '')) as download, \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cmd_run(args), 0)
                download.assert_called_once()
            vpn.assert_not_called()
            account.assert_not_called()
            recover.assert_not_called()
            shutdown.assert_not_called()

    def test_doctor_reports_ytdlp_ejs_as_advisory_and_help_is_cross_platform(self):
        from legends_ytdlp.cli import build_parser

        with patch(
            'legends_ytdlp.doctor.find_ytdlp_ejs',
            return_value=ToolInfo('yt-dlp-ejs', None, None, False, 'yt_dlp_ejs not installed (advisory)'),
        ):
            checks = run_doctor(offline=True)
            ejs_checks = [c for c in checks if c.name == 'yt-dlp-ejs']
            self.assertEqual(len(ejs_checks), 1)
            self.assertFalse(ejs_checks[0].ok)
            self.assertFalse(ejs_checks[0].required)
            self.assertTrue(overall_ok(checks))

        parser = build_parser()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit):
                parser.parse_args(['yt-dlp', '--help'])
        help_text = buf.getvalue()
        self.assertNotIn('Windows yt-dlp.exe', help_text)

    def test_ejs_check_reports_version_pairing_and_warns_on_mismatch(self):
        ytdlp = ToolInfo('yt-dlp', Path('yt-dlp'), '2026.12.12', True, 'yt-dlp found')

        # Matched pairing passes cleanly
        matched_tool = ToolInfo('yt-dlp-ejs', Path('yt_dlp_ejs/__init__.py'), '0.9.0', True, 'yt_dlp_ejs installed')
        matched = ejs_check(matched_tool, expected_version='0.9.0', ytdlp=ytdlp)
        self.assertTrue(matched.ok)
        self.assertFalse(matched.required)
        self.assertIn('0.9.0', matched.detail)
        self.assertIn('2026.12.12', matched.detail)

        # Mismatched pairing warns non-blocking with exact sync command
        stale_tool = ToolInfo('yt-dlp-ejs', Path('yt_dlp_ejs/__init__.py'), '0.8.0', True, 'yt_dlp_ejs installed')
        mismatched = ejs_check(stale_tool, expected_version='0.9.0', ytdlp=ytdlp)
        self.assertFalse(mismatched.ok)
        self.assertFalse(mismatched.required)
        self.assertIn('mismatch', mismatched.detail)
        self.assertIn('0.8.0', mismatched.detail)
        self.assertIn('0.9.0', mismatched.detail)
        self.assertIn('2026.12.12', mismatched.detail)
        self.assertIn('yt-dlp[default]', mismatched.detail)

        # Missing ejs with known expected version names the expected version and >=2026.12.12 floor
        missing_tool = ToolInfo('yt-dlp-ejs', None, None, False, 'yt_dlp_ejs not installed')
        missing = ejs_check(missing_tool, expected_version='0.9.0', ytdlp=ytdlp)
        self.assertFalse(missing.ok)
        self.assertFalse(missing.required)
        self.assertIn('0.9.0', missing.detail)
        self.assertIn('2026.12.12', missing.detail)
        self.assertIn('yt-dlp[default]>=2026.12.12', missing.detail)

        # Installed ejs with unknown metadata version warns when expected version is known
        unknown_ver_tool = ToolInfo('yt-dlp-ejs', Path('yt_dlp_ejs/__init__.py'), None, True, 'yt_dlp_ejs installed')
        unknown = ejs_check(unknown_ver_tool, expected_version='0.9.0', ytdlp=ytdlp)
        self.assertFalse(unknown.ok)
        self.assertFalse(unknown.required)
        self.assertIn('unknown', unknown.detail)
        self.assertIn('0.9.0', unknown.detail)

        # Installed ejs without discoverable expected version (e.g. standalone binary) passes and reports version
        standalone = ejs_check(matched_tool, expected_version=None, ytdlp=ytdlp)
        self.assertTrue(standalone.ok)
        self.assertFalse(standalone.required)
        self.assertIn('0.9.0', standalone.detail)

    def test_doctor_cli_warns_non_blocking_on_ejs_mismatch_and_passes_when_paired(self):
        import json

        ytdlp = ToolInfo('yt-dlp', Path('yt-dlp'), '2026.12.12', True, 'yt-dlp found')
        stale_ejs = ToolInfo('yt-dlp-ejs', Path('yt_dlp_ejs/__init__.py'), '0.8.0', True, 'yt_dlp_ejs installed')
        paired_ejs = ToolInfo('yt-dlp-ejs', Path('yt_dlp_ejs/__init__.py'), '0.9.0', True, 'yt_dlp_ejs installed')

        with (
            patch('legends_ytdlp.doctor.find_ytdlp', return_value=ytdlp),
            patch('legends_ytdlp.doctor.expected_ytdlp_ejs_version', return_value='0.9.0'),
            patch('legends_ytdlp.doctor.find_ytdlp_ejs', return_value=stale_ejs),
        ):
            text_out = io.StringIO()
            with contextlib.redirect_stdout(text_out):
                rc_text = cmd_doctor(argparse.Namespace(production=False, require_connected=False, offline=True, text=True))
            self.assertEqual(rc_text, 0)
            self.assertIn('[WARN] yt-dlp-ejs:', text_out.getvalue())
            self.assertIn('0.8.0', text_out.getvalue())
            self.assertIn('0.9.0', text_out.getvalue())

            json_out = io.StringIO()
            with contextlib.redirect_stdout(json_out):
                rc_json = cmd_doctor(argparse.Namespace(production=False, require_connected=False, offline=True, text=False))
            self.assertEqual(rc_json, 0)
            payload = json.loads(json_out.getvalue())
            self.assertTrue(payload['ok'])
            ejs_entry = next(item for item in payload['checks'] if item['name'] == 'yt-dlp-ejs')
            self.assertFalse(ejs_entry['ok'])
            self.assertFalse(ejs_entry['required'])
            self.assertIn('mismatch', ejs_entry['detail'])

        with (
            patch('legends_ytdlp.doctor.find_ytdlp', return_value=ytdlp),
            patch('legends_ytdlp.doctor.expected_ytdlp_ejs_version', return_value='0.9.0'),
            patch('legends_ytdlp.doctor.find_ytdlp_ejs', return_value=paired_ejs),
        ):
            paired_out = io.StringIO()
            with contextlib.redirect_stdout(paired_out):
                rc_paired = cmd_doctor(argparse.Namespace(production=False, require_connected=False, offline=True, text=True))
            self.assertEqual(rc_paired, 0)
            self.assertIn('[PASS] yt-dlp-ejs:', paired_out.getvalue())
            self.assertIn('0.9.0', paired_out.getvalue())

    def test_doctor_offline_surfaces_advisory_js_runtime_and_deno_hint(self):
        import json

        missing_js = ToolInfo('yt-dlp JS runtime', None, None, False, 'deno, node, quickjs, or bun not found')
        present_js = ToolInfo('yt-dlp JS runtime', Path('deno'), 'deno 2.9.9', True, 'deno')

        advisory_missing = js_runtime_check(missing_js, required=False)
        self.assertFalse(advisory_missing.ok)
        self.assertFalse(advisory_missing.required)
        self.assertIn('yt-dlp[default,deno]', advisory_missing.detail)

        required_missing = js_runtime_check(missing_js, required=True)
        self.assertFalse(required_missing.ok)
        self.assertTrue(required_missing.required)
        self.assertIn('yt-dlp[default,deno]', required_missing.detail)

        with patch('legends_ytdlp.doctor.find_js_runtime', return_value=missing_js):
            checks = run_doctor(offline=True)
            js_checks = [c for c in checks if c.name == 'yt-dlp JS runtime']
            self.assertEqual(len(js_checks), 1)
            self.assertFalse(js_checks[0].ok)
            self.assertFalse(js_checks[0].required)
            self.assertIn('yt-dlp[default,deno]', js_checks[0].detail)
            self.assertTrue(overall_ok(checks))

            text_out = io.StringIO()
            with contextlib.redirect_stdout(text_out):
                rc_text = cmd_doctor(argparse.Namespace(production=False, require_connected=False, offline=True, text=True))
            self.assertEqual(rc_text, 0)
            self.assertIn('[WARN] yt-dlp JS runtime:', text_out.getvalue())
            self.assertIn('yt-dlp[default,deno]', text_out.getvalue())

            json_out = io.StringIO()
            with contextlib.redirect_stdout(json_out):
                rc_json = cmd_doctor(argparse.Namespace(production=False, require_connected=False, offline=True, text=False))
            self.assertEqual(rc_json, 0)
            payload = json.loads(json_out.getvalue())
            self.assertTrue(payload['ok'])
            js_entry = next(item for item in payload['checks'] if item['name'] == 'yt-dlp JS runtime')
            self.assertFalse(js_entry['ok'])
            self.assertFalse(js_entry['required'])
            self.assertIn('yt-dlp[default,deno]', js_entry['detail'])

        with patch('legends_ytdlp.doctor.find_js_runtime', return_value=present_js):
            present_out = io.StringIO()
            with contextlib.redirect_stdout(present_out):
                rc_present = cmd_doctor(argparse.Namespace(production=False, require_connected=False, offline=True, text=True))
            self.assertEqual(rc_present, 0)
            self.assertIn('[PASS] yt-dlp JS runtime:', present_out.getvalue())
            self.assertIn('deno 2.9.9', present_out.getvalue())

        # Production mode requires a JS runtime and does not emit duplicate checks
        with (
            patch('legends_ytdlp.doctor.find_mullvad', return_value=ToolInfo('mullvad', Path('mullvad'), 'test', True, 'ready')),
            patch('legends_ytdlp.doctor.mullvad_status', return_value=MullvadStatus(True, True, 'Connected')),
            patch('legends_ytdlp.doctor.read_env_file', return_value={'MULLVAD_ACCOUNT_NUMBER': 'fixture'}),
            patch('legends_ytdlp.doctor.find_js_runtime', return_value=missing_js),
        ):
            with contextlib.ExitStack() as stack:
                for name in ['lockdown_setting', 'split_tunnel_setting', 'lan_setting', 'auto_connect_setting']:
                    stack.enter_context(patch('legends_ytdlp.doctor.' + name, return_value=MullvadSetting(True, 'on', 'on')))
                prod_checks = run_doctor(production=True)
                prod_js_checks = [c for c in prod_checks if c.name == 'yt-dlp JS runtime']
                self.assertEqual(len(prod_js_checks), 1)
                self.assertTrue(prod_js_checks[0].required)
                self.assertFalse(prod_js_checks[0].ok)
                self.assertFalse(overall_ok(prod_checks, require_connected=True))


if __name__ == '__main__':
    unittest.main()
