"""Use an image publisher's sparse EXT4 artifact as a private Apple guest root."""
import base64
from concurrent.futures import Future, ThreadPoolExecutor
import contextlib
import ctypes
import fcntl
import gzip
from functools import cached_property
from http.client import HTTPException
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import sys
import tarfile
import tempfile
import time
import uuid
import zlib
from typing import NamedTuple, Optional
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener

from apple_rootfs_gzip import open_rootfs_gzip
from oci_registry import CACHED_JSON_LIMIT, INDEX, JSON_LIMIT, MANIFEST, Registry, digest
from container_runtime import apple_service_root, image_repository


TYPE = 'application/vnd.hinoshiba.apple-rootfs.v1'
LAYER = TYPE + '.ext4.tar+gzip'
XZ_TYPE = 'application/vnd.hinoshiba.apple-rootfs-xz.v1'
XZ_LAYER = XZ_TYPE + '.ext4.tar+xz'
XZ_MANIFEST = 'io.hinoshiba.apple-rootfs.xz-manifest'
XZ_FRAMES = 'io.hinoshiba.apple-rootfs.xz-frame-sizes'
BGZF_DIGEST = 'io.hinoshiba.apple-rootfs.bgzf-digest'
SUBJECT = 'io.hinoshiba.apple-rootfs.subject'
PREFIX = 'dockerfiles-rootfs-'
LABEL = 'io.hinoshiba.apple-rootfs.volume'


def encoded(data):
    return json.dumps(data, separators=(',', ':'), sort_keys=True).encode()


def descriptor(data, media_type):
    return dict(mediaType=media_type, digest='sha256:' + hashlib.sha256(data).hexdigest(), size=len(data))


def ref(entry):
    if not isinstance(entry, dict) or not {'mediaType', 'digest', 'size'} <= entry.keys():
        raise ValueError('Incomplete OCI descriptor')
    return {k: entry[k] for k in ('mediaType', 'digest', 'size')}


def arm64(entry):
    platform = entry.get('platform', {})
    return platform.get('os') == 'linux' and platform.get('architecture') == 'arm64'


def reference_path(cache, image):
    return cache / 'references' / hashlib.sha256(image.encode()).hexdigest()


def xz_raw_limit(allocated):
    # The sparse tar also contains a bounded decimal extent map and PAX headers.
    return min(16 * 1024**3, allocated + 8 * 1024**2)


