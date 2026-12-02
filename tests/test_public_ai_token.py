import hashlib
import io
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from apple_rootfs import public_index
from oci_registry import Registry


def response(data):
    source = io.BytesIO(data)
    source.status = 200
    source.headers = {}
    return source


class PublicAITokenTests(unittest.TestCase):
    def setUp(self):
        body = b'{"schemaVersion":2}'
        self.digest = 'sha256:' + hashlib.sha256(body).hexdigest()
        self.registry = Registry('hinoshiba/claude-codex@' + self.digest)
        self.index = response(body)
        self.registry.opener = Mock()
        self.registry.opener.open.return_value = self.index
        self.first = Mock()
        self.first.open.return_value = response(b'{"token":"fixture.public.token"}')
        for context in (patch('apple_rootfs.build_opener', return_value=self.first),
                        patch.dict(os.environ, {}, clear=True)):
            context.start()
            self.addCleanup(context.stop)
        context = patch('apple_ai_packages.system_proxy', return_value=False)
        self.proxy = context.start()
        self.addCleanup(context.stop)

    def test_anonymous_request_uses_only_the_published_pull_scope(self):
        self.assertEqual(public_index(self.registry), {'schemaVersion': 2})
        self.first.open.assert_called_once_with(
            'https://auth.docker.io/token?service=registry.docker.io&scope=repository:hinoshiba/claude-codex:pull',
            timeout=1)
        request = self.registry.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, self.registry.prefix + 'manifests/' + self.digest)
        self.assertEqual(request.get_header('Authorization'), 'Bearer fixture.public.token')
        self.assertTrue(self.first.open.return_value.closed)
        self.assertTrue(self.index.closed)

    def test_rejected_token_retries_using_the_registry_challenge(self):
        for code in (401, 403):
            with self.subTest(code=code):
                self.check_rejected_token(code)

    def check_rejected_token(self, code):
        self.registry.token = None
        self.registry.opener.open.reset_mock()
        self.first.open.return_value = response(b'{"token":"fixture.public.token"}')
        self.index = response(b'{"schemaVersion":2}')
        rejected = HTTPError('https://registry-1.docker.io', code, 'rejected', {}, response(b''))
        challenge = HTTPError('https://registry-1.docker.io', 401, 'challenge', {'WWW-Authenticate':
            'Bearer realm="https://auth.docker.io/token",service="registry.docker.io"'}, response(b''))
        self.registry.opener.open.side_effect = [rejected, challenge, response(b'{"token":"following"}'), self.index]
        self.assertEqual(public_index(self.registry), {'schemaVersion': 2})
        first, retry, auth, accepted = [call.args[0] for call in self.registry.opener.open.call_args_list]
        self.assertEqual(first.get_header('Authorization'), 'Bearer fixture.public.token')
        self.assertIsNone(retry.get_header('Authorization'))
        self.assertTrue(auth.startswith('https://auth.docker.io/token?'))
        self.assertEqual(accepted.get_header('Authorization'), 'Bearer following')
        self.assertTrue(rejected.closed)
        self.assertTrue(challenge.closed)

    def test_authenticated_manifest_must_still_match_the_pinned_digest(self):
        self.registry.opener.open.return_value = response(b'{}')
        with self.assertRaisesRegex(ValueError, 'Incorrect OCI index digest'):
            public_index(self.registry)
        self.registry.opener.open.assert_called_once()

    def test_optional_token_failure_falls_back_without_a_bearer(self):
        for invalid in (b'{}', b'[]', b'{"token":"bad token"}', b'x' * 32769, b'invalid json', b'[' * 4000 + b']' * 4000,
                        URLError('timed out'), HTTPError('https://auth.docker.io', 503, 'unavailable', {}, response(b''))):
            with self.subTest(kind=type(invalid)):
                if isinstance(invalid, bytes):
                    self.first.open.return_value = response(invalid)
                    self.first.open.side_effect = None
                else:
                    self.first.open.side_effect = invalid
                self.registry.opener.open.return_value = response(b'{"schemaVersion":2}')
                self.assertEqual(public_index(self.registry), {'schemaVersion': 2})
                self.assertIsNone(self.registry.opener.open.call_args.args[0].get_header('Authorization'))
                if isinstance(invalid, HTTPError):
                    self.assertTrue(invalid.closed)

    def test_forbidden_index_remains_an_error_after_discovery_retry(self):
        registry = Registry('hinoshiba/workbench:202648')
        registry.opener = Mock()
        denied = [HTTPError('', 403, 'forbidden', {}, response(b'')) for _ in range(2)]
        registry.opener.open.side_effect = denied
        with self.assertRaises(HTTPError) as caught:
            public_index(registry)
        self.assertEqual(caught.exception.code, 403)
        self.assertEqual(registry.opener.open.call_count, 2)
        self.assertIsNone(registry.token)
        caught.exception.close()

    def test_public_workbench_uses_its_own_scope_and_still_requests_the_mutable_tag(self):
        registry = Registry('docker.io/hinoshiba/workbench:202648')
        registry.opener = Mock()
        registry.opener.open.return_value = response(b'{"schemaVersion":2}')
        self.assertEqual(public_index(registry), {'schemaVersion': 2})
        self.first.open.assert_called_once_with(
            'https://auth.docker.io/token?service=registry.docker.io&scope=repository:hinoshiba/workbench:pull',
            timeout=1)
        request = registry.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, registry.prefix + 'manifests/202648')
        self.assertEqual(request.get_header('Authorization'), 'Bearer fixture.public.token')

    def test_custom_transports_and_other_repositories_use_normal_discovery(self):
        for image, overrides, system in (
                ('hinoshiba/claude-codex:latest', {'HTTPS_PROXY': 'http://example.invalid'}, False),
                ('hinoshiba/claude-codex:latest', {'SSL_CERT_FILE': '/fixture.pem'}, False),
                ('hinoshiba/claude-codex:latest', {}, True),
                ('hinoshiba/other:latest', {}, False),
                ('example.invalid/hinoshiba/claude-codex:latest', {}, False)):
            with self.subTest(image=image, overrides=overrides, system=system), patch.dict(os.environ, overrides):
                registry = Registry(image)
                self.proxy.return_value = system
                with patch.object(registry, 'tagged_index', return_value={}) as read:
                    self.assertEqual(public_index(registry), {})
                    read.assert_called_once_with()
        self.first.open.assert_not_called()
