import hashlib
import importlib.util
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('first_command', Path(__file__).with_name('benchmark-cold-first-command.py'))
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


class PrivateAppleEndpointTests(unittest.TestCase):
    def test_running_or_registered_endpoint_is_left_alone(self):
        for state in ('running', 'not running'):
            with self.subTest(state=state), patch.object(benchmark, 'status', return_value={'status': state}), \
                    patch.object(benchmark, 'run') as cli:
                with self.assertRaisesRegex(RuntimeError, 'registered'):
                    benchmark.ensure_available()
                cli.assert_not_called()

    def test_registered_plugin_with_no_apiserver_is_left_alone(self):
        with patch.object(benchmark, 'status', return_value={'status': 'unregistered'}), \
                patch.object(benchmark, 'run', return_value='- 0 com.apple.container.core.container-core-images') as cli:
            with self.assertRaisesRegex(RuntimeError, 'launchd'):
                benchmark.ensure_available()
            cli.assert_called_once_with(['launchctl', 'list'])

    def test_teardown_refuses_a_different_service_or_foreign_guest(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            app = root / 'app'
            project = root / 'work'
            with patch.object(benchmark, 'status', return_value={'status': 'running', 'appRoot': '/other/service'}), \
                    patch.object(benchmark, 'run') as cli:
                with self.assertRaisesRegex(RuntimeError, 'Retaining'):
                    benchmark.release(root, app, project)
                cli.assert_not_called()
            foreign = [{'id': 'other', 'configuration': {'initProcess': {'workingDirectory': '/other'}, 'mounts': []}}]
            with patch.object(benchmark, 'owns', return_value=True), \
                    patch.object(benchmark, 'run', return_value=json.dumps(foreign)) as cli:
                with self.assertRaisesRegex(RuntimeError, 'Another guest'):
                    benchmark.release(root, app, project)
                cli.assert_called_once_with(['container', 'ls', '--all', '--format', 'json'])
            self.assertTrue(root.is_dir())

    def test_owned_idle_endpoint_is_stopped_before_deleting_private_files(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / 'private'
            root.mkdir()
            with patch.object(benchmark, 'owns', return_value=True), \
                    patch.object(benchmark, 'status', return_value={'status': 'unregistered'}), \
                    patch.object(benchmark, 'run', side_effect=['[]', '[]', '']) as cli:
                benchmark.release(root, root / 'app', root / 'work')
                self.assertEqual(cli.call_args.args[0], ['container', 'system', 'stop'])
            self.assertFalse(root.exists())


class GuestReceiptTests(unittest.TestCase):
    def test_combined_plugin_markers_track_each_success_independently(self):
        plugins = (
            ('codex@openai-codex', 'nativeCodexCompanionCombinedInstall'),
            ('security-guidance@claude-plugins-official', 'nativeSecurityGuidanceCombinedInstall'),
        )
        for selected, expected_phase in plugins:
            with self.subTest(plugin=selected):
                lines = [f'[skills] + claude plugin install {plugin} --scope user' for plugin, _ in plugins]
                lines.extend([f'[skills] Installed {selected} with its verified marketplace in user scope.',
                              'DF_GUEST_RX 0', 'DF_FIRST_OK'])
                phases = {}
                benchmark.first_command([sys.executable, '-c', f'print({chr(10).join(lines)!r})'],
                                        None, None, False, milestones=phases)
                self.assertEqual({label for _, label in plugins if label in phases}, {expected_phase})

    def test_handoff_reports_only_known_tool_states_and_numeric_progress(self):
        line = ('[runtime] npm seed handoff (0.2s): claude=verified(188/188B,12.0s), '
                'codex=transfer(170/178B,13.4s)')
        text = '\n'.join([line, '[runtime] Prepared plugin sources: openai, /private/example',
                          '[runtime] Prepared plugin sources: openai, ecc',
                          'DF_TOOL_VERSION codex codex-cli 1.0', 'DF_GUEST_RX 0', 'DF_FIRST_OK'])
        phases = {}
        _, receipt = benchmark.first_command([sys.executable, '-c', f'print({text!r})'],
                                             None, None, False, milestones=phases)
        self.assertIn('hostNpmSeedHandoff', phases)
        self.assertEqual(receipt['hostPreparedPluginSources'], ['openai', 'ecc'])
        self.assertIn('hostPluginSeedsAvailable', phases)
        self.assertEqual(receipt['npmSeedHandoff'], {
            'graceSeconds': 0.2,
            'claude': dict(state='verified', receivedBytes=188, expectedBytes=188, elapsedSeconds=12.0),
            'codex': dict(state='transfer', receivedBytes=170, expectedBytes=178, elapsedSeconds=13.4)})
        for invalid in (line + ' /private/example', line.replace('transfer', 'custom-url'),
                        line.replace('188/188', '-1/188'), line.replace('claude=', 'other=')):
            self.assertIsNone(benchmark.seed_handoff(invalid))

    def test_parallel_guest_installation_finishes_only_after_both_tools_report(self):
        for first, second in (('claude', 'codex'), ('codex', 'claude')):
            with self.subTest(first=first):
                lines = [f'[ai] Installed verified current {first} package closure.',
                         f'[ai] {first} CLI installation finished.',
                         '[skills] Installing standard Claude Code plugins...',
                         f'[ai] {second} CLI installation finished.',
                         '[skills:ecc] Installed verified staged dependencies.',
                         'DF_GUEST_RX 0', 'DF_FIRST_OK']
                phases = {}
                command = [sys.executable, '-c', f'print({chr(10).join(lines)!r})']
                benchmark.first_command(command, None, None, False, milestones=phases)
                self.assertEqual(phases['guestCliInstallationFinished'], phases[f'guest{second.title()}InstallationFinished'])
                self.assertLessEqual(phases[f'guest{first.title()}InstallationFinished'], phases['claudePluginsStarted'])
                self.assertIn(f'guest{first.title()}DirectInstall', phases)
                self.assertNotIn(f'guest{second.title()}DirectInstall', phases)
                self.assertIn('eccStagedDependenciesInstalled', phases)

    def test_public_score_rejects_missing_pairs_and_reports_an_unmet_threshold(self):
        script = Path(__file__).with_name('compare-cold-ai.py')
        report = script.parents[1] / 'docs/benchmarks/apple-first-command/public-ai-handoff-matched.json'
        def score(file, threshold):
            return subprocess.run([sys.executable, str(script), str(file), '--minimum-percent', str(threshold)],
                                  text=True, capture_output=True)
        self.assertEqual(score(report, 48).returncode, 0)
        below = score(report, 50)
        self.assertEqual(below.returncode, 1)
        self.assertIn('48.59%', below.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            partial = Path(tmp, 'partial.json')
            data = json.loads(report.read_bytes())
            data['trials'].pop()
            partial.write_text(json.dumps(data))
            self.assertEqual(score(partial, 0).returncode, 2)

    def test_current_public_ai_receipts_meet_all_three_fifty_percent_gates(self):
        score = Path(__file__).with_name('compare-cold-ai.py')
        directory = score.parents[1] / 'docs/benchmarks/apple-first-command'
        release = json.loads((directory / 'public-ai-current-release.json').read_bytes())
        baselines_and_probes = set()
        for target, make_target in [('codex', 'test'), ('claude', 'all')]:
            with self.subTest(target=target):
                path = directory / f'public-ai-current-{target}.json'
                report = json.loads(path.read_bytes())
                result = subprocess.run([sys.executable, str(score), str(path), '--minimum-percent', '50'],
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                for milestone in ('Both binaries', 'Both commands', 'All plugins'):
                    self.assertIn(milestone, result.stdout)
                self.assertEqual((report['trials'][0]['target'], report['trials'][0]['makeTarget']),
                                 (target, make_target))
                self.assertEqual(report['checkout'], release['productCommit'])
                indices = {row['confirmedIndex'] for row in report['trials'] if row['condition'] == 'new-default'}
                self.assertEqual(indices, {release['index']})
                baselines_and_probes.add((report['caseCheckouts']['old-default']['commit'],
                                          report['trials'][0]['confirmedIndex'],
                                          report['benchmarkSources']['ai-plugin-probe.py']))
        self.assertEqual(len(baselines_and_probes), 1)

    def test_public_score_rejects_case_mode_or_public_image_mismatches(self):
        score = Path(__file__).with_name('compare-cold-ai.py')
        receipt = score.parents[1] / 'docs/benchmarks/apple-first-command/public-ai-guest-claude.json'
        with tempfile.TemporaryDirectory() as directory:
            changed = Path(directory, 'receipt.json')
            for field, value in (('aiMode', 'cached'), ('imageManifest', 'sha256:' + '0' * 64),
                                 ('confirmedIndex', 'sha256:' + '0' * 64)):
                with self.subTest(field=field):
                    data = json.loads(receipt.read_bytes())
                    data['trials'][0][field] = value
                    changed.write_text(json.dumps(data))
                    result = subprocess.run([sys.executable, str(score), str(changed)], capture_output=True)
                    self.assertEqual(result.returncode, 2)

    def test_failed_attempts_keep_checks_and_http_status_without_capturing_output(self):
        from urllib.error import HTTPError
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'scored.json'
            with self.assertRaises(benchmark.GuestCommandError), benchmark.failure_receipt(path) as progress:
                progress.update(sample=2, caseOrdinal=1, target='claude', makeTarget='all', phase='guest-command')
                benchmark.first_command([sys.executable, '-c', 'print("private-fixture-name"); raise SystemExit(3)'],
                                        None, None, True, True)
            with self.assertRaises(HTTPError), benchmark.failure_receipt(path):
                raise HTTPError('https://example.invalid/private-fixture-name', 429, '', {}, None)
            with benchmark.failure_receipt(path):
                pass
            ledger = Path(str(path) + '.failed.jsonl')
            self.assertFalse(path.exists())
            self.assertNotIn('private-fixture-name', ledger.read_text())
            guest, http = map(json.loads, ledger.read_text().splitlines())
            self.assertEqual((guest['error'], guest['exitCode'], guest['phase']), ('guest-command', 3, 'guest-command'))
            self.assertFalse(any(guest['checks'].values()))
            self.assertEqual((http['error'], http['httpStatus'], http['phase']), ('http', 429, 'preflight'))

    def test_workbench_fixture_is_reachable_from_login_home(self):
        project = Path('/private/tmp/sample with spaces/work')
        argv = benchmark.command('workbench', 'localhost', 'latest', project)
        self.assertIn('mount=' + str(project), argv)
        self.assertIn("cmd=bash '/private/tmp/sample with spaces/work/first-command.sh'", argv)

    def test_requires_confirmed_second_command_when_requested(self):
        # A failed plugin check after the real executable prints its version must
        # never yield a successful trial.
        partial = 'DF_TOOL_VERSION codex codex-cli 1.0\nDF_GUEST_RX 13\nDF_FIRST_OK\nDF_TOOL_VERSION claude 2.0 (Claude Code)'
        args = [sys.executable, '-c', f'print({partial!r})']
        with self.assertRaisesRegex(RuntimeError, 'First guest command failed'):
            benchmark.first_command(args, None, None, True)
        _, first = benchmark.first_command(args, None, None, False)
        self.assertEqual(first['guestReceivedBytes'], 13)
        self.assertEqual(first['versions'], ['codex-cli 1.0'])

    def test_second_command_receipt_keeps_first_command_metrics(self):
        output = ('DF_TOOL_VERSION codex codex-cli 1.0\nDF_GUEST_RX 13\nDF_FIRST_OK\n'
                  'DF_TOOL_VERSION claude 2.0 (Claude Code)\nDF_BOTH_RX 170\nDF_BOTH_OK')
        args = [sys.executable, '-c', f'print({output!r})']
        _, result = benchmark.first_command(args, None, None, True)
        self.assertEqual(result['aiVersions']['claude'], '2.0 (Claude Code)')
        self.assertEqual(result['bothGuestReceivedBytes'], 170)
        self.assertGreaterEqual(result['bothCommandsSeconds'], result['commandSeconds'])

    def test_latest_matches_both_public_npm_versions(self):
        expected = {'codex': '0.172.0', 'claude': '2.1.333'}
        result = {'aiVersions': {'codex': 'codex-cli 0.172.0', 'claude': '2.1.333 (Claude Code)'}}
        benchmark.verify_latest(result, expected)
        for tool in expected:
            with self.subTest(tool=tool), self.assertRaisesRegex(RuntimeError, 'public npm latest'):
                benchmark.verify_latest(result, {**expected, tool: '0.0.1'})

    def test_full_plugin_receipt_follows_both_real_binaries_and_requires_the_probe(self):
        markers = ('DF_TOOL_VERSION codex codex-cli 1.0', 'DF_GUEST_RX 13', 'DF_FIRST_OK',
                   'DF_TOOL_VERSION claude 2.0 (Claude Code)', 'DF_BOTH_RX 170', 'DF_BOTH_OK')
        def measure(lines):
            output = '\n'.join(lines)
            return benchmark.first_command([sys.executable, '-c', f'print({output!r})'], None, None, True, True)
        with self.assertRaisesRegex(RuntimeError, 'First guest command failed'):
            measure(markers)
        with self.assertRaisesRegex(RuntimeError, 'First guest command failed'):
            measure([*markers, 'DF_PLUGINS_READY {"cc@sendbird": {"version": "1.5.0"}}'])
        plugins = {plugin: {'version': '1.0'} for plugin in benchmark.FULL_PLUGINS}
        first, result = measure([*markers, 'DF_PLUGINS_READY ' + json.dumps(plugins)])
        benchmark.record_elapsed(result, first, first - 20)
        self.assertIn('cc@sendbird', result['offlinePlugins'])
        self.assertGreaterEqual(result['bothBinariesFromEmptySeconds'], 20)
        self.assertGreaterEqual(result['pluginsReadyFromEmptySeconds'], result['bothBinariesFromEmptySeconds'])


class PreparedDeliveryTests(unittest.TestCase):
    def test_official_vm_init_matches_runtime_property_and_unpacked_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(benchmark, 'owns', return_value=True):
            app = Path(tmp)
            blobs = app / 'content/blobs/sha256'
            blobs.mkdir(parents=True)
            def blob(content):
                data = json.dumps(content).encode()
                digest = hashlib.sha256(data).hexdigest()
                (blobs / digest).write_bytes(data)
                return dict(digest='sha256:' + digest, size=len(data))
            config = blob({})
            manifest = blob({'config': config, 'layers': []})
            snapshot = app / 'snapshots' / manifest['digest'][7:] / 'snapshot'
            snapshot.parent.mkdir(parents=True)
            for tag in ('0.33.3', '0.54.0'):
                with self.subTest(tag=tag):
                    ref = 'ghcr.io/apple/containerization/vminit:' + tag
                    (app / 'state.json').write_text(json.dumps({ref: manifest}))
                    init = dict(reference=ref, index=manifest, manifest=manifest, config=config, layers=[])
                    settings = {'kernel': {'binaryPath': 'vmlinux'}, 'vminit': {'image': ref}}
                    snapshot.write_bytes(b'ext4 fixture')
                    with patch.object(benchmark, 'run', return_value=json.dumps(settings)) as run:
                        self.assertEqual(benchmark.official_substrate(app, {}, {ref: {}}, ref),
                                         (init, True, settings['kernel']))
                        run.assert_called_once_with(['container', 'system', 'property', 'list', '--format', 'json'], {})
                        benchmark.oci.verify_blobs(blobs, [init])
                        self.assertEqual(benchmark.official_substrate(app, {}, {}, None)[1], False)
                        with self.assertRaisesRegex(RuntimeError, 'Unexpected official VM init'):
                            benchmark.official_substrate(app, {}, {}, ref + '-other')
                        snapshot.write_bytes(b'')
                        with self.assertRaisesRegex(RuntimeError, 'unpacked snapshot'):
                            benchmark.official_substrate(app, {}, {}, ref)
                    for custom in ('registry.example/vminit:0.54.0', 'ghcr.io/apple/containerization/vminit:latest'):
                        settings['vminit']['image'] = custom
                        with patch.object(benchmark, 'run', return_value=json.dumps(settings)), \
                                self.assertRaisesRegex(RuntimeError, 'Unexpected official VM init'):
                            benchmark.official_substrate(app, {}, {}, None)

    def test_official_properties_are_only_read_from_the_owned_store(self):
        with patch.object(benchmark, 'owns', return_value=False), patch.object(benchmark, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'private root'):
                benchmark.official_substrate(Path('/private/fixture'), {}, {}, None)
            run.assert_not_called()

    def test_loopback_init_must_be_unambiguous_without_an_explicit_override(self):
        old = 'ghcr.io/apple/containerization/vminit:0.33.3'
        new = 'ghcr.io/apple/containerization/vminit:0.54.0'
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            with self.assertRaisesRegex(ValueError, '--vminit'):
                benchmark.relay_init_reference(source, {})
            self.assertEqual(benchmark.relay_init_reference(source, {new: {}}), new)
            (source / 'state.json').write_text(json.dumps({old: {}, 'example.com/workbench:latest': {}}))
            self.assertEqual(benchmark.relay_init_reference(source, {old: {}}), old)
            with self.assertRaisesRegex(ValueError, '--vminit'):
                benchmark.relay_init_reference(source, {new: {}})

    def test_records_observed_kernel_delivery_and_hash_for_each_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, size in (('vmlinux-6.18.15-186', 15153901), ('vmlinux-6.18.56-208-debug', 22315303)):
                with self.subTest(name=name):
                    kernel = Path(tmp) / name
                    kernel.write_bytes(name.encode())
                    recommended = {'binaryPath': 'opt/kata/' + name}
                    line = f'[runtime] Verified the official Kata kernel component ({size} bytes).'
                    measured = int(benchmark.COMPACT_KERNEL_RECEIPT.fullmatch(line)[1])
                    compact = benchmark.kernel_receipt(kernel, recommended, apple_rootfs='y', component_bytes=measured)
                    self.assertEqual(compact['kernelComponentBytes'], size)
                    self.assertEqual(compact['kernelDelivery'], 'verified-kata-component')
                    self.assertEqual(compact['kernel']['digest'], 'sha256:' + hashlib.sha256(name.encode()).hexdigest())
                    self.assertEqual(benchmark.kernel_receipt(kernel, recommended, component_bytes=measured), compact)
                    for selection in ('n', 'y', None):
                        bundle = benchmark.kernel_receipt(kernel, recommended, apple_rootfs=selection)
                        self.assertEqual(bundle['kernel'], compact['kernel'])
                        self.assertEqual(bundle['kernelDelivery'], 'native-recommended-bundle')
                        self.assertIsNone(bundle['kernelComponentBytes'])
                    with self.assertRaisesRegex(RuntimeError, 'apple_rootfs=n'):
                        benchmark.kernel_receipt(kernel, recommended, apple_rootfs='n', component_bytes=size)
                    with self.assertRaisesRegex(RuntimeError, 'recommended binary'):
                        benchmark.kernel_receipt(kernel, {'binaryPath': 'different'})

    def test_official_bootstrap_exposes_no_kernel_or_init_relay(self):
        with benchmark.source_registry({}, {}, None, set(), {}, None, 0) as (server, kernel):
            self.assertIsNone(kernel)
            self.assertEqual(server.routes, {})

    def test_official_init_must_exist_intact_even_without_a_loopback_get(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            blobs = app / 'content/blobs/sha256'
            blobs.mkdir(parents=True)

            def image(name):
                result = {'layers': []}
                for key in ('index', 'manifest', 'config'):
                    body = (name + key).encode()
                    sha = hashlib.sha256(body).hexdigest()
                    (blobs / sha).write_bytes(body)
                    result[key] = {'digest': 'sha256:' + sha, 'size': len(body)}
                return result

            init, tool = image('init'), image('tool')
            snapshot = app / 'snapshots' / tool['manifest']['digest'][7:] / 'snapshot'
            snapshot.parent.mkdir(parents=True)
            snapshot.touch()
            gets = [('GET', d['digest'], d['size'], 2, 3) for d in benchmark.oci.objects(tool)]
            benchmark.check_delivery(app, None, tool, init, False, gets, 1, official_bootstrap=True)
            (blobs / init['manifest']['digest'][7:]).write_bytes(b'wrong')
            with self.assertRaisesRegex(RuntimeError, 'size mismatch'):
                benchmark.check_delivery(app, None, tool, init, False, gets, 1, official_bootstrap=True)

    def test_prepared_cache_confirms_format_identity_and_absence_of_an_alternative(self):
        reference = 'hinoshiba/claude-codex:fixture'
        def layer(name):
            return {'digest': 'sha256:' + hashlib.sha256(name.encode()).hexdigest(), 'size': 1,
                    'annotations': {'io.hinoshiba.apple-rootfs.logical-bytes': '128'}}
        image = {'archive': layer('gzip'), 'compactArchive': layer('xz')}
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            root = home / 'Library/Caches/dockerfiles/apple-rootfs-v1'
            references = root / 'references'
            references.mkdir(parents=True)
            record = references / hashlib.sha256(reference.encode()).hexdigest()
            record.write_text(json.dumps({'image': reference, 'layer': image['compactArchive']}))
            template = root / 'images' / image['compactArchive']['digest'][7:]
            template.mkdir(parents=True)
            (template / 'snapshot').write_bytes(bytes(128))
            self.assertEqual(benchmark.prepared_template(home, image, reference, True).st_size, 128)
            with self.assertRaisesRegex(RuntimeError, 'different archive'):
                benchmark.prepared_template(home, image, reference, False)
            (root / 'images' / image['archive']['digest'][7:]).mkdir()
            with self.assertRaisesRegex(RuntimeError, 'alternative disk'):
                benchmark.prepared_template(home, image, reference, True)

    def test_xz_transfer_rejects_a_download_of_the_gzip_alternative(self):
        image = {key: {'digest': key} for key in ('index', 'manifest', 'config', 'artifact', 'archive',
                                                  'compactArtifact', 'compactArchive')}
        image['layers'] = []
        with self.assertRaisesRegex(RuntimeError, 'alternative disk'):
            benchmark.check_delivery(None, None, image, {}, True, [('GET', 'archive', 1, 2, 3)], 1,
                                     official_bootstrap=True, expect_xz=True)

    def test_prepared_measurement_rejects_an_ordinary_layer_download(self):
        def item(value):
            return {'digest': value, 'size': 1}

        init = dict(index=item('init-index'), manifest=item('init-manifest'), config=item('init-config'), layers=[])
        image = dict(index=item('index'), manifest=item('manifest'), config=item('config'), layers=[item('canonical-layer')],
                     archive=item('archive'), artifact=item('artifact'))
        receipts = [('GET', 'canonical-layer', 1, 5.0, 6.0)]
        with self.assertRaisesRegex(RuntimeError, 'unexpectedly fetched'):
            benchmark.check_delivery(None, None, image, init, True, receipts, 4.0)

    def test_stock_measurement_rejects_an_incomplete_receipt(self):
        image = dict(index={'digest': 'index'}, manifest={'digest': 'manifest'},
                     config={'digest': 'config'}, layers=[])
        with self.assertRaisesRegex(RuntimeError, 'Missing descriptor'):
            benchmark.check_delivery(Path('/private/tmp'), None, image, image, False, [], 4.0)


class PublicSourceTests(unittest.TestCase):
    def test_tag_stability_check_verifies_only_the_index_response(self):
        import io
        from unittest.mock import Mock
        from cold_public_registry import PublicImage

        source = PublicImage.__new__(PublicImage)
        source.metadata = None
        source.pin = None
        source.client = Mock(tag='weekly')
        body = b'{}'
        sha = 'sha256:' + hashlib.sha256(body).hexdigest()
        for header in (sha, 'sha256:' + '0' * 64):
            response = io.BytesIO(body)
            response.headers = {'Docker-Content-Digest': header}
            source.client.open.return_value = response
            if header == sha:
                self.assertEqual(source.current_index(), (sha, body))
            else:
                with self.assertRaisesRegex(ValueError, 'digest header'):
                    source.current_index()
        source.client.open.assert_called_with('manifests/weekly')
        source.client.json.assert_not_called()
        response = io.BytesIO(body)
        response.headers = {'Docker-Content-Digest': sha}
        source.client.open.return_value = response
        self.assertEqual(source.current_index(sha), (sha, body))
        source.client.open.assert_called_with('manifests/' + sha)
        with self.assertRaisesRegex(ValueError, 'complete public'):
            source.current_index('../manifests/latest')
        source.pin = sha
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            source.current_index('sha256:' + '9' * 64)
        response = io.BytesIO(body)
        response.headers = {'Docker-Content-Digest': sha}
        source.client.open.return_value = response
        self.assertEqual(source.current_index(), (sha, body))
        source.client.open.assert_called_with('manifests/' + sha)

    def test_relay_streams_digest_from_the_source_on_each_get(self):
        import io
        from unittest.mock import Mock
        from cold_public_registry import RemoteBody

        remote = Mock()
        remote.copy.side_effect = lambda kind, descriptor, target, limit: target.write(b'body')
        source = RemoteBody(remote, 'blobs')
        descriptor = {'size': 4, 'digest': 'immutable'}
        for _ in range(2):
            output = io.BytesIO()
            self.assertEqual(source.write(output, descriptor), 4)
            self.assertEqual(output.getvalue(), b'body')
        self.assertEqual(remote.copy.call_count, 2)
        self.assertEqual(remote.copy.call_args.args[1], descriptor)


class DirectProductTests(unittest.TestCase):
    def test_default_delivery_omits_the_make_variable(self):
        args = ('codex', 'hinoshiba', 'latest', Path('/work'))
        self.assertFalse(any(arg.startswith('apple_rootfs=') for arg in benchmark.command(*args)))
        for value in ('n', 'y'):
            self.assertIn('apple_rootfs=' + value, benchmark.command(*args, apple_rootfs=value))
        self.assertNotIn('test', benchmark.command(*args, foreground=True))
        self.assertIn('test', benchmark.command(*args))

    def test_foreground_workbench_uses_ordinary_make_and_an_auto_removing_guest(self):
        project = Path('/work/fixture project')
        args = ('workbench', 'hinoshiba', 'latest', project)
        ordinary = benchmark.command(*args, foreground=True)
        self.assertEqual(ordinary[:2], ['make', 'engine=apple'])
        self.assertIn('daemon=n', ordinary)
        self.assertFalse(any(arg.startswith(('autorm=', 'apple_rootfs=')) for arg in ordinary))
        self.assertIn('mount=' + str(project), ordinary)
        self.assertIn("cmd=bash '/work/fixture project/first-command.sh'", ordinary)
        self.assertNotIn('daemon=n', benchmark.command(*args))
        self.assertNotIn('daemon=n', benchmark.command('claude', *args[1:], foreground=True))

    def test_pinned_native_lookup_requires_the_requested_repository_and_index(self):
        sha = 'sha256:' + 'b' * 64
        ref = 'hinoshiba/claude-codex:unused@' + sha
        name = 'docker.io/hinoshiba/claude-codex@' + sha
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            for key, value in ((name, sha), (name, 'sha256:' + '1' * 64), ('different/image@' + sha, sha)):
                (app / 'state.json').write_text(json.dumps({key: {'digest': value}}))
                if (key, value) == (name, sha):
                    self.assertEqual(benchmark.native_pinned_reference(app, ref, {'index': {'digest': sha}}), {name: sha})
                else:
                    with self.assertRaisesRegex(RuntimeError, 'private native store'):
                        benchmark.native_pinned_reference(app, ref, {'index': {'digest': sha}})

    def test_product_receives_complete_tag_and_immutable_index(self):
        digest = 'sha256:' + 'a' * 64
        image = 'hinoshiba/claude-codex:202648@' + digest
        self.assertEqual(benchmark.public_product_reference(image), ('hinoshiba/claude-codex', '202648@' + digest))
        for malformed in ('other/claude-codex:202648@' + digest, image[:-1], 'hinoshiba/claude-codex@' + digest):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                benchmark.public_product_reference(malformed)

    def test_wrapper_requires_the_private_root_and_preserves_other_arguments(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            real = directory / 'container'
            real.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
            real.chmod(0o700)
            expected = directory / 'expected root'
            expected.mkdir()
            env = dict(PATH=str(directory) + os.pathsep + os.environ['PATH'], CONTAINER_APP_ROOT=str(expected))
            benchmark.guard_private_start(directory, env)
            for command in (['system', 'start'], ['system', 'start', '--app-root', '/unrelated']):
                with self.subTest(command=command):
                    rejected = subprocess.run(['container', *command], env=env, capture_output=True)
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertEqual(rejected.stdout, b'')
            commands = (['system', 'start', '--app-root', str(expected), '--enable-kernel-install'],
                        ['run', '--rm', 'hinoshiba/workbench:latest', 'arg with spaces'])
            for command in commands:
                output = subprocess.run(['container', *command], env=env, text=True, capture_output=True, check=True)
                self.assertEqual(output.stdout.splitlines(), command)
                self.assertEqual(output.stderr, 'DF_HOST_SYSTEM_START\n' if command[0] == 'system' else '')
            startup_state = Path(env['DF_BENCH_START_STATE'])
            self.assertEqual(json.loads(startup_state.read_bytes()), {})
            # Apple's Swift JSON encoder may escape every slash in an image name.
            images = {'ghcr.io/apple/containerization/vminit:0.54.0': {}}
            (expected / 'state.json').write_text(json.dumps(images).replace('/', '\\/'))
            startup = subprocess.run(['container', *commands[0]], env=env, text=True, capture_output=True, check=True)
            self.assertEqual(startup.stderr, 'DF_HOST_SYSTEM_START\n')
            self.assertEqual(json.loads(startup_state.read_bytes()), images)

    def test_direct_prepared_rejects_native_fallback_layers(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            blobs = app / 'content/blobs/sha256'
            blobs.mkdir(parents=True)
            digest = 'sha256:' + hashlib.sha256(b'layer').hexdigest()
            (blobs / digest[7:]).write_bytes(b'layer')
            init_item = dict(digest='sha256:' + '1' * 64, size=1)
            init = dict(index=init_item, manifest=init_item, config=init_item, layers=[])
            image = dict(layers=[dict(digest=digest, size=5)])
            with patch.object(benchmark.oci, 'verify_blobs'), self.assertRaisesRegex(RuntimeError, 'canonical application layers'):
                benchmark.direct_snapshot(app, None, image, init, True)


class PhaseTraceTests(unittest.TestCase):
    def test_only_sanitized_observed_events_are_recorded_and_an_extra_archive_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            scripts = root / 'scripts'
            scripts.mkdir()
            script = scripts / 'launch.py'
            script.write_text("import sys\n"
                              "sys.audit('subprocess.Popen', 'container', ['container', 'image', 'pull', '--help'], None, None)\n"
                              "sys.audit('urllib.Request', 'https://example.invalid/v2/a/blobs/sha256:01?secret',"
                              " None, {'Authorization': 'secret'}, 'GET')\n")
            env = dict(os.environ, HOME=str(root))
            events = benchmark.phase_trace(root, env, {'compactArchive': {'digest': 'sha256:01'}})
            subprocess.run([sys.executable, str(script)], env=env, check=True)
            receipt = benchmark.stage_receipt(events, {}, 0, 'xz')
            self.assertEqual(set(receipt), {'launcherInterpreterStarted', 'nativeImagePullHelpCalled', 'xzArchiveRequested'})
            self.assertNotIn('secret', events.read_text())
            with self.assertRaisesRegex(RuntimeError, 'HTTP archive requests'):
                benchmark.stage_receipt(events, {}, 0, 'gzip')


class BandwidthTests(unittest.TestCase):
    def test_parallel_transfers_reserve_time_on_one_shared_link(self):
        link = benchmark.PublisherLink(8)
        with patch.object(benchmark.time, 'monotonic', side_effect=[10, 10, 13]), \
                patch.object(benchmark.time, 'sleep') as sleep:
            for _ in range(3):
                link.wait(1_000_000)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 2.0, 1.0])

    def test_timer_overshoot_does_not_accumulate_on_single_connection(self):
        link = benchmark.PublisherLink(8)
        with patch.object(benchmark.time, 'monotonic', side_effect=[10, 11.03, 12.06]), \
                patch.object(benchmark.time, 'sleep') as sleep:
            for _ in range(3):
                link.wait(1_000_000)
        for call, expected in zip(sleep.call_args_list, [1.0, .97, .94]):
            self.assertAlmostEqual(call.args[0], expected)
