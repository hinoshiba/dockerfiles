from pathlib import Path
import sys
import asyncio
import contextlib
import concurrent.futures
import os
import importlib.util
import json
import subprocess
import socket
import tempfile
import threading
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from native_workbench import HEADER, Project, Session, automatic_probe, native_command, receive


class NativeCommandTests(unittest.TestCase):
    project = Project(Path('/private/tmp/fixture dir'), Path('/.vol/1/2'))
    images = {'tool:1': 'localhost/private@sha256:test'}
    prefix = ['run', '--rm', '--read-only', '--network', 'none']

    def parse(self, args, **kwargs):
        return native_command(args, self.images, self.project, **kwargs)

    def test_automatic_probes_are_bounded(self):
        for command in (['true'], ['echo', 'word with spaces'], ['sleep', '2'], ['go', 'version']):
            self.assertTrue(automatic_probe(command), command)
        for command in ([], ['sh', '-c', 'echo test'], ['sleep', '200'], ['cat', '/workspace/data']):
            self.assertFalse(automatic_probe(command), command)
        self.assertIsNotNone(self.parse([*self.prefix, '--pull=never', 'tool:1', 'true']))
        self.assertIsNone(self.parse([*self.prefix, '--pull=always', 'tool:1', 'true']))

    def test_options_reconstructed_before_immutable_image_and_argv_boundary(self):
        args = ['--interactive', '-v', str(self.project.requested) + ':/workspace:ro', '-e', 'LABEL=$HOME',
                '-w', '/workspace']
        result = self.parse([*self.prefix, *args, 'tool:1', 'printf', '--version', 'x y'])
        self.assertEqual(result, (True, ['--volume', str(self.project.source) + ':/workspace:ro',
                                        '--env', 'LABEL=$HOME', '--workdir', '/workspace',
                                        '--read-only', '--interactive', '--', self.images['tool:1'],
                                        'printf', '--version', 'x y']))

    def test_fallback_for_docker_features_unknown_images_and_malformed_requests(self):
        for argv in [[], None, {}, ['--version'], ['compose', 'version'], ['run', 'tool:1'],
                     [*self.prefix, 'other:1'], [*self.prefix, '-it', 'tool:1'], [*self.prefix, '-t', 'tool:1'],
                     [*self.prefix, '-v', '/tmp:/workspace:ro', 'tool:1'],
                     [*self.prefix, '-v', str(self.project.requested) + ':/workspace', 'tool:1'],
                     [*self.prefix, '--env', 'HOME', 'tool:1'], [*self.prefix, '--network', 'bridge', 'tool:1'],
                     [*self.prefix, '--entrypoint', 'sh', 'tool:1'], [*self.prefix, 'tool:1', 'a\x00b'],
                     [*self.prefix, '--env'], [*self.prefix, []], [*self.prefix, '--name', 'test', 'tool:1']]:
            with self.subTest(argv=argv):
                self.assertIsNone(self.parse(argv))

    @mock.patch('native_workbench.os.getuid', return_value=501)
    def test_offline_tmpfs_requires_the_exact_unprivileged_profile(self, _uid):
        args = ['run', '--rm', '--pull=never', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                '--label', 'io.github.hinoshiba.native-tmpfs=private-test', '--tmpfs', '/tmp:exec',
                '--user', '501:501', '--mount', f'type=bind,src={self.project.requested},dst=/workspace,readonly',
                '-w', '/workspace', '-e', 'HOME=/tmp', 'tool:1', '/bin/setpriv', '--no-new-privs', 'go', 'test']
        self.assertEqual(self.parse(args), (False, ['--read-only', '--cap-drop', 'ALL', '--tmpfs', '/tmp',
                                                    '--user', '501:501', '--volume', '/.vol/1/2:/workspace:ro',
                                                    '--workdir', '/workspace', '--env', 'HOME=/tmp', '--',
                                                    self.images['tool:1'], '/bin/setpriv', '--no-new-privs', 'go', 'test']))
        for value, replacement in [('--pull=never', '--pull=always'), ('501:501', '0:0'), ('ALL', 'CHOWN'),
                                   ('/tmp:exec', '/other:exec'), ('--no-new-privs', '--help'),
                                   ('/bin/setpriv', 'setpriv'), ('/workspace', '/'),
                                   (args[15], args[15].removesuffix(',readonly')), ('tool:1', 'other:1'),
                                   (args[9], 'some-label'), ('HOME=/tmp', 'LD_PRELOAD=/workspace/override')]:
            with self.subTest(value=value):
                self.assertIsNone(self.parse([replacement if word == value else word for word in args]))
        self.assertIsNone(self.parse([*self.prefix, '--tmpfs', '/tmp', 'tool:1']))
        self.assertIsNone(self.parse([*self.prefix, '--tmpfs', '/tmp:exec', 'tool:1']))
        self.assertIsNone(self.parse([*self.prefix, '--memory', '1G', 'tool:1']))
        with mock.patch('native_workbench.os.getuid', return_value=0):
            self.assertIsNone(self.parse(args))

    def test_optional_writable_root_retains_explicit_readonly_and_exact_project(self):
        args = ['run', '--rm', '--network=none', 'tool:1', 'true']
        self.assertIsNone(self.parse(args))
        self.assertEqual(self.parse(args, writable=True), (False, ['--', self.images['tool:1'], 'true']))
        self.assertIn('--read-only', self.parse([*self.prefix, 'tool:1'], writable=True)[1])
        self.assertIsNone(native_command([*self.prefix, '-v', str(self.project.requested) + ':/workspace:ro', 'tool:1'],
                                         self.images, None))


