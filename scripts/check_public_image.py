#!/usr/bin/env python3
"""Check a public arm64 image against reviewed findings without logging raw scanner output."""
import argparse
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from oci_registry import MANIFEST, InvalidImageEnvironment, Registry, digest, validated_execution_config


IMAGES = ('workbench', 'claude-codex')
TRIVY_VERSION = '0.77.0'
SEVERITIES = ('UNKNOWN', 'LOW', 'MEDIUM', 'HIGH', 'CRITICAL')
BASELINE = Path(__file__).resolve().parents[1] / 'docs/public-image-findings.json'


class CheckError(Exception):
    """An operator-facing error that includes no scanner or registry content."""


def resolve_image(repository):
    registry = Registry(repository + ':latest')
    index = registry.tagged_index()
    matches = [entry for entry in index['manifests'] if entry.get('platform', {}).get('os') == 'linux'
               and entry['platform'].get('architecture') == 'arm64']
    if len(matches) != 1 or matches[0]['mediaType'] not in (MANIFEST, 'application/vnd.docker.distribution.manifest.v2+json'):
        raise ValueError('Expected one Linux arm64 image manifest in the published index')
    selected = matches[0]
    manifest = registry.json('manifests', selected)
    config = registry.json('blobs', manifest['config'])
    validated_execution_config(config)
    if (config['os'], config['architecture']) != ('linux', 'arm64'):
        raise ValueError('The selected OCI config is not Linux arm64')
    return repository + '@' + digest(selected['digest']), digest(manifest['config']['digest'])


def scan(binary, cache, reference):
    command = [binary, 'image', '--image-src', 'remote', '--platform', 'linux/arm64', '--scanners', 'vuln,secret',
               '--image-config-scanners', 'secret', '--severity', ','.join(SEVERITIES), '--list-all-pkgs',
               '--format', 'json', '--quiet', '--disable-telemetry', '--ignorefile=', '--secret-config=', '--config=',
               '--cache-backend', 'memory', '--cache-dir', str(cache), '--timeout', '20m', reference]
    # Trivy reports can include matched credentials in JSON or diagnostics.
    # Keep the raw data in memory and keep local registry credentials out of this public check.
    with tempfile.TemporaryDirectory() as private:
        env = {key: value for key, value in os.environ.items()
               if key.lower() in ('path', 'http_proxy', 'https_proxy', 'no_proxy', 'ssl_cert_file', 'ssl_cert_dir')}
        env.update(HOME=private, DOCKER_CONFIG=private)
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                cwd=private, env=env, timeout=25 * 60)
    if result.returncode:
        raise CheckError(f'Trivy exited with code {result.returncode}. Check its release, network and database availability.')
    try:
        return json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        raise CheckError('Trivy returned malformed JSON') from None


def field(value):
    if not isinstance(value, str) or not value or not value.isprintable():
        raise ValueError('Invalid scanner or baseline field')
    return value


def entries(record, key):
    value = record.get(key, [])
    if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
        raise ValueError('Invalid Trivy result list')
    return value


def inventory_component(group):
    kind = group.get('Class')
    analyzer = group.get('Type')
    if kind != 'os-pkgs' and not (kind == 'lang-pkgs' and analyzer in ('node-pkg', 'python-pkg', 'gobinary')):
        return None
    packages = (p for p in entries(group, 'Packages')
                if all(isinstance(p.get(key), str) and p[key].strip() for key in ('Name', 'Version')))
    if kind == 'os-pkgs':
        return 'OS' if any(packages) else None
    if analyzer == 'node-pkg' and any(p['Name'] == 'npm' and p.get('FilePath', '').removeprefix('/') ==
                                      'usr/local/lib/node_modules/npm/package.json' for p in packages):
        return 'npm'
    if analyzer == 'python-pkg' and any(p['Name'] == 'pip' and re.fullmatch(
            r'/?usr/local/lib/python[0-9]+(?:\.[0-9]+)*t?/site-packages/pip-[^/]+\.dist-info/METADATA',
            p.get('FilePath', '')) for p in packages):
        return 'pip'
    if analyzer == 'gobinary' and re.fullmatch(r'/?usr/(?:local/)?lib(?:exec)?/docker/cli-plugins/docker-compose',
                                              group.get('Target', '')):
        if any(p.get('Relationship') == 'root' and re.fullmatch(r'github\.com/docker/compose(?:/v[0-9]+)?', p['Name'])
               for p in packages):
            return 'Docker Compose'
    return None


def read_findings(report, reference, config):
    metadata = report['Metadata']
    if (report['SchemaVersion'] != 2 or report['Trivy']['Version'] != TRIVY_VERSION
            or report['ArtifactType'] != 'container_image' or report['ArtifactName'] != reference
            or metadata['ImageID'] != config or metadata['ImageConfig']['os'] != 'linux'
            or metadata['ImageConfig']['architecture'] != 'arm64'):
        raise ValueError('Scanner version, artifact or image identity does not match the requested Linux arm64 image')
    findings = {}
    secrets = Counter()
    inventory = set()
    for group in entries(report, 'Results'):
        kind = field(group['Class'])
        for secret in entries(group, 'Secrets'):
            rule = secret['RuleID']
            if not isinstance(rule, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]+', rule):
                raise ValueError('Invalid scanner secret rule ID')
            secrets[rule] += 1
        inventory.add(inventory_component(group))
        for item in entries(group, 'Vulnerabilities'):
            severity = field(item['Severity'])
            if severity not in SEVERITIES:
                raise ValueError('Unknown scanner severity')
            if severity not in ('HIGH', 'CRITICAL'):
                continue
            target = field(group['Target'])
            if kind == 'os-pkgs':
                # Trivy prefixes the OS database target with the scanned artifact name.
                target = target.removeprefix(reference + ' ')
            package = (field(group['Type']), target, field(item['PkgName']), field(item['PkgPath']) if item.get('PkgPath') else '')
            key = (*package, field(item['VulnerabilityID']))
            installed = field(item['InstalledVersion'])
            fixed = field(item['FixedVersion']) if item.get('FixedVersion') else ''
            if key not in findings:
                findings[key] = (severity, set())
            previous, versions = findings[key]
            versions.add((installed, fixed))
            findings[key] = (max(previous, severity, key=SEVERITIES.index), versions)
    missing = {'OS', 'npm', 'pip', 'Docker Compose'} - inventory
    if missing:
        raise CheckError('Missing Trivy package inventory for ' + ', '.join(sorted(missing)))
    return findings, secrets


