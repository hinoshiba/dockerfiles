"""Stream immutable Docker Hub objects anonymously for an optional WAN cold trial."""
import base64
import hashlib
import importlib
import json
import re
import sys
from urllib.request import ProxyHandler, build_opener


class PublicImage:
    def __init__(self, checkout, reference):
        # Use the same anonymous OCI transport as the released Apple consumer.
        # No Docker daemon, login Keychain, .docker/config.json or proxy account.
        sys.path.insert(0, str(checkout / 'scripts'))
        try:
            transport = importlib.import_module('oci_registry')
        except ModuleNotFoundError as exc:
            raise ValueError('--public needs a checkout with the anonymous OCI reader in scripts/oci_registry.py') from exc
        finally:
            sys.path.pop(0)
        tagged, separator, digest = reference.partition('@')
        if separator and not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
            raise ValueError('Expected a complete public SHA-256 reference digest')
        self.pin = digest or None
        self.client = transport.Registry(tagged)
        if self.client.origin != 'https://registry-1.docker.io':
            raise ValueError('The public comparison accepts only Docker Hub repositories')
        self.client.opener = build_opener(ProxyHandler({}), transport.SecureRedirect())
        self.reference = reference

    def current_index(self, expected=None):
        # The direct path only needs this one digest to detect a tag change. The
        # referenced manifest, artifact and config are immutable across samples.
        if self.pin and expected and self.pin != expected:
            raise ValueError('Public index override conflicts with the image reference')
        expected = self.pin or expected
        if expected is not None and not re.fullmatch(r'sha256:[0-9a-f]{64}', expected):
            raise ValueError('Expected a complete public SHA-256 index digest')
        with self.client.open('manifests/' + (expected or self.client.tag)) as response:
            data = response.read(8 * 2**20 + 1)
            digest = 'sha256:' + hashlib.sha256(data).hexdigest()
            if len(data) > 8 * 2**20 or response.headers.get('Docker-Content-Digest') != digest:
                raise ValueError('Invalid public index size or digest header')
        if expected is not None and digest != expected:
            raise ValueError('Public registry did not return the requested immutable index')
        return digest, data

    def inventory(self, expected=None):
        digest, data = self.current_index(expected)
        index = json.loads(data)
        desc = dict(digest=digest, size=len(data), mediaType=index['mediaType'])
        if 'manifests' not in index:
            config = self.client.json('blobs', index['config'])
            if config.get('os') != 'linux' or config.get('architecture') != 'arm64':
                raise ValueError('Public single-manifest image is not Linux arm64')
            return dict(reference=self.reference, index=desc, manifest=desc, config=index['config'], layers=index['layers'])
        arm64 = [d for d in index['manifests'] if d.get('platform', {}).get('os') == 'linux'
                 and d['platform'].get('architecture') == 'arm64']
        if len(arm64) != 1:
            raise ValueError('Expected one published Linux arm64 variant')
        manifest = self.client.json('manifests', arm64[0])
        image = dict(reference=self.reference, index=desc, manifest=arm64[0],
                     config=manifest['config'], layers=manifest['layers'])
        for artifact_type, artifact_key, archive_key in (
                ('application/vnd.hinoshiba.apple-rootfs.v1', 'artifact', 'archive'),
                ('application/vnd.hinoshiba.apple-rootfs-xz.v1', 'compactArtifact', 'compactArchive')):
            matches = [d for d in index['manifests'] if d.get('artifactType') == artifact_type
                       and d.get('annotations', {}).get('io.hinoshiba.apple-rootfs.subject') == arm64[0]['digest']]
            if not matches:
                continue
            if len(matches) != 1:
                raise ValueError('Multiple supplemental root filesystems for one format')
            entry = matches[0]
            if 'data' in entry:
                encoded = entry['data']
                if type(entry['size']) is not int or not 0 < entry['size'] <= 64 * 1024 or len(encoded) != 4 * ((entry['size'] + 2) // 3):
                    raise ValueError('Invalid embedded public manifest length')
                data = base64.b64decode(encoded, validate=True)
                if len(data) != entry['size'] or 'sha256:' + hashlib.sha256(data).hexdigest() != entry['digest']:
                    raise ValueError('Invalid embedded public manifest digest')
                artifact = json.loads(data)
            else:
                artifact = self.client.json('manifests', entry)
            if artifact['subject']['digest'] != arm64[0]['digest'] or len(artifact['layers']) != 1:
                raise ValueError('Invalid published root filesystem subject or payload')
            image[artifact_key] = matches[0]
            image[archive_key] = artifact['layers'][0]
            image['empty'] = artifact['config']
        return image

    def register(self, server, image, repository, prepared_only):
        refs = [('manifests', image['index']), ('manifests', image['manifest']), ('blobs', image['config'])]
        if not prepared_only:
            refs.extend(('blobs', layer) for layer in image['layers'])
        for key, kind in supplemental_objects(image):
            refs.append((kind, image[key]))
        for kind, descriptor in refs:
            route = (descriptor, RemoteBody(self.client, kind))
            server.routes[f'/v2/{repository}/{kind}/{descriptor["digest"]}'] = route
        server.routes[f'/v2/{repository}/manifests/verified'] = server.routes[
            f'/v2/{repository}/manifests/{image["index"]["digest"]}']


def supplemental_objects(image):
    for key, kind in (('artifact', 'manifests'), ('empty', 'blobs'), ('archive', 'blobs'),
                      ('compactArtifact', 'manifests'), ('compactArchive', 'blobs')):
        if key in image:
            yield key, kind


class RemoteBody:
    def __init__(self, client, kind):
        self.client = client
        self.kind = kind

    def write(self, output, descriptor):
        self.client.copy(self.kind, descriptor, output, 4 * 2**30)
        return descriptor['size']