class NativeSessionTests(unittest.TestCase):
    def test_memory_is_a_bounded_host_session_option(self):
        self.assertEqual(Session('true', ['tool:1']).memory, '256M')
        self.assertEqual(Session('true', ['tool:1'], memory='1G').memory, '1G')
        with self.assertRaisesRegex(ValueError, 'native_memory'):
            Session('true', ['tool:1'], memory='4G')

    def test_automatic_route_declines_an_ambiguous_arm64_index_before_pinning(self):
        digest = 'sha256:' + 'd' * 64
        variants = [dict(platform=dict(os='linux', architecture='arm64', variant=v),
                         digest='sha256:' + suffix * 64) for v, suffix in [('v8', 'a'), ('v9', 'b')]]
        image = [{'configuration': {'descriptor': {'digest': digest}}, 'variants': variants}]
        session = Session('true', ['tool:1'], automatic=True)
        with mock.patch.object(session, 'cli', return_value=subprocess.CompletedProcess([], 0, json.dumps(image))) as cli:
            with self.assertRaisesRegex(ValueError, 'Ambiguous'):
                session.pin('tool:1')
            cli.assert_called_once_with('image', 'inspect', 'tool:1')

    def test_private_image_reference_accepts_all_tempdir_characters(self):
        digest = 'sha256:' + 'a' * 64
        metadata = [{'configuration': {'descriptor': {'digest': digest}},
                     'variants': [{'platform': {'os': 'linux', 'architecture': 'arm64'}}]}]
        session = Session('true', ['tool:1'])
        with tempfile.TemporaryDirectory(dir='/tmp') as temporary:
            directory = Path(temporary) / 'df-native-__test_'
            directory.mkdir()
            with mock.patch('native_workbench.tempfile.TemporaryDirectory', return_value=contextlib.nullcontext(directory)), \
                    mock.patch.object(session, 'cli', return_value=subprocess.CompletedProcess([], 0, json.dumps(metadata))) as cli:
                with session.open():
                    pinned = session.images['tool:1']
                    self.assertRegex(pinned, r'^localhost/[a-z0-9]+(?:-[a-z0-9]+)*@sha256:[a-f0-9]{64}$')
                cli.assert_any_call('image', 'tag', 'tool:1', pinned)
                cli.assert_any_call('image', 'delete', pinned)


class NativeOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_channel_and_exit_status_survive_shared_socket_backpressure(self):
        await self.exercise_backpressure()

    async def test_disconnect_and_cancel_clean_up_the_blocked_native_child(self):
        for stop in ('disconnect', 'cancel'):
            with self.subTest(stop=stop):
                await self.exercise_backpressure(stop)

    async def exercise_backpressure(self, stop=None):
        session = Session('true', ['tool:1'])
        session.session_id = 'output-test'
        session.images['tool:1'] = 'local-image'
        data = {b'O': bytes(range(256)) * 400 + b'\n\n', b'R': b'stderr\x00' * 15000}
        child = mock.Mock(stdin=None, returncode=None if stop else 17, wait=mock.AsyncMock(return_value=17))
        for name, kind in (('stdout', b'O'), ('stderr', b'R')):
            pipe = asyncio.StreamReader()
            pipe.feed_data(data[kind])
            pipe.feed_eof()
            setattr(child, name, pipe)

        sender, peer = socket.socketpair()
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        peer.setblocking(False)
        reader, writer = await asyncio.open_unix_connection(sock=sender)
        writer.transport.set_write_buffer_limits(high=0)
        blocked = asyncio.Event()
        waiting = maximum = 0
        drain = writer.drain

        async def observe_drain():
            nonlocal waiting, maximum
            if not writer.transport.get_write_buffer_size():
                return await drain()
            waiting += 1
            maximum = max(maximum, waiting)
            blocked.set()
            try:
                await drain()
            finally:
                waiting -= 1

        try:
            with mock.patch('native_workbench.asyncio.create_subprocess_exec', return_value=child) as spawn, \
                    mock.patch.object(writer, 'drain', observe_drain):
                handler = asyncio.create_task(session.handle(reader, writer))
                try:
                    argv = ['run', '--rm', '--read-only', '--network', 'none', 'tool:1', 'true']
                    request = json.dumps(argv).encode()
                    await asyncio.get_running_loop().sock_sendall(peer, HEADER.pack(b'Q', len(request)) + request)
                    # Let both ready child pipes reach the writer before the peer starts reading.
                    await asyncio.wait_for(blocked.wait(), 3)
                    if stop:
                        if stop == 'disconnect':
                            peer.close()
                        else:
                            handler.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await asyncio.wait_for(handler, 3)
                        child.kill.assert_called_once_with()
                        self.assertEqual([call.args[1] for call in spawn.call_args_list], ['run', 'delete'])
                        self.assertFalse(session.busy)
                        return
                    client, connection = await asyncio.open_unix_connection(sock=peer)
                    try:
                        self.assertEqual(await receive(client), (b'A', b''))
                        received = {b'O': bytearray(), b'R': bytearray()}
                        while True:
                            kind, payload = await asyncio.wait_for(receive(client), 3)
                            if kind == b'X':
                                self.assertEqual(payload, bytes([17]))
                                break
                            received[kind].extend(payload)
                        self.assertEqual(received, data)
                        self.assertEqual(maximum, 1)
                    finally:
                        connection.close()
                        await connection.wait_closed()
                finally:
                    if not handler.done():
                        handler.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await handler
        finally:
            peer.close()
            writer.close()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()


