import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import check_public_image as check


REF = 'hinoshiba/workbench@sha256:' + '1' * 64
CONFIG = 'sha256:' + '2' * 64


def example():
    vulnerability = dict(PkgName='tar', VulnerabilityID='GHSA-example', Severity='HIGH',
                         InstalledVersion='1', PkgPath='usr/lib/a/package.json')
    os_group = dict(Class='os-pkgs', Type='ubuntu', Target=REF + ' (ubuntu 24.04)',
                    Packages=[dict(Name='libc', Version='1')])
    packages = dict(Class='lang-pkgs', Type='node-pkg', Target='Node.js', Vulnerabilities=[vulnerability],
                    Packages=[dict(Name='npm', Version='1', FilePath='usr/local/lib/node_modules/npm/package.json')])
    python = dict(Class='lang-pkgs', Type='python-pkg', Target='Python', Packages=[
        dict(Name='pip', Version='2', FilePath='usr/local/lib/python3.14/site-packages/pip-2.dist-info/METADATA')])
    compose = dict(Class='lang-pkgs', Type='gobinary', Target='usr/libexec/docker/cli-plugins/docker-compose',
                   Packages=[dict(Name='github.com/docker/compose/v9', Version='v9.0.0', Relationship='root')])
    return dict(SchemaVersion=2, Trivy=dict(Version=check.TRIVY_VERSION), ArtifactType='container_image',
                ArtifactName=REF, Metadata=dict(ImageID=CONFIG, ImageConfig=dict(os='linux', architecture='arm64')),
                Results=[os_group, packages, python, compose])