def reviewed(baseline, image):
    digest(baseline['manifests'][image])
    findings = {}
    for group in baseline['groups']:
        if image not in group['images']:
            continue
        location = (field(group['type']), field(group['target']), field(group['package']), group.get('path', ''))
        if type(group['fixAvailable']) is not bool:
            raise ValueError('Missing reviewed fix status')
        for severity, advisories in group['advisories'].items():
            if severity not in ('HIGH', 'CRITICAL') or not isinstance(advisories, list):
                raise ValueError('Invalid reviewed advisory list')
            for advisory in advisories:
                key = (*location, field(advisory))
                if key in findings:
                    raise ValueError('Duplicate reviewed advisory for a package location')
                findings[key] = (severity, group['fixAvailable'])
    return findings


def summary(reference, config, findings, secrets, known, *, db_updated=None, baseline_manifest=None):
    added = {key for key, (severity, _) in findings.items()
             if key not in known or SEVERITIES.index(severity) > SEVERITIES.index(known[key][0])}
    newly_fixable = {key for key, (_, versions) in findings.items()
                     if key in known and not known[key][1] and any(fixed for _, fixed in versions)}
    removed = known.keys() - findings.keys()
    counts = Counter(severity for severity, _ in findings.values())
    lines = [f'## {reference}', '', f'Linux arm64 config `{config}`', '',
             f'{len(findings)} HIGH/CRITICAL findings ({counts["CRITICAL"]} CRITICAL, {counts["HIGH"]} HIGH), '
             f'{len(added)} new or escalated, {len(removed)} no longer HIGH/CRITICAL.',
             f'{len(newly_fixable)} newly available fixes. {sum(secrets.values())} secret findings.', '']
    if db_updated and baseline_manifest:
        lines.extend([f'Trivy {TRIVY_VERSION}, database updated {db_updated}.',
                      f'Reviewed arm64 manifest `{baseline_manifest}`.', ''])
    for rule, count in sorted(secrets.items()):
        lines.append(f'    secret rule {rule} × {count}')
    groups = defaultdict(list)
    for key, (severity, versions) in sorted(findings.items()):
        change = ('NEW ' if key not in known else f'{known[key][0]} → ') if key in added else ''
        versions = ', '.join(f'{installed} (fix {fixed})' if fixed else installed for installed, fixed in sorted(versions))
        fix_notice = '  NEW FIX AVAILABLE' if key in newly_fixable else ''
        groups[key[:-1]].append(f'{change}{severity} {key[-1]}  {versions}{fix_notice}')
    for key in sorted(removed):
        groups[key[:-1]].append(f'NO LONGER HIGH/CRITICAL {known[key][0]} {key[-1]}')
    for (kind, target, package, path), advisories in sorted(groups.items()):
        lines.extend(['', '    ' + ' | '.join(value for value in (kind, target, package, path) if value)])
        lines.extend('      ' + row for row in advisories)
    return '\n'.join(lines) + '\n', bool(added or secrets)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', choices=IMAGES)
    parser.add_argument('--trivy', default='trivy')
    parser.add_argument('--cache-dir', type=Path, default=Path.home() / '.cache/trivy')
    parser.add_argument('--summary', type=Path, help='append the sanitized Markdown report to this file')
    args = parser.parse_args()
    binary = shutil.which(args.trivy)
    if not binary:
        parser.error('Trivy is not installed')
    reference, config = resolve_image('hinoshiba/' + args.image)
    report = scan(str(Path(binary).resolve()), args.cache_dir.resolve(), reference)
    # Malformed reports and raw scanner exceptions must never echo report values.
    try:
        findings, secrets = read_findings(report, reference, config)
        baseline = json.loads(BASELINE.read_bytes())
        known = reviewed(baseline, args.image)
        db = json.loads((args.cache_dir / 'db/metadata.json').read_bytes())
        updated = field(db['UpdatedAt'])
        if not re.fullmatch(r'[0-9T:.+Z-]+', updated):
            raise ValueError('Invalid vulnerability database timestamp')
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise CheckError('Invalid scanner schema, platform, image identity or reviewed baseline') from None
    text, failed = summary(reference, config, findings, secrets, known, db_updated=updated,
                           baseline_manifest=baseline['manifests'][args.image])
    if args.summary:
        with args.summary.open('a', encoding='utf-8') as out:
            out.write(text)
    else:
        sys.stdout.write(text)
    return int(failed)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (CheckError, InvalidImageEnvironment) as error:
        sys.exit(str(error))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        # The scanner/registry can supply arbitrary strings. Print the error category only.
        sys.exit(f'Public image check failed ({type(error).__name__}). Verify the scanner, OCI metadata and database availability.')
