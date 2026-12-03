"""Read public OCI images without forwarding Docker credentials to other services."""
import contextlib
import hashlib
import io
import json
import re
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, parse_http_list, parse_keqv_list

from container_runtime import image_repository


INDEX = 'application/vnd.oci.image.index.v1+json'
MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
JSON_LIMIT = 8 * 1024**2
CACHED_JSON_LIMIT = 128 * 1024


def digest(value):
    if not isinstance(value, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', value):
        raise ValueError('Invalid OCI SHA-256 digest')
    return value


class InvalidImageEnvironment(ValueError):
    """Safe to report without including image-supplied environment data."""


def validated_execution_config(image):
    if not isinstance(image, dict):
        raise InvalidImageEnvironment('Expected an OCI image config object')
    execution = image.get('config')
    if execution is None:
        return {}
    if not isinstance(execution, dict):
        raise InvalidImageEnvironment('Expected an OCI execution config object')
    environment = execution.get('Env')
    if environment is None:
        return execution
    if not isinstance(environment, list) or any(not isinstance(entry, str) or entry.find('=') < 1 for entry in environment):
        # Old Apple CLIs may fill a bare name from the host when launching.
        raise InvalidImageEnvironment('OCI config.Env entries must be NAME=VALUE strings')
    return execution


class SecureRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        current = urlsplit(req.full_url)
        if target.scheme != 'https' and (target.scheme, target.netloc) != (current.scheme, current.netloc):
            raise ValueError('Insecure OCI redirect')
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and target.netloc != current.netloc:
            redirected.remove_header('Authorization')
        return redirected


class VerifiedStream(io.RawIOBase):
    def __init__(self, response, size, expected):
        self.response = response
        self.remaining = size
        self.expected = expected
        self.checksum = hashlib.sha256()

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.remaining == 0:
            return 0
        block = self.response.read(min(len(buffer), self.remaining))
        if not block or len(block) > self.remaining:
            raise ValueError('Incomplete or oversized OCI object')
        self.checksum.update(block)
        self.remaining -= len(block)
        buffer[:len(block)] = block
        return len(block)

    def verify(self):
        if self.remaining or self.response.read(1) or 'sha256:' + self.checksum.hexdigest() != self.expected:
            raise ValueError('Incorrect OCI object digest or size')


class Registry:
    def __init__(self, image):
        named, separator, pinned = image.partition('@')
        self.index_digest = digest(pinned) if separator else None
        _, has_tag, tag = named.rsplit('/', 1)[-1].partition(':')
        if has_tag and not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}', tag):
            raise ValueError('Invalid OCI tag')
        if not has_tag and not self.index_digest:
            raise ValueError('Expected an OCI tag or digest')
        repo = image_repository(named)
        domain, self.repository = repo.split('/', 1)
        if not re.fullmatch(r'[a-z0-9._-]+(?::[0-9]+)?', domain) or not re.fullmatch(r'[a-z0-9._/-]+', self.repository):
            raise ValueError('Invalid OCI registry or repository')
        if '..' in self.repository.split('/'):
            raise ValueError('Invalid OCI repository')
        self.tag = self.index_digest or tag
        host = 'registry-1.docker.io' if domain == 'docker.io' else domain
        scheme = 'http' if host.split(':')[0] in ('127.0.0.1', 'localhost') else 'https'
        self.origin = f'{scheme}://{host}'
        self.prefix = f'{self.origin}/v2/{self.repository}/'
        self.opener = build_opener(SecureRedirect())
        self.token = None
        self.metadata = None

    def retain_json(self, key, raw):
        if self.metadata is not None and len(raw) <= CACHED_JSON_LIMIT:
            # OCI JSON is UTF-8. Preserve its exact bytes, including whitespace.
            with contextlib.suppress(UnicodeDecodeError):
                self.metadata[key] = raw.decode('utf-8')

    def open(self, resource):
        url = self.prefix + resource
        headers = {'Accept': ', '.join((INDEX, MANIFEST, 'application/vnd.docker.distribution.manifest.list.v2+json',
                                        'application/vnd.docker.distribution.manifest.v2+json'))}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        try:
            return self.opener.open(Request(url, headers=headers), timeout=30)
        except HTTPError as error:
            if error.code != 401 or self.token:
                raise
            scheme, _, challenge = error.headers.get('WWW-Authenticate', '').partition(' ')
            error.close()
            params = parse_keqv_list(parse_http_list(challenge))
            realm = params.get('realm', '')
            destination = urlsplit(realm)
            token_host = 'auth.docker.io' if self.origin == 'https://registry-1.docker.io' else urlsplit(self.origin).netloc
            if (scheme.lower() != 'bearer' or destination.scheme != 'https' or destination.netloc != token_host
                    or destination.query or destination.fragment):
                raise ValueError('Unsupported OCI authentication challenge')
            query = urlencode({'service': params.get('service', ''), 'scope': 'repository:' + self.repository + ':pull'})
            with self.opener.open(realm + '?' + query, timeout=30) as response:
                raw = response.read(JSON_LIMIT + 1)
                if len(raw) > JSON_LIMIT:
                    raise ValueError('Oversized OCI token response')
                auth = json.loads(raw)
            self.token = auth.get('token') or auth['access_token']
            return self.open(resource)

    def tagged_index(self):
        with self.open('manifests/' + self.tag) as response:
            raw = response.read(JSON_LIMIT + 1)
            if len(raw) > JSON_LIMIT:
                raise ValueError('Oversized OCI index')
            expected = response.headers.get('Docker-Content-Digest')
            actual = 'sha256:' + hashlib.sha256(raw).hexdigest()
            if (expected and digest(expected) != actual) or (self.index_digest and self.index_digest != actual):
                raise ValueError('Incorrect OCI index digest')
            self.retain_json('index', raw)
            return json.loads(raw)

    @contextlib.contextmanager
    def stream(self, kind, descriptor, limit):
        expected = digest(descriptor['digest'])
        size = descriptor['size']
        if type(size) is not int or not 0 <= size <= limit:
            raise ValueError('Unexpected OCI object size')
        with self.open(kind + '/' + expected) as response:
            raw = VerifiedStream(response, size, expected)
            with io.BufferedReader(raw, buffer_size=1024**2) as source:
                yield source
                if source.read(1):
                    raise ValueError('Unconsumed OCI data')
                raw.verify()

    def copy(self, kind, descriptor, target, limit):
        with self.stream(kind, descriptor, limit) as source:
            while True:
                block = source.read(1024**2)
                if not block:
                    break
                target.write(block)

    def json(self, kind, descriptor):
        out = io.BytesIO()
        self.copy(kind, descriptor, out, JSON_LIMIT)
        raw = out.getvalue()
        self.retain_json(descriptor['digest'], raw)
        return json.loads(raw)