class NativeClientTests(unittest.TestCase):
    def setUp(self):
        resources = contextlib.ExitStack()
        self.addCleanup(resources.close)
        spec = importlib.util.spec_from_file_location('native_client', ROOT / 'dockerfiles/workbench/scripts/native-docker.py')
        self.client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.client)
        directory = resources.enter_context(tempfile.TemporaryDirectory(dir='/tmp'))
        self.client.SOCKET = str(Path(directory) / 'bridge')
        self.listener = resources.enter_context(socket.socket(socket.AF_UNIX))
        self.listener.bind(self.client.SOCKET)
        self.listener.listen(1)
        self.fallback = resources.enter_context(mock.patch.object(self.client, 'fallback', side_effect=SystemExit(49)))
        resources.enter_context(mock.patch.object(sys, 'argv', ['docker', 'run', 'fixture']))

    def reply(self, frames):
        def server():
            with self.listener.accept()[0] as connection, connection.makefile('rb') as stream:
                self.client.receive(stream.read)
                for kind, data in frames:
                    connection.sendall(self.client.HEADER.pack(kind, len(data)) + data)
        thread = threading.Thread(target=server)
        thread.start()
        self.addCleanup(thread.join, 2)

    def test_automatic_uses_matching_local_arm64_digest_and_default_context(self):
        digest = 'sha256:' + 'b' * 64
        with tempfile.TemporaryDirectory() as home, mock.patch.object(Path, 'home', return_value=Path(home)), \
                mock.patch.object(self.client.subprocess, 'run') as inspect:
            inspect.return_value = subprocess.CompletedProcess([], 0, f'linux/arm64 ["tool@{digest}"]')
            self.assertTrue(self.client.matches_docker('tool:1', digest, ''))
            self.assertFalse(self.client.matches_docker('tool:1', 'sha256:other', ''))
            inspect.return_value = subprocess.CompletedProcess([], 0, f'linux/amd64 ["tool@{digest}"]')
            self.assertFalse(self.client.matches_docker('tool:1', digest, ''))
            (Path(home) / '.docker').mkdir()
            for settings in ({'currentContext': 'lab'}, {'proxies': {'default': {'httpProxy': 'local'}}}):
                (Path(home) / '.docker/config.json').write_text(json.dumps(settings))
                inspect.reset_mock()
                self.assertFalse(self.client.matches_docker('tool:1', digest, ''))
                inspect.assert_not_called()

    def test_docker_request_headers_always_use_the_real_client(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(Path, 'home', return_value=Path(home)), \
                mock.patch.object(self.client.subprocess, 'run') as inspect:
            config = Path(home) / '.docker/config.json'
            config.parent.mkdir()
            for key in ('HttpHeaders', 'httpHeaders'):
                config.write_text(json.dumps({key: {'X-Audit': 'fixture'}}))
                self.assertFalse(self.client.matches_docker('tool:1', 'index', 'variant'))
            inspect.assert_not_called()

    def test_automatic_disconnect_before_offer_falls_back(self):
        self.reply([])
        with mock.patch.dict(os.environ, DOCKERFILES_DOCKER_ROUTING='auto'), self.assertRaises(SystemExit):
            self.client.main()
        self.fallback.assert_called_once()

    def test_unresponsive_offer_times_out_before_native_commit(self):
        with mock.patch.dict(os.environ, DOCKERFILES_DOCKER_ROUTING='auto'), \
                mock.patch.object(self.client, 'HANDSHAKE_SECONDS', 0.1), self.assertRaises(SystemExit):
            # The listening socket accepts the request into its backlog, with no reply.
            self.client.main()
        self.fallback.assert_called_once()

    def test_automatic_never_replays_after_sending_match(self):
        def server(response):
            with self.listener.accept()[0] as connection, connection.makefile('rb') as stream:
                self.assertEqual(self.client.receive(stream.read)[0], b'D')
                offer = json.dumps(['fixture', 'sha256:index', 'sha256:variant']).encode()
                connection.sendall(self.client.HEADER.pack(b'V', len(offer)) + offer)
                self.assertEqual(self.client.receive(stream.read), (b'M', b''))
                if response == 'declined':
                    connection.sendall(self.client.HEADER.pack(b'F', 0))
                if response == 'executed':
                    connection.sendall(self.client.HEADER.pack(b'A', 0) + self.client.HEADER.pack(b'X', 1) + bytes([17]))

        with mock.patch.dict(os.environ, DOCKERFILES_DOCKER_ROUTING='auto'), \
                mock.patch.object(self.client, 'matches_docker', return_value=True), \
                concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            for response in ('disconnected', 'declined', 'executed'):
                with self.subTest(response=response):
                    completed = pool.submit(server, response)
                    if response == 'executed':
                        self.assertEqual(self.client.main(), 17)
                    else:
                        with self.assertRaises(OSError):
                            self.client.main()
                    completed.result(timeout=2)
                    self.fallback.assert_not_called()

    def test_server_declines_before_acceptance(self):
        self.reply([(b'F', b'')])
        with self.assertRaises(SystemExit):
            self.client.main()
        self.fallback.assert_called_once()

    def test_no_retry_after_acceptance_and_disconnect(self):
        self.reply([(b'A', b'')])
        with self.assertRaisesRegex(OSError, 'disconnected'):
            self.client.main()
        self.fallback.assert_not_called()

    def test_child_failure_status_is_not_a_fallback(self):
        self.reply([(b'A', b''), (b'X', bytes([125]))])
        self.assertEqual(self.client.main(), 125)
        self.fallback.assert_not_called()
