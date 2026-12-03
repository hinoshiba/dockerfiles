#!/usr/bin/env python3
"""Compare local macOS component versions with selected vendor advisories."""
import json
from pathlib import Path
import platform
import plistlib
import re
import shutil
import subprocess
import sys
from xml.parsers.expat import ExpatError


APPLE_CLI = 'Apple container CLI'
APPLE_SERVER = 'Apple container API server'
DOCKER_DESKTOP = 'Docker Desktop.app'
CLI_PATHS = ('/usr/local/bin/container', '/opt/homebrew/bin/container')
DESKTOP_PLIST = Path('/Applications/Docker.app/Contents/Info.plist')
SERVICE_LABEL = 'com.apple.container.apiserver'
STABLE = r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)'
# Docker is the CNA for both CVEs. Apple's environment inheritance issue is in the launching CLI.
ADVISORIES = (
    (APPLE_CLI, None, (1, 2, 0), 'GHSA-xwgf-4rc5-p4m4',
     'イメージ起動時にホストの環境変数が渡る可能性。',
     'https://github.com/apple/container/security/advisories/GHSA-xwgf-4rc5-p4m4'),
    (DOCKER_DESKTOP, (4, 39, 0), (4, 97, 0), 'CVE-2026-114409',
     'サードパーティの API キーや OAuth トークンをログに記録する可能性。',
     'https://docs.docker.com/desktop/release-notes/#4970'),
    (DOCKER_DESKTOP, (4, 43, 0), (4, 94, 0), 'CVE-2026-123082',
     'Docker Hub アクセストークンをログに記録する可能性。',
     'https://docs.docker.com/desktop/release-notes/#4940'),
)


def stable_version(value):
    if isinstance(value, str) and len(value) <= 50 and re.fullmatch(STABLE, value, re.ASCII):
        return tuple(map(int, value.split('.')))
    return None


def read_command(args):
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, timeout=6, env={'PATH': '/usr/bin:/bin', 'HOME': '/var/empty', 'LANG': 'C'})
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def cli_version(cli):
    if cli not in CLI_PATHS:
        return None
    output = read_command([cli, '--version']) or ''
    match = re.fullmatch(r'container CLI version (' + STABLE + r') \(build: release, commit: [A-Za-z0-9._-]+\)', output)
    return stable_version(match[1]) if match else None


def running_server(cli):
    # A version RPC can activate a registered launchd service. Only ask when
    # the named API server already has a PID; an idle or missing job stays idle.
    jobs = read_command(['/bin/launchctl', 'list'])
    if jobs is None:
        return None, '未確認（launchd の状態を取得できず）'
    rows = [line.split() for line in jobs.splitlines()]
    if not rows or rows[0] != ['PID', 'Status', 'Label']:
        return None, '未確認（launchd の出力を識別できず）'
    matches = [row for row in rows if len(row) == 3 and row[2] == SERVICE_LABEL]
    if not matches or (len(matches) == 1 and matches[0][0] == '-'):
        return None, '標準サービスは停止中または未登録（バージョン未確認）'
    if len(matches) != 1 or not re.fullmatch(r'[1-9][0-9]*', matches[0][0]) or not cli:
        return None, '未確認（稼働バージョンを照合できず）'
    response = read_command([cli, 'system', 'version', '--format', 'json'])
    try:
        records = json.loads(response or 'null')
        if isinstance(records, list):
            servers = [row for row in records if isinstance(row, dict) and row.get('appName') == 'container-apiserver']
            if len(servers) == 1 and servers[0].get('buildType') == 'release':
                version = stable_version(servers[0].get('version'))
                if version:
                    return version, ''
    except ValueError:
        pass
    return None, '未確認（稼働バージョンを照合できず）'


def desktop_version(path):
    try:
        with path.open('rb') as stream:
            info = plistlib.load(stream)
    except (OSError, ValueError, ExpatError, plistlib.InvalidFileException):
        return None
    if isinstance(info, dict) and info.get('CFBundleIdentifier') == 'com.docker.docker':
        return stable_version(info.get('CFBundleShortVersionString'))
    return None


def matches(component, version):
    return [(advisory, message, link, fixed) for product, minimum, fixed, advisory, message, link in ADVISORIES
            if product == component and (minimum is None or minimum <= version) and version < fixed]


def main():
    if platform.system() != 'Darwin':
        print('未確認（macOS 上で make check-mac-security を実行してください）')
        return 0
    cli = shutil.which('container')
    client = cli_version(cli)
    server, server_detail = running_server(cli if client else None)
    desktop = desktop_version(DESKTOP_PLIST)
    components = ((APPLE_CLI, client, '未確認（標準の CLI 配置・正式版を照合できず）'),
                  (APPLE_SERVER, server, server_detail),
                  (DOCKER_DESKTOP, desktop, '未確認（標準の Docker.app・正式版を照合できず）'))
    findings = {}
    for name, version, unavailable in components:
        print(name, '.'.join(map(str, version)) if version else unavailable)
        affected = matches(name, version) if version else []
        if affected:
            findings[name] = affected
    if server and client and client != server:
        print('Apple の CLI と稼働中の API server は異なる版です。更新後はメンテナンス時にサービスも切り替えて再確認してください。')
    for name, affected in findings.items():
        for advisory, detail, link, _ in affected:
            print(f'該当 {advisory}  {detail} {link}')
        fixed = max(row[3] for row in affected)
        print(f'対応 {name} を {".".join(map(str, fixed))} 以降に更新してください。')
    if not findings:
        print('確認できた版は、ここで評価したアドバイザリの影響範囲に該当しません。')
    return int(bool(findings))


if __name__ == '__main__':
    sys.exit(main())
