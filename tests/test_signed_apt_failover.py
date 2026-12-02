"""Exercise APT's mirror transport and repository signature checks on loopback."""
from contextlib import ExitStack
from email.utils import formatdate
import gzip
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
import time
import unittest


class Mirror(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/dists/stable/InRelease':
            data = self.server.repository['release']
        elif self.path in self.server.repository['indexes']:
            self.server.index_requests.append(self.path)
            data = b'outdated index' if self.server.corrupt else self.server.repository['indexes'][self.path]
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def sign_repository(repository, version, arch, key_home):
    index = (f'Package: mirror-fixture\nVersion: {version}\nArchitecture: all\n'
             'Maintainer: Fixture <fixture@example.invalid>\nDescription: fixture package\n\n').encode()
    directory = f'main/binary-{arch}/'
    hashes = []
    indexes = {}
    for name, data in [('Packages', index), ('Packages.gz', gzip.compress(index, mtime=0))]:
        digest = sha256(data).hexdigest()
        hashes.append(f' {digest} {len(data)} {directory}{name}\n')
        for path in [directory + name, directory + 'by-hash/SHA256/' + digest]:
            indexes['/dists/stable/' + path] = data
    date = formatdate(time.time() - (3 - version) * 60, usegmt=True)
    release = (f'Origin: Fixture\nSuite: stable\nCodename: stable\nDate: {date}\n'
               f'Architectures: {arch}\nComponents: main\nAcquire-By-Hash: yes\nSHA256:\n' + ''.join(hashes))
    signed = subprocess.run(['gpg', '--homedir', str(key_home), '--batch', '--clearsign'],
                            input=release.encode(), capture_output=True, check=True).stdout
    repository.update(release=signed, indexes=indexes)


@unittest.skipUnless(all(shutil.which(tool) for tool in ('apt-get', 'apt-cache', 'gpg', 'gpgconf', 'dpkg')),
                     'requires Linux APT and GnuPG')
class SignedAptFailoverTests(unittest.TestCase):
    def test_bad_primary_uses_verified_secondary_and_fails_if_all_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            root = Path(tmp)
            key_home = root / 'gnupg'
            key_home.mkdir(mode=0o700)
            gpg = ['gpg', '--batch', '--homedir', str(key_home)]
            cleanup.callback(subprocess.run, ['gpgconf', '--homedir', str(key_home), '--kill', 'gpg-agent'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(gpg + ['--pinentry-mode', 'loopback', '--passphrase', '', '--quick-generate-key',
                                  'Synthetic APT mirror <test@example.invalid>', 'ed25519', 'sign', '1d'],
                           check=True, capture_output=True)
            keyring = root / 'fixture.gpg'
            keyring.write_bytes(subprocess.check_output(gpg + ['--export']))
            arch = subprocess.check_output(['dpkg', '--print-architecture'], text=True).strip()
            repository = {}
            sign_repository(repository, 1, arch, key_home)
            mirrors = []
            for corrupt in (True, False):
                server = ThreadingHTTPServer(('127.0.0.1', 0), Mirror)
                cleanup.callback(server.server_close)
                cleanup.callback(server.shutdown)
                server.corrupt = corrupt
                server.repository = repository
                server.index_requests = []
                Thread(target=server.serve_forever, daemon=True).start()
                mirrors.append(server)
            mirror_list = root / 'ports.list'
            mirror_list.write_text(''.join(f'http://127.0.0.1:{s.server_port}/\tpriority:{i}\n'
                                           for i, s in enumerate(mirrors, 1)))
            sources = root / 'test.sources'
            sources.write_text(f'Types: deb\nURIs: mirror+file:{mirror_list}\nSuites: stable\nComponents: main\n'
                               f'Signed-By: {keyring}\n')
            (root / 'lists/partial').mkdir(parents=True)
            # Never read host sources, run system APT hooks, or write to system lists/caches.
            (root / 'empty').mkdir()
            config = root / 'apt.conf'
            config.write_text(f'Dir::Etc::parts "{root}/empty"; Dir::Etc::main "/dev/null"; '
                              f'Dir::Etc::sourceparts "{root}/empty";\n'
                              f'Dir::Etc::sourcelist "{sources}"; Dir::State::lists "{root}/lists";\n'
                              f'Dir::Cache "{root}"; Acquire::Languages "none"; Acquire::Retries "0";\n')
            env = {key: value for key, value in os.environ.items() if not key.lower().endswith('_proxy')}
            env.update(APT_CONFIG=str(config), LC_ALL='C')
            update = ['apt-get', '-o', 'APT::Update::Error-Mode=any', 'update']
            first = subprocess.run(update, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertTrue(mirrors[0].index_requests)
            self.assertTrue(any('/by-hash/' in path for path in mirrors[1].index_requests))
            policy = subprocess.check_output(['apt-cache', 'policy', 'mirror-fixture'], env=env, text=True)
            self.assertIn('Candidate: 1', policy)

            # Keep the usable old lists, then require a new signed generation with no valid mirror.
            sign_repository(repository, 2, arch, key_home)
            for server in mirrors:
                server.corrupt = True
                server.index_requests.clear()
            failed = subprocess.run(update, env=env, capture_output=True, text=True, timeout=20)
            self.assertNotEqual(failed.returncode, 0)
            self.assertTrue(all(s.index_requests for s in mirrors))
            self.assertIn('Failed to fetch', failed.stderr)