class PublicImageSecurityTests(unittest.TestCase):
    def test_same_total_cannot_hide_a_new_package_path_or_advisory(self):
        report = example()
        previous, _ = check.read_findings(report, REF, CONFIG)
        known = {key: ('HIGH', False) for key in previous}
        for field, changed in (('PkgName', 'other'), ('PkgPath', 'usr/lib/b/package.json'), ('VulnerabilityID', 'GHSA-new')):
            with self.subTest(field=field):
                new = copy.deepcopy(report)
                new['Results'][1]['Vulnerabilities'][0][field] = changed
                findings, secrets = check.read_findings(new, REF, CONFIG)
                text, failed = check.summary(REF, CONFIG, findings, secrets, known)
                self.assertTrue(failed)
                self.assertIn('1 new or escalated, 1 no longer', text)

    def test_escalation_fails_and_removal_and_available_fixes_are_reported(self):
        report = example()
        findings, _ = check.read_findings(report, REF, CONFIG)
        known = {key: ('HIGH', False) for key in findings}
        item = report['Results'][1]['Vulnerabilities'][0]
        item.update(Severity='CRITICAL', FixedVersion='1.2.3')
        findings, secrets = check.read_findings(report, REF, CONFIG)
        text, failed = check.summary(REF, CONFIG, findings, secrets, known)
        self.assertTrue(failed)
        self.assertIn('HIGH → CRITICAL', text)
        self.assertIn('NEW FIX AVAILABLE', text)
        item['Severity'] = 'LOW'
        findings, secrets = check.read_findings(report, REF, CONFIG)
        text, failed = check.summary(REF, CONFIG, findings, secrets, known)
        self.assertFalse(failed)
        self.assertIn('NO LONGER HIGH/CRITICAL HIGH GHSA-example', text)

    def test_complete_inventories_allow_zero_findings_and_genuine_upstream_removal(self):
        report = example()
        old, _ = check.read_findings(report, REF, CONFIG)
        del report['Results'][1]['Vulnerabilities']
        findings, secrets = check.read_findings(report, REF, CONFIG)
        for known in ({}, {key: ('HIGH', False) for key in old}):
            text, failed = check.summary(REF, CONFIG, findings, secrets, known)
            self.assertFalse(failed)
            self.assertIn(f'{len(known)} no longer HIGH/CRITICAL', text)

    def test_missing_empty_and_unrelated_inventories_cannot_report_resolved_findings(self):
        for index, component in enumerate(('OS', 'npm', 'pip', 'Docker Compose')):
            for missing in ('analyzer', 'packages', 'identity'):
                with self.subTest(component=component, missing=missing):
                    report = example()
                    group = report['Results'][index]
                    if missing == 'analyzer':
                        report['Results'].remove(group)
                    elif missing == 'packages':
                        group['Packages'].clear()
                    elif component == 'OS':
                        group['Packages'] = [{}]
                    elif component == 'Docker Compose':
                        group['Target'] = 'usr/bin/another-go-binary'
                    else:
                        group['Packages'][0]['FilePath'] = 'workspace/project/' + group['Packages'][0]['FilePath']
                    with self.assertRaisesRegex(check.CheckError, component):
                        check.read_findings(report, REF, CONFIG)
        report = example()
        for name, relationship in (('stdlib', 'direct'), ('example.invalid/another-module/v5', 'root'),
                                   ('github.com/docker/compose/v2', 'direct')):
            with self.subTest(name=name, relationship=relationship):
                report['Results'][3]['Packages'] = [dict(Name=name, Version='1', Relationship=relationship)]
                with self.assertRaisesRegex(check.CheckError, 'Docker Compose'):
                    check.read_findings(report, REF, CONFIG)
        for name in ('github.com/docker/compose', 'github.com/docker/compose/v16'):
            report['Results'][3]['Packages'] = [dict(Name=name, Version='new', Relationship='root')]
            check.read_findings(report, REF, CONFIG)

    def test_secret_matches_at_every_severity_report_only_rule_and_count(self):
        report = example()
        marker = 'do-not-print-this-fixture'
        report['Results'].append(dict(Class='secret', Target=marker,
                                      Secrets=[dict(RuleID='test-rule', Severity=level, Match=marker, Code=marker)
                                               for level in check.SEVERITIES]))
        findings, secrets = check.read_findings(report, REF, CONFIG)
        text, failed = check.summary(REF, CONFIG, findings, secrets, {key: ('HIGH', False) for key in findings})
        self.assertTrue(failed)
        self.assertIn('secret rule test-rule × 5', text)
        self.assertNotIn(marker, text)

    def test_malformed_reports_and_platform_or_image_mismatches_fail_closed(self):
        for change in (lambda d: d.update(Results={}), lambda d: d.update(Results=[]),
                       lambda d: d['Metadata'].update(ImageID='wrong'),
                       lambda d: d['Metadata']['ImageConfig'].update(architecture='amd64'),
                       lambda d: d['Results'][0].update(Secrets='wrong'),
                       lambda d: d['Results'][1]['Vulnerabilities'][0].pop('VulnerabilityID')):
            with self.subTest(change=change):
                data = example()
                change(data)
                with self.assertRaises((ValueError, KeyError, check.CheckError)):
                    check.read_findings(data, REF, CONFIG)
        for output, status in ((b'sensitive fixture is not JSON', 0), (b'sensitive fixture', 1)):
            with patch.object(check.subprocess, 'run', return_value=subprocess.CompletedProcess([], status, output)) as scan:
                with self.assertRaises(check.CheckError) as error:
                    check.scan('/trivy', Path('/tmp'), REF)
                self.assertNotIn('sensitive', str(error.exception))
                args = scan.call_args.args[0]
                self.assertEqual(args[args.index('--cache-backend') + 1], 'memory')

    def test_oci_resolution_uses_the_only_linux_arm64_child_and_verifies_its_config(self):
        registry = Mock()
        descriptor = dict(mediaType=check.MANIFEST, digest=REF.partition('@')[2],
                          platform=dict(os='linux', architecture='arm64'))
        amd = dict(descriptor, platform=dict(os='linux', architecture='amd64'))
        registry.tagged_index.return_value = dict(manifests=[amd, descriptor])
        registry.json.side_effect = [dict(config=dict(digest=CONFIG)), dict(os='linux', architecture='arm64')]
        with patch.object(check, 'Registry', return_value=registry):
            self.assertEqual(check.resolve_image('hinoshiba/workbench'), (REF, CONFIG))
            for children in ([amd], [descriptor, descriptor]):
                registry.tagged_index.return_value = dict(manifests=children)
                with self.assertRaises(ValueError):
                    check.resolve_image('hinoshiba/workbench')

    def test_oci_environment_allows_absent_values_and_never_prints_invalid_entries(self):
        descriptor = dict(mediaType=check.MANIFEST, digest=REF.partition('@')[2],
                          platform=dict(os='linux', architecture='arm64'))
        registry = Mock()
        registry.tagged_index.return_value = dict(manifests=[descriptor])
        allowed = ({}, {'config': None}, {'config': {}}, {'config': {'Env': None}}, {'config': {'Env': []}},
                   {'config': {'Env': ['EMPTY=', 'VALUE=a=b', 'key.with-dash=value', 'VALUE=two']}})
        rejected = ({'config': []}, {'config': {'Env': 'PRIVATE_FIXTURE=value'}}, {'config': {'Env': [1]}},
                    {'config': {'Env': ['PRIVATE_FIXTURE']}}, {'config': {'Env': ['=PRIVATE_FIXTURE']}})
        for settings in (*allowed, *rejected):
            registry.json.reset_mock()
            registry.json.side_effect = [dict(config=dict(digest=CONFIG)), dict(os='linux', architecture='arm64', **settings)]
            with self.subTest(settings=settings), patch.object(check, 'Registry', return_value=registry):
                if settings in allowed:
                    self.assertEqual(check.resolve_image('hinoshiba/workbench'), (REF, CONFIG))
                else:
                    with self.assertRaises(check.InvalidImageEnvironment) as error:
                        check.resolve_image('hinoshiba/workbench')
                    self.assertNotIn('PRIVATE_FIXTURE', str(error.exception))
            self.assertEqual(registry.json.call_count, 2)

    def test_reviewed_identities_match_both_scanned_baselines(self):
        data = json.loads(check.BASELINE.read_bytes())
        for name in check.IMAGES:
            baseline = check.reviewed(data, name)
            self.assertGreater(len(baseline), 0)
            self.assertEqual(len(baseline), len(set(baseline)))