def compact_layer(index, canonical, bgzf, expected, logical, allocated):
    entries = [entry for entry in index['manifests'] if entry.get('artifactType') == XZ_TYPE
               and entry.get('annotations', {}).get(SUBJECT) == canonical['digest']]
    if not entries and expected is None:
        return None
    if len(entries) != 1:
        raise ValueError('Expected one compact Apple root filesystem')
    entry = entries[0]
    if (entry.get('digest') != expected
            or entry.get('mediaType') != MANIFEST or type(entry.get('size')) is not int or not 0 < entry['size'] <= 64 * 1024
            or not isinstance(entry.get('data'), str) or len(entry['data']) != 4 * ((entry['size'] + 2) // 3)):
        raise ValueError('Unbound or oversized compact Apple manifest')
    data = base64.b64decode(entry['data'], validate=True)
    if descriptor(data, MANIFEST) != ref(entry):
        raise ValueError('Invalid embedded Apple manifest digest or size')
    manifest = json.loads(data)
    if (manifest.get('schemaVersion') != 2 or manifest.get('mediaType') != MANIFEST
            or manifest.get('artifactType') != XZ_TYPE or ref(manifest['subject']) != ref(canonical)
            or ref(manifest['config']) != descriptor(b'{}', 'application/vnd.oci.empty.v1+json')
            or len(manifest['layers']) != 1):
        raise ValueError('Invalid compact Apple root filesystem manifest')
    layer = manifest['layers'][0]
    hints = layer['annotations']
    if (layer.get('mediaType') != XZ_LAYER or hints.get('org.opencontainers.image.title') != 'snapshot.tar.xz'
            or hints.get(BGZF_DIGEST) != bgzf['digest'] or digest(layer['digest']) == bgzf['digest']
            or hints.get('io.hinoshiba.apple-rootfs.logical-bytes') != str(logical)
            or hints.get('io.hinoshiba.apple-rootfs.allocated-bytes') != str(allocated)
            or type(layer.get('size')) is not int or not 0 < layer['size'] <= 4 * 1024**3):
        raise ValueError('Compact Apple disk does not match its compatibility disk')
    try:
        from apple_rootfs_xz import validate_sizes
    except ImportError:
        # Some Python installations omit the optional stdlib lzma module.
        return None
    if validate_sizes(json.loads(hints[XZ_FRAMES]), xz_raw_limit(allocated)) != layer['size']:
        raise ValueError('Inconsistent compact Apple disk frame sizes')
    return layer


def is_public_composite(registry):
    return (registry.origin == 'https://registry-1.docker.io'
            and registry.repository in ('hinoshiba/workbench', 'hinoshiba/claude-codex'))


def public_index(registry):
    from apple_ai_packages import NoRedirect, chunks, system_proxy
    transport = {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy', 'ssl_cert_file', 'ssl_cert_dir'}
    if (not is_public_composite(registry)
            or any(value and key.lower() in transport for key, value in os.environ.items()) or system_proxy()):
        return registry.tagged_index()
    # Docker Hub documents this anonymous pull endpoint. If it changes, let
    # the registry supply its current challenge through the usual index lookup.
    url = f'https://auth.docker.io/token?service=registry.docker.io&scope=repository:{registry.repository}:pull'
    deadline = time.monotonic() + 2
    token = None
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(url, timeout=1) as response:
            if response.status != 200:
                raise ValueError('Unexpected Docker Hub token response')
            record = json.loads(b''.join(chunks(response, 32 * 1024, deadline)))
        if isinstance(record, dict):
            token = record.get('token') or record.get('access_token')
    except HTTPError as error:
        error.close()
    except (OSError, ValueError, HTTPException, RecursionError):
        pass
    if isinstance(token, str) and re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', token):
        registry.token = token
        try:
            return registry.tagged_index()
        except HTTPError as error:
            error.close()
            if error.code not in (401, 403):
                raise
            registry.token = None
    return registry.tagged_index()


class CachedMetadata:
    """Read only the three JSON objects named by the authenticated OCI index."""

    def __init__(self, objects):
        self.objects = objects

    def json(self, kind, desc):
        expected = digest(desc['digest'])
        raw = self.objects[expected].encode('utf-8')
        size = desc['size']
        if (type(size) is not int or not 0 <= size <= CACHED_JSON_LIMIT or len(raw) != size
                or 'sha256:' + hashlib.sha256(raw).hexdigest() != expected):
            raise ValueError('Incorrect cached OCI object digest or size')
        return json.loads(raw)


def existing_template(cache, layer):
    disk = cache / 'images' / digest(layer['digest'])[7:] / 'snapshot'
    if any(path.is_symlink() for path in (disk.parent.parent, disk.parent, disk)):
        return None
    return disk if disk.is_file() else None


def saved_reference(path, limit=2 * 1024**2):
    if path.parent.is_symlink():
        return None
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as source:
            st = os.fstat(source.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077
                    or st.st_size > limit):
                return None
            raw = source.read(st.st_size + 1)
        return json.loads(raw) if len(raw) == st.st_size else None
    except (OSError, ValueError, RecursionError):
        return None


def read_config(reader, canonical, *, native=False):
    manifest = reader.json('manifests', canonical)
    if native and (manifest.get('schemaVersion') != 2 or manifest.get('mediaType') != MANIFEST
                   or manifest['config'].get('mediaType') != 'application/vnd.oci.image.config.v1+json'):
        raise ValueError('Invalid native arm64 image manifest or config descriptor')
    config = reader.json('blobs', manifest['config'])
    if config.get('os') != 'linux' or config.get('architecture') != 'arm64':
        raise ValueError('Incorrect canonical image platform')
    settings = config.get('config', {})
    if not isinstance(settings, dict) or not isinstance(settings.get('Labels') or {}, dict):
        raise ValueError('Malformed canonical OCI image settings')
    return config


class NativeAI:
    def __init__(self, registry, index, arm):
        self.registry = registry
        self.index = index
        self.arm = arm

    @cached_property
    def config(self):
        return read_config(self.registry, self.arm, native=True)

    def matches(self, record):
        descriptor = record['configuration']['descriptor']
        if descriptor['digest'] != self.index or descriptor['mediaType'] != INDEX:
            return False
        [variant] = [v for v in record['variants'] if arm64(v) and v['platform'].get('variant') in (None, 'v8')]
        config = variant['config']
        if variant['digest'] != self.arm['digest'] or (config.get('os'), config.get('architecture')) != ('linux', 'arm64'):
            return False
        expected = self.config['config'].get('Labels') or {}
        actual = config['config'].get('Labels') or {}
        capabilities = ('apple-ai-package-prefetch', 'apple-ai-plugin-prefetch', 'apple-ai-direct-seeds')
        return all(actual.get('io.hinoshiba.' + key) == expected.get('io.hinoshiba.' + key) for key in capabilities)

    @classmethod
    def from_index(cls, registry, index):
        if (index.get('schemaVersion') != 2 or index.get('mediaType') != INDEX
                or any(item.get('artifactType') for item in index.get('manifests', []))):
            return None
        [arm] = [item for item in index['manifests'] if arm64(item)]
        if arm.get('mediaType') != MANIFEST or arm['platform'].get('variant') not in (None, 'v8'):
            return None
        raw = registry.metadata['index'].encode('utf-8')
        return cls(registry, 'sha256:' + hashlib.sha256(raw).hexdigest(), arm)


class Delivery:
    def __init__(self, registry, layer, logical_size, allocated_size, config):
        self.registry = registry
        self.layer = layer
        self.logical_size = logical_size
        self.allocated_size = allocated_size
        self._config = config
        self.legacy_layer = None

    @property
    def config(self):
        if isinstance(self._config, Future):
            try:
                self._config = self._config.result()
            except (TypeError, KeyError, AttributeError, IndexError) as error:
                raise ValueError('Malformed canonical OCI image configuration') from error
        return self._config

    @classmethod
    def resolve(cls, image, *, config_pool=None, cold_public_ai=False, cache=None):
        registry = Registry(image)
        previous = None
        if is_public_composite(registry):
            registry.metadata = {}
            if cache is not None:
                previous = saved_reference(reference_path(cache, image))
            if previous and registry.index_digest:
                restored = cls.restore_metadata(registry, image, cache, previous, registry.index_digest)
                if restored:
                    return restored
        warm_tag = isinstance(previous, dict) and previous.get('image') == image and not registry.index_digest
        index = public_index(registry) if warm_tag or cold_public_ai else registry.tagged_index()
        if previous and not registry.index_digest and 'index' in registry.metadata:
            expected = 'sha256:' + hashlib.sha256(registry.metadata['index'].encode()).hexdigest()
            restored = cls.restore_metadata(registry, image, cache, previous, expected)
            if restored:
                return restored
        delivery = cls.from_index(image, registry, index, config_pool=config_pool)
        if (delivery is None and cold_public_ai and is_public_composite(registry)
                and registry.repository == 'hinoshiba/claude-codex'):
            return NativeAI.from_index(registry, index)
        return delivery

    @classmethod
    def restore_metadata(cls, registry, image, cache, record, expected):
        try:
            if record['image'] != image or record['metadataIndex'] != expected:
                return None
            objects = record['metadata']
            if not isinstance(objects, dict) or len(objects) != 4:
                return None
            raw = objects['index'].encode('utf-8')
            if len(raw) > CACHED_JSON_LIMIT or 'sha256:' + hashlib.sha256(raw).hexdigest() != expected:
                return None
            result = cls.from_index(image, registry, json.loads(raw), local=CachedMetadata(objects))
            if result is None:
                return None
            for layer in (result.legacy_layer, result.layer):
                if not layer:
                    continue
                disk = existing_template(cache, layer)
                if disk is not None:
                    result.check_snapshot(disk)
                    result.layer = layer
                    registry.metadata = objects
                    return result
        except (OSError, TypeError, KeyError, ValueError, AttributeError, RecursionError):
            pass
        return None

    @classmethod
    def from_index(cls, image, registry, index, *, config_pool=None, local=None):
        source = local or registry
        candidates = [d for d in index.get('manifests', []) if d.get('artifactType') == TYPE]
        if not candidates:
            return None
        if index.get('schemaVersion') != 2 or index.get('mediaType') != INDEX:
            raise ValueError('Invalid canonical OCI index')
        variants = [d for d in index['manifests'] if arm64(d)]
        if len(variants) != 1:
            raise ValueError('Expected one canonical arm64 manifest')
        canonical = variants[0]
        matches = [d for d in candidates if d.get('annotations', {}).get(SUBJECT) == canonical['digest']]
        if len(matches) != 1:
            raise ValueError('Apple root filesystem is ambiguous or references a different release')

        pending_config = None
        if config_pool is not None:
            # These immutable descriptors share the index's pull-only token.
            # Give concurrent requests separate HTTP opener/redirect state.
            reader = Registry(image)
            reader.token = registry.token
            reader.metadata = registry.metadata
            pending_config = config_pool.submit(read_config, reader, canonical)
        artifact = source.json('manifests', matches[0])
        if (matches[0].get('mediaType') != MANIFEST or canonical.get('mediaType') != MANIFEST
                or ref(artifact.get('config', {})) != descriptor(b'{}', 'application/vnd.oci.empty.v1+json')
                or artifact.get('schemaVersion') != 2 or artifact.get('mediaType') != MANIFEST or artifact.get('artifactType') != TYPE
                or ref(artifact['subject']) != ref(canonical) or len(artifact.get('layers', [])) != 1):
            raise ValueError('Invalid Apple root filesystem artifact')
        layer = artifact['layers'][0]
        annotations = layer.get('annotations', {})
        if layer.get('mediaType') != LAYER or annotations.get('org.opencontainers.image.title') != 'snapshot.tar.gz':
            raise ValueError('Unrecognized Apple root filesystem format')
        logical = int(annotations['io.hinoshiba.apple-rootfs.logical-bytes'])
        allocated = int(annotations['io.hinoshiba.apple-rootfs.allocated-bytes'])
        if not 1024**2 <= allocated <= 16 * 1024**3 or not allocated <= logical <= 1024**4:
            raise ValueError('Unsafe Apple root filesystem geometry')
        compact = compact_layer(index, canonical, layer, artifact.get('annotations', {}).get(XZ_MANIFEST), logical, allocated)
        delivery = cls(registry, compact or layer, logical, allocated, pending_config or read_config(source, canonical))
        if compact is not None:
            delivery.legacy_layer = layer
        return delivery

    @property
    def supports_direct_ai_seeds(self):
        return (self.config.get('config', {}).get('Labels') or {}).get('io.hinoshiba.apple-ai-direct-seeds') == '1'

    @classmethod
    def for_image(cls, image, cache, *, initial_lookup=None):
        # Match normal pull's offline behavior for a previously verified tag.
        saved = reference_path(cache, image)
        try:
            delivery = initial_lookup.result() if initial_lookup is not None else cls.resolve(image, cache=cache)
        except (TypeError, KeyError, AttributeError, IndexError) as error:
            raise ValueError('Malformed OCI root filesystem release') from error
        except (URLError, TimeoutError, HTTPException) as error:
            if isinstance(error, HTTPError) and error.code < 500:
                raise
            record = saved_reference(saved, limit=4 * JSON_LIMIT)
            if not isinstance(record, dict) or record.get('image') != image:
                raise
            if 'metadata' in record or 'metadataIndex' in record:
                registry = Registry(image)
                expected = registry.index_digest or record.get('metadataIndex')
                known = cls.restore_metadata(registry, image, cache, record, expected)
                if known is None:
                    raise
                return known
            delivery = cls(Registry(image), record['layer'], record['logical'], record['allocated'], record['config'])
            template = cache / 'images' / digest(delivery.layer['digest'])[7:] / 'snapshot'
            if not template.is_file():
                raise
            return delivery
        if delivery is None or isinstance(delivery, NativeAI):
            saved.unlink(missing_ok=True)
            return delivery
        if delivery.legacy_layer and existing_template(cache, delivery.legacy_layer) is not None:
            delivery.layer = delivery.legacy_layer
        return delivery

    def remember(self, image, cache):
        # Keep the previous offline reference if replacing it fails to download,
        # decode, verify, or clone. Publish only a completely usable template.
        saved = reference_path(cache, image)
        saved.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        record = dict(image=image, layer=self.layer, logical=self.logical_size, allocated=self.allocated_size,
                      config=self.config)
        objects = getattr(self.registry, 'metadata', None)
        if isinstance(objects, dict) and len(objects) == 4 and 'index' in objects:
            record['metadataIndex'] = 'sha256:' + hashlib.sha256(objects['index'].encode()).hexdigest()
            record['metadata'] = objects
        with tempfile.NamedTemporaryFile(dir=saved.parent, delete=False) as f:
            f.write(encoded(record))
        Path(f.name).replace(saved)

    def network_domain(self, runtime):
        process = self.config.get('config', {})
        if process.get('User') not in (None, '', '0', 'root', '0:0', 'root:root'):
            raise ValueError('Prepared composite images require their normal root setup entrypoint')
        settings = json.loads(runtime.call(['system', 'property', 'list', '--format', 'json'], capture=True).stdout)
        domain = settings['dns'].get('domain') or ''
        if domain and (len(domain) > 254 or not re.fullmatch(r'[a-zA-Z0-9._-]+', domain)):
            raise ValueError('Unsupported Apple DNS domain for prepared launch')
        return domain

    def guest_command(self, args, command, domain, masks=()):
        config = self.config.get('config', {})
        entrypoint = config.get('Entrypoint') or []
        if '--entrypoint' in args:
            position = args.index('--entrypoint')
            entrypoint = [args[position + 1]]
            del args[position:position + 2]
        argv = entrypoint + (command or config.get('Cmd') or [])
        if not argv:
            raise ValueError('Prepared image has no command')
        # -I -S keeps user-controlled modules and site overrides out of this
        # short root initialization, even if the workdir is a writable share.
        script = Path(__file__).with_name('apple_guest_network.py').read_text()
        args.extend(['--entrypoint', '/usr/local/bin/python3'])
        # Only the launcher's own read-only .ai-ignore masks may supersede
        # guest-generated files. The guest verifies each actual mount first.
        targets = [path for path in ('/etc', '/etc/hosts', '/etc/resolv.conf') if Path(path) in masks]
        if '/etc' in targets:
            targets = ['/etc']
        return ['-ISc', script, domain, ','.join(targets), *argv]

    def template(self, cache, on_download=None, *, overlap_open=False):
        key = digest(self.layer['digest'])[7:]
        directory = cache / 'images' / key
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (directory / 'lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # A killed download can leave a private staging directory behind.
            for partial in directory.glob('partial-*'):
                if partial.is_dir() and not partial.is_symlink():
                    shutil.rmtree(partial)
            target = directory / 'snapshot'
            if target.exists():
                self.check_snapshot(target)
                return target
            if shutil.disk_usage(directory).free < self.allocated_size + 512 * 1024**2:
                raise OSError('Insufficient free space for the Apple root filesystem')
            with tempfile.TemporaryDirectory(dir=directory, prefix='partial-') as work:
                disk = Path(work) / 'snapshot'
                if on_download and not overlap_open:
                    on_download()
                # Decode only into unshared temporary storage. A failed digest,
                # even after valid decompression, discards the entire disk.
                with contextlib.ExitStack() as transfer:
                    response = self.registry.stream('blobs', self.layer, 4 * 1024**3)
                    if overlap_open and on_download:
                        # TLS/redirect setup and server response latency overlap
                        # native setup. Only this thread decodes and publishes.
                        with ThreadPoolExecutor(max_workers=1) as pool:
                            opened = pool.submit(transfer.enter_context, response)
                            on_download()
                            compressed = opened.result()
                    else:
                        compressed = transfer.enter_context(response)
                    if self.layer['mediaType'] == XZ_LAYER:
                        from apple_rootfs_macos_xz import open_xz
                        frames = json.loads(self.layer['annotations'][XZ_FRAMES])
                        archive = open_xz(compressed, frames, xz_raw_limit(self.allocated_size))
                    else:
                        archive = open_rootfs_gzip(compressed)
                    with archive as source:
                        try:
                            unpack_from_stream(source, disk, self.logical_size, self.allocated_size)
                        except (EOFError, zlib.error) as error:
                            raise ValueError('Incomplete or invalid compressed Apple root filesystem') from error
                self.check_snapshot(disk)
                disk.chmod(0o400)
                disk.replace(target)
            return target

    def check_snapshot(self, snapshot):
        st = snapshot.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid()
                or st.st_size != self.logical_size):
            raise ValueError('Invalid prepared root filesystem file')
        with snapshot.open('rb') as f:
            f.seek(1024)
            superblock = f.read(512)
        if len(superblock) != 512 or superblock[56:58] != b'\x53\xef':
            raise ValueError('Prepared filesystem has no EXT4 superblock')
        inode_count, block_count = struct.unpack_from('<II', superblock, 0)
        block_shift = struct.unpack_from('<I', superblock, 24)[0]
        features = struct.unpack_from('<I', superblock, 96)[0]
        if features & 0x80:  # EXT4_FEATURE_INCOMPAT_64BIT
            block_count |= struct.unpack_from('<I', superblock, 336)[0] << 32
        if (not inode_count or not features & 0x40 or block_shift > 6
                or block_count * (1024 << block_shift) != self.logical_size):
            raise ValueError('Prepared EXT4 geometry does not match its descriptor')

    def shim(self, runtime, cache):
        # The volume supplies every executable. OCI metadata still controls the
        # command, environment, entrypoint, user, workdir and image labels.
        layer = io.BytesIO()
        with tarfile.open(fileobj=layer, mode='w') as tar:
            for name in ('dev', 'etc', 'proc', 'run', 'sys', 'tmp'):
                member = tarfile.TarInfo(name)
                member.type = tarfile.DIRTYPE
                member.mode = 0o1777 if name == 'tmp' else 0o755
                tar.addfile(member)
        raw = layer.getvalue()
        ld = descriptor(raw, 'application/vnd.oci.image.layer.v1.tar')
        config = {key: self.config[key] for key in ('os', 'architecture', 'variant', 'os.version', 'os.features', 'config')
                  if key in self.config}
        config['rootfs'] = {'type': 'layers', 'diff_ids': [ld['digest']]}
        c = encoded(config)
        cd = descriptor(c, 'application/vnd.oci.image.config.v1+json')
        m = encoded(dict(schemaVersion=2, mediaType=MANIFEST, config=cd, layers=[ld]))
        md = descriptor(m, MANIFEST)
        tag = 'localhost/dockerfiles-rootfs-shim:' + md['digest'][7:]
        locks = cache / 'shims'
        locks.mkdir(exist_ok=True)
        with (locks / md['digest'][7:]).open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = runtime.call(['image', 'inspect', tag], capture=True, check=False)
            if current.returncode == 0:
                variants = json.loads(current.stdout)[0]['variants']
                if any(v['digest'] == md['digest'] and arm64(v) for v in variants):
                    return tag
                raise ValueError('A different image occupies the prepared root shim tag')
            index = encoded(dict(schemaVersion=2, mediaType=INDEX, manifests=[
                dict(md, platform={'os': 'linux', 'architecture': 'arm64'},
                     annotations={'org.opencontainers.image.ref.name': tag, 'io.containerd.image.name': tag})]))
            with tempfile.TemporaryDirectory() as work:
                path = Path(work) / 'shim.tar'
                with tarfile.open(path, 'w') as tar:
                    members = {'index.json': index, 'oci-layout': b'{"imageLayoutVersion":"1.0.0"}'}
                    for desc, data in ((cd, c), (ld, raw), (md, m)):
                        members['blobs/sha256/' + desc['digest'][7:]] = data
                    for name, data in members.items():
                        member = tarfile.TarInfo(name)
                        member.size = len(data)
                        tar.addfile(member, io.BytesIO(data))
                runtime.call(['image', 'load', '--input', str(path)], capture=True)
            return tag


class PreparedGuest(NamedTuple):
    image: str
    volume: str
    delivery: Delivery
    domain: str
    ai_packages: Optional[Path] = None
    ai_plugins: Optional[Path] = None


def tar_header(stream):
    try:
        return tarfile.TarInfo.frombuf(stream.read(512), 'utf-8', 'strict')
    except (tarfile.HeaderError, UnicodeError) as error:
        raise ValueError('Invalid sparse tar header') from error


def pax_fields(stream):
    header = tar_header(stream)
    if header.type != tarfile.XHDTYPE or not 0 < header.size <= 64 * 1024:
        raise ValueError('Expected a bounded sparse PAX header')
    data = stream.read(header.size)
    if len(data) != header.size or stream.read(-header.size % 512).strip(b'\0'):
        raise ValueError('Truncated or malformed sparse PAX header')
    fields = {}
    position = 0
    while position < len(data):
        space = data.find(b' ', position, position + 12)
        if space == -1 or not data[position:space].isdigit() or len(fields) >= 64:
            raise ValueError('Invalid PAX field')
        end = position + int(data[position:space])
        if not space + 2 < end <= len(data) or data[end - 1:end] != b'\n':
            raise ValueError('Invalid PAX field length')
        name, sep, value = data[space + 1:end - 1].partition(b'=')
        if not sep or name in fields:
            raise ValueError('Invalid or duplicate PAX key')
        fields[name] = value
        position = end
    return fields


def sparse_number(stream):
    line = stream.readline(24)
    if not re.fullmatch(rb'[0-9]{1,18}\n', line):
        raise ValueError('Malformed sparse extent map')
    return int(line), len(line)


def unpack_snapshot(archive, output, logical, allocated):
    with gzip.open(archive, 'rb') as source:
        unpack_from_stream(source, output, logical, allocated)


def unpack_from_stream(source, output, logical, allocated):
    # GNU sparse PAX 1.0 stores a bounded decimal map before the file data.
    # Only write into our new file; archive paths, hardlinks, modes and xattrs
    # never control host filesystem operations.
    fields = pax_fields(source)
    if (fields.get(b'GNU.sparse.major') != b'1' or fields.get(b'GNU.sparse.minor') != b'0'
            or fields.get(b'GNU.sparse.name') != b'snapshot'
            or fields.get(b'GNU.sparse.realsize') != str(logical).encode()
            or fields.get(b'path', b'snapshot') != b'snapshot' or b'linkpath' in fields):
        raise ValueError('Expected one sparse regular file named snapshot')
    member = tar_header(source)
    if (member.type != tarfile.REGTYPE or member.linkname or Path(member.name).is_absolute()
            or '..' in Path(member.name).parts or Path(member.name).name != 'snapshot'):
        raise ValueError('Invalid sparse file member')
    count, map_bytes = sparse_number(source)
    if not 0 < count <= 131072:
        raise ValueError('Unexpected number of disk extents')
    extents = []
    previous = written = 0
    for _ in range(count):
        offset, a = sparse_number(source)
        length, b = sparse_number(source)
        map_bytes += a + b
        if offset < previous or offset + length > logical or written + length > allocated:
            raise ValueError('Invalid prepared root filesystem extent')
        previous = offset + length
        written += length
        extents.append((offset, length))
    map_padding = -map_bytes % 512
    if (member.size != map_bytes + map_padding + written
            or fields.get(b'size', str(member.size).encode()) != str(member.size).encode()
            or source.read(map_padding).strip(b'\0')):
        raise ValueError('Sparse archive sizes disagree')
    with output.open('xb') as disk:
        # A sparse file at its final size keeps APFS from reserving space past
        # each streamed extent as though the file were growing sequentially.
        disk.truncate(logical)
        for offset, remaining in extents:
            disk.seek(offset)
            while remaining:
                block = source.read(min(1024**2, remaining))
                if not block:
                    raise ValueError('Truncated prepared root filesystem extent')
                disk.write(block)
                remaining -= len(block)
    trailer = source.read(32769)
    if not 1024 + (-member.size % 512) <= len(trailer) <= 32768 or trailer.strip(b'\0'):
        raise ValueError('Unexpected data after the prepared root filesystem')


def cache_path(home):
    return home / 'Library/Caches/dockerfiles/apple-rootfs-v1'


@contextlib.contextmanager
def cache_lock(cache, exclusive=False, *, wait=True):
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = cache.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError('The prepared root filesystem cache must be private to this user')
    with (cache / 'index.lock').open('a+b') as lock:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(lock, mode if wait else mode | fcntl.LOCK_NB)
        except BlockingIOError:
            if wait:
                raise
            yield False
            return
        yield True


def prepared_repository(image):
    # Both spellings use the same OCI host for prepared content, including old short-name records.
    repository = image_repository(image)
    registry, _, path = repository.partition('/')
    return 'docker.io/' + path if registry == 'registry-1.docker.io' else repository


def reclaim(cache, repository=None, *, all_images=False, wait=True):
    if not cache.is_dir():
        return
    # At this point every in-flight consumer holds an independent volume clone.
    # During acquisition/clone consumers instead take a shared cache lock.
    with cache_lock(cache, exclusive=True, wait=wait) as acquired:
        if not acquired:
            return
        references, images = cache / 'references', cache / 'images'
        for parent in (references, images):
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                print('[runtime] Skipping cleanup of an invalid Apple cache directory.', file=sys.stderr)
                return
        referenced = set()
        unknown_owner = False
        for item in references.iterdir() if references.exists() else ():
            if not re.fullmatch(r'[0-9a-f]{64}', item.name):
                continue
            if all_images:
                if item.is_symlink() or not item.is_dir():
                    item.unlink()
                continue
            record = saved_reference(item, limit=4 * JSON_LIMIT)
            try:
                image = record['image']
                if not isinstance(image, str) or reference_path(cache, image) != item:
                    raise ValueError('Mismatched reference')
                key = digest(record['layer']['digest'])[7:]
            except (KeyError, TypeError, ValueError):
                unknown_owner = True
                continue
            if repository and prepared_repository(image) == prepared_repository(repository):
                item.unlink()
            else:
                referenced.add(key)
        # A damaged tag could still own any template, including one used offline.
        if unknown_owner:
            print('[runtime] Retaining Apple templates until damaged cache references are refreshed.', file=sys.stderr)
            return
        for directory in images.iterdir() if images.exists() else ():
            if (re.fullmatch(r'[0-9a-f]{64}', directory.name) and directory.name not in referenced
                    and not directory.is_symlink() and directory.is_dir()):
                shutil.rmtree(directory)


def inspect_volume(runtime, name):
    result = runtime.call(['volume', 'inspect', name], capture=True, check=False)
    if result.returncode:
        if 'not found' in (result.stderr or '').lower():
            return None
        raise OSError('Could not inspect Apple root volume ' + name)
    records = json.loads(result.stdout)
    config = records[0]['configuration'] if len(records) == 1 else {}
    if config.get('name') != name or config.get('labels', {}).get(LABEL) != name or config.get('format') != 'ext4':
        raise ValueError('Unexpected Apple volume identity')
    return config


def delete_lease(runtime, lease):
    if not inspect_volume(runtime, lease.name):
        lease.unlink(missing_ok=True)
        return
    if runtime.call(['volume', 'delete', lease.name], capture=True, check=False).returncode == 0:
        lease.unlink(missing_ok=True)


def lease_directory(runtime, cache):
    status = json.loads(runtime.call(['system', 'status', '--format', 'json'], capture=True).stdout)
    root = apple_service_root(status)
    if root is None:
        raise ValueError('Cannot identify the active Apple container service')
    return cache / 'leases' / hashlib.sha256(os.fsencode(root)).hexdigest()


def reap(runtime, cache):
    # Apple checks references atomically before deletion. The host lock covers
    # the earlier interval between creating a volume and starting its guest.
    if not (cache / 'leases').is_dir():
        return
    for path in lease_directory(runtime, cache).glob(PREFIX + '*'):
        if not re.fullmatch(PREFIX + r'[0-9a-f]{32}', path.name):
            continue
        try:
            with path.open('rb') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                delete_lease(runtime, path)
        except (BlockingIOError, FileNotFoundError):
            continue


def clone_disk(source, destination):
    # clonefile must succeed: falling back to a dense copy of a 512 GiB
    # logical disk can exhaust the host filesystem.
    libc = ctypes.CDLL(None, use_errno=True)
    clone = libc.clonefile
    clone.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    clone.restype = ctypes.c_int
    if clone(os.fsencode(source), os.fsencode(destination), 0):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))


@contextlib.contextmanager
def guest_volume(runtime, cache, delivery, *, on_download=None, on_cached=None):
    candidate = getattr(runtime, 'new_apple_init', None)
    # Release the template lock before joining the native image pull.
    with contextlib.ExitStack() as tasks:
        downloading = False

        def start_downloads():
            nonlocal downloading
            downloading = True
            if candidate:
                from apple_kernel import prefetch_init
                tasks.enter_context(prefetch_init(runtime, *candidate))
            if on_download:
                on_download()
        template = delivery.template(cache, on_download=start_downloads, overlap_open=on_cached is not None)
        if not downloading and on_cached:
            on_cached()
    leases = lease_directory(runtime, cache)
    leases.mkdir(mode=0o700, parents=True, exist_ok=True)
    reap(runtime, cache)
    name = PREFIX + uuid.uuid4().hex
    lease = leases / name
    with tempfile.NamedTemporaryFile(dir=leases, prefix='.new-', delete=False) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        Path(lock.name).replace(lease)
        try:
            runtime.call(['volume', 'create', '--label', LABEL + '=' + name, '-s', str(delivery.logical_size), name],
                         capture=True)
            config = inspect_volume(runtime, name)
            if not config:
                raise ValueError('The new Apple volume was not found')
            block = Path(config['source'])
            st = block.lstat()
            if (not block.is_absolute() or block.parent.name != name or not stat.S_ISREG(st.st_mode)
                    or st.st_nlink != 1 or st.st_uid != os.getuid() or st.st_size != delivery.logical_size):
                raise ValueError('Unexpected Apple volume backing file')
            clone = block.with_name('prepared-' + uuid.uuid4().hex)
            try:
                clone_disk(template, clone)
                clone.chmod(0o600)
                clone.replace(block)
            finally:
                clone.unlink(missing_ok=True)
            yield name
        finally:
            delete_lease(runtime, lease)
