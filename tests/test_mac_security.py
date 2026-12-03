import contextlib
import io
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import check_mac_security as audit


class MacSecurityTests(unittest.TestCase):
    def test_docker_cna_semver_boundaries(self):
        api = 'CVE-2026-114409'
        hub = 'CVE-2026-123082'
        for number, expected in (('3.99.99', []), ('4.38.99', []), ('4.39.0', [api]), ('4.42.99', [api]),
                                 ('4.43.0', [api, hub]), ('4.93.99', [api, hub]), ('4.94.0', [api]),
                                 ('4.96.99', [api]), ('4.97.0', []), ('4.101.0', [])):
            with self.subTest(version=number):
                actual = audit.matches(audit.DOCKER_DESKTOP, audit.stable_version(number))
                self.assertEqual([row.identifier for row in actual], expected)

    def test_apple_installer_receipt_requires_the_official_package_and_stable_version(self):
        receipt = {'pkgid': audit.APPLE_RECEIPT, 'pkg-version': '1.0.0'}
        for data, expected in [(receipt, (1, 0, 0)), (dict(receipt, pkgid='third.party'), None),
                               ({'pkgid': audit.APPLE_RECEIPT, 'pkg-version': '1.6.0-dev'}, None),
                               ({}, None), ([], None), (None, None)]:
            output = plistlib.dumps(data).decode() if data is not None else 'invalid'
            with patch.object(audit, 'read_command', return_value=output) as command:
                self.assertEqual(audit.package_version(), expected)
                command.assert_called_once_with(['/usr/sbin/pkgutil', '--pkg-info-plist', audit.APPLE_RECEIPT])

    def test_apple_build_and_forwarding_package_version_ranges(self):
        contents, paths, race, tcp = ('GHSA-2v2q-4q35-h585', 'GHSA-g57j-434g-5xj2',
                                     'GHSA-fqxg-rrf3-358v', 'GHSA-wg28-286f-56v6')
        for number, expected in [('0.2.9', [contents, paths]), ('0.3.0', [contents, paths, tcp]),
                                 ('1.0.0', [contents, paths, tcp]), ('1.1.0', [contents, paths, tcp]),
                                 ('1.1.1', [paths]), ('1.2.0', [race]), ('1.5.99', [race]),
                                 ('1.6.0', []), ('1.7.1', [])]:
            with self.subTest(version=number):
                matches = audit.matches(audit.APPLE_PACKAGE, audit.stable_version(number))
                self.assertEqual([entry.identifier for entry in matches], expected)

    def test_apple_environment_issue_applies_to_the_launching_cli(self):
        for component, version, affected in ((audit.APPLE_CLI, '1.1.99', True), (audit.APPLE_CLI, '1.2.0', False),
                                             (audit.APPLE_SERVER, '1.1.99', False)):
            self.assertEqual(bool(audit.matches(component, audit.stable_version(version))), affected)

    def test_versions_and_nonstandard_commands_are_not_guessed(self):
        for text in ('4.97.0-rc.1', '4.97.0+local', '4.097.0', '4.97', 'Docker version 29.5.3', '9' * 5000 + '.0.0', None):
            self.assertIsNone(audit.stable_version(text))
        with patch.object(audit, 'read_command') as command:
            self.assertIsNone(audit.cli_version('/fixture/bin/container'))
            command.assert_not_called()
            command.return_value = 'container CLI version 1.2.3 (build: release, commit: abc123)'
            self.assertEqual(audit.cli_version(audit.CLI_PATHS[0]), (1, 2, 3))
            command.return_value = 'container CLI version 1.2.3 (build: debug, commit: abc123)'
            self.assertIsNone(audit.cli_version(audit.CLI_PATHS[0]))

    def test_idle_missing_or_unknown_service_is_never_queried(self):
        for listing in (None, 'unrecognized', 'PID Status Label', 'PID Status Label\n- 0 com.apple.container.apiserver',
                        'PID Status Label\n4 0 com.apple.container.machine-apiserver'):
            with self.subTest(listing=listing), patch.object(audit, 'read_command', return_value=listing) as command:
                version, status = audit.running_server(audit.CLI_PATHS[0])
                self.assertIsNone(version)
                self.assertIn('未確認', status)
                command.assert_called_once_with(['/bin/launchctl', 'list'])

        with patch.object(audit, 'read_command', return_value='PID Status Label\n43 0 com.apple.container.apiserver') as command:
            version, status = audit.running_server(None)
            self.assertIsNone(version)
            self.assertIn('未確認', status)
            command.assert_called_once_with(['/bin/launchctl', 'list'])

    def test_running_service_reports_its_own_version(self):
        listing = 'PID Status Label\n357 0 com.apple.container.apiserver'
        records = '[{"appName":"container","buildType":"release","version":"1.1.0"},' \
                  '{"appName":"container-apiserver","buildType":"release","version":"1.7.1"}]'
        with patch.object(audit, 'read_command', side_effect=[listing, records]) as command:
            self.assertEqual(audit.running_server(audit.CLI_PATHS[0]), ((1, 7, 1), ''))
            self.assertEqual(command.call_args.args[0], [audit.CLI_PATHS[0], 'system', 'version', '--format', 'json'])
        for malformed in ('{}', '[]', 'not json', '[{"appName":"container","version":"1.1.0"}]'):
            with patch.object(audit, 'read_command', side_effect=[listing, malformed]):
                self.assertIsNone(audit.running_server(audit.CLI_PATHS[0])[0])

    def test_desktop_uses_the_bundle_identity_and_product_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            plist = Path(tmp) / 'Info.plist'
            info = dict(CFBundleIdentifier='com.docker.docker', CFBundleShortVersionString='4.80.0', CFBundleVersion='123456')
            for fmt in (plistlib.FMT_XML, plistlib.FMT_BINARY):
                plist.write_bytes(plistlib.dumps(info, fmt=fmt))
                self.assertEqual(audit.desktop_version(plist), (4, 80, 0))
            plist.write_bytes(plistlib.dumps(dict(info, CFBundleIdentifier='com.example.engine')))
            self.assertIsNone(audit.desktop_version(plist))
            for malformed in (b'<?xml version="1.0"?><plist>', b'not a property list'):
                plist.write_bytes(malformed)
                self.assertIsNone(audit.desktop_version(plist))

    def test_only_confirmed_advisories_fail_the_optional_check(self):
        for desktop, expected in (((4, 90, 0), 1), ((4, 99, 0), 0), (None, 0)):
            with patch.object(audit.platform, 'system', return_value='Darwin'), \
                    patch.object(audit.shutil, 'which', return_value=None), \
                    patch.object(audit, 'running_server', return_value=(None, '未確認')), \
                    patch.object(audit, 'package_version', return_value=None), \
                    patch.object(audit, 'desktop_version', return_value=desktop), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(audit.main(), expected)
                self.assertIn('未確認', out.getvalue())
                self.assertEqual('CVE-2026-114409' in out.getvalue(), bool(expected))
                if expected:
                    self.assertIn('Docker Desktop.app を 4.97.0 以降', out.getvalue())
        with patch.object(audit.platform, 'system', return_value='Darwin'), \
                patch.object(audit.shutil, 'which', return_value=audit.CLI_PATHS[0]), \
                patch.object(audit, 'cli_version', return_value=(1, 1, 9)), \
                patch.object(audit, 'running_server', return_value=((1, 7, 0), '')), \
                patch.object(audit, 'package_version', return_value=(1, 0, 0)), \
                patch.object(audit, 'desktop_version', return_value=(4, 45, 2)), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(audit.main(), 1)
            rows = out.getvalue().splitlines()
            self.assertEqual(rows[:4], ['Apple container CLI 1.1.9', 'Apple container API server 1.7.0',
                                        audit.APPLE_PACKAGE + ' 1.0.0', 'Docker Desktop.app 4.45.2'])
            self.assertEqual([row.split()[1] for row in rows if row.startswith('該当 ')],
                             ['GHSA-xwgf-4rc5-p4m4', 'GHSA-2v2q-4q35-h585', 'GHSA-g57j-434g-5xj2',
                              'GHSA-wg28-286f-56v6', 'CVE-2026-114409', 'CVE-2026-123082'])
            self.assertEqual(out.getvalue().count('対応 Apple container を 1.6.0 以降'), 1)
        with patch.object(audit.platform, 'system', return_value='Linux'), patch.object(audit, 'read_command') as command, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(audit.main(), 0)
            command.assert_not_called()
