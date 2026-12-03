import copy
from email.message import Message
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import native_composite_release as native
from publish_apple_rootfs import descriptor, encode


SHA = 'a' * 40
DIGEST = 'sha256:' + 'b' * 64
GROUP = dict(source=SHA, images=list(native.IMAGES), week='202648', run='123')


class NativeReleaseTests(unittest.TestCase):
    def test_plan_selects_only_requested_native_targets_by_digest_with_provenance(self):
        group = native.selection(SHA, '202648', ['claude-codex'])
        plan = native.plan(group, 'arm64')
        self.assertEqual(plan['group']['default']['targets'], ['claude-codex'])
        target = plan['target']['claude-codex']
        self.assertEqual(target['platforms'], ['linux/arm64'])
        self.assertNotIn('tags', target)
        self.assertEqual(target['labels']['org.opencontainers.image.revision'], SHA)
        self.assertEqual(target['attest'], ['type=provenance,mode=max'])
        self.assertEqual(target['output'], [{'type':'image', 'name':'hinoshiba/claude-codex', 'push':'true',
                                           'name-canonical':'true', 'push-by-digest':'true', 'oci-mediatypes':'true'}])
        for source, week, names in [('main','202648',['workbench']), (SHA,'202654',['workbench']),
                                    (SHA,'202648',['other/workbench']), (SHA,'202648',['workbench','workbench'])]:
            with self.assertRaises(ValueError):
                native.selection(source, week, names)

    def test_snapshot_checks_the_event_workflows_from_a_shallow_checkout_before_registry_access(self):
        with tempfile.TemporaryDirectory() as directory:
            upstream = Path(directory) / 'upstream'
            checkout = Path(directory) / 'checkout'
            upstream.mkdir()

            def git(*args, repo=upstream):
                return subprocess.check_output(['git', '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid',
                                                '-c', 'commit.gpgsign=false', *args], cwd=repo, text=True).strip()

            def commit(path, content):
                file = upstream / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(content)
                git('add', path)
                git('commit', '-qm', path)
                return git('rev-parse', 'HEAD')

            git('init', '-q', '-b', 'master')
            publisher = '.github/workflows/publish_native_composites.yml'
            commit('scripts/plan_image_changes.py', 'initial selection rule')
            commit('scripts/image_build.py', 'initial image inputs')
            old_workflow = commit(publisher, 'version one')
            old_rule = commit(publisher, 'version two')
            old_inputs = commit('scripts/plan_image_changes.py', 'new selection rule')
            current_contract = commit('scripts/image_build.py', 'new image inputs')
            for event, selected in ((old_workflow, old_rule), (old_rule, old_inputs), (old_inputs, current_contract)):
                with self.subTest(event=event), self.assertRaisesRegex(RuntimeError, 'current default branch'):
                    native.verify_publisher_contract(upstream, event, selected)
            source = commit('.github/workflows/unrelated.yml', 'independent workflow change')
            git('clone', '--quiet', '--depth=1', upstream.as_uri(), str(checkout))
            self.assertEqual(git('rev-parse', '--is-shallow-repository', repo=checkout), 'true')
            with patch.object(native, 'ROOT', checkout), patch.object(native, 'current_tag', return_value=DIGEST) as tags:
                for event in ('', old_workflow, old_rule, old_inputs):
                    with self.subTest(event=event), patch.dict(os.environ, GITHUB_ACTIONS='true', GITHUB_SHA=event):
                        with self.assertRaisesRegex((ValueError, RuntimeError), 'workflow revision|current default branch'):
                            native.snapshot(dict(GROUP, source=source))
                        tags.assert_not_called()
                for event in (current_contract, source):
                    with self.subTest(event=event), patch.dict(os.environ, GITHUB_ACTIONS='true', GITHUB_SHA=event):
                        receipt = native.snapshot(dict(GROUP, source=source))
                        self.assertEqual(receipt['source'], source)
                        self.assertEqual(tags.call_count, 4)
                        tags.reset_mock()

    def test_receipts_require_identical_source_run_week_targets_and_architecture(self):
        group = dict(GROUP, images=['claude-codex'])
        result = native.record(group, 'arm64', ('', DIGEST))
        with self.assertRaises(ValueError):
            native.record(group, 'arm64', (DIGEST, DIGEST))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'receipt'
            path.write_bytes(encode(result))
            self.assertEqual(native.receipt(path, dict(group, arch='arm64'), 'indexes'), {'claude-codex':DIGEST})
            for mismatch in [dict(source='b'*40),dict(run='1'),dict(week='202649'),dict(images=['workbench']),dict(arch='amd64')]:
                with self.assertRaises(ValueError):
                    native.receipt(path, dict(dict(group, arch='arm64'), **mismatch), 'indexes')

    def test_only_distribution_manifest_unknown_can_authorize_creating_absent_tag(self):
        registry = Mock(prefix='https://registry-1.docker.io/v2/hinoshiba/workbench/')
        url = registry.prefix + 'manifests/202648'
        for status, location, code, allowed in [(404,url,'MANIFEST_UNKNOWN',True), (401,url,'UNAUTHORIZED',False),
                                                (404,url,'NAME_UNKNOWN',False), (404,'https://auth.docker.io/token','MANIFEST_UNKNOWN',False)]:
            error = HTTPError(location, status, 'registry', Message(), BytesIO(encode({'errors':[{'code':code}]})))
            with self.subTest(status=status,code=code,location=location), patch.object(native, 'Registry', return_value=registry):
                registry.open.side_effect = error
                if allowed:
                    self.assertIsNone(native.current_tag('docker.io/hinoshiba/workbench','202648'))
                else:
                    with self.assertRaises(HTTPError):
                        native.current_tag('docker.io/hinoshiba/workbench','202648')


def release_registry(arch, source, **settings):
    objects = {}
    def object_(body, media):
        reference = descriptor(encode(body), media)
        objects[reference['digest']] = body
        return reference
    cfg = object_({'os':'linux','architecture':arch,'config':{'Labels':{'org.opencontainers.image.source':native.SOURCE,
                    'org.opencontainers.image.revision':source}, **settings}}, 'application/vnd.oci.image.config.v1+json')
    image = object_({'schemaVersion':2,'mediaType':native.MANIFEST,'config':cfg,'layers':[]},native.MANIFEST)
    image['platform']={'os':'linux','architecture':arch}
    kind='https://slsa.dev/provenance/v1'
    statement = {'_type':'https://in-toto.io/Statement/v1','subject':[{'digest':{'sha256':image['digest'][7:]}}],
                 'predicateType':kind, 'predicate':{'runDetails':{}}}
    layer = object_(statement, 'application/vnd.in-toto+json')
    layer['annotations']={'in-toto.io/predicate-type':kind}
    evidence = object_({'schemaVersion':2,'mediaType':native.MANIFEST,'layers':[layer]},native.MANIFEST)
    evidence['platform']={'os':'unknown','architecture':'unknown'}
    evidence['annotations']={'vnd.docker.reference.type':'attestation-manifest','vnd.docker.reference.digest':image['digest']}
    registry = Mock()
    registry.tagged_index.return_value = {'schemaVersion':2,'mediaType':native.INDEX,'manifests':[image,evidence]}
    registry.json.side_effect = lambda _, record: objects[record['digest']]
    return registry, statement


class CanonicalIndexTests(unittest.TestCase):
    def test_merge_keeps_every_image_attestation_descriptor_and_checks_architecture(self):
        registries = [release_registry(arch,SHA)[0] for arch in native.ARCHES]
        originals = [copy.deepcopy(reg.tagged_index()['manifests']) for reg in registries]
        with patch.object(native,'Registry',side_effect=registries):
            result = native.assemble('docker.io/hinoshiba/workbench', dict.fromkeys(native.ARCHES,DIGEST),SHA)
        self.assertEqual(result['manifests'],originals[0]+originals[1])
        with self.assertRaises(ValueError):
            native.manifests(registries[1], 'amd64', SHA)

    def test_both_platforms_reject_malformed_environment_before_tag_writes(self):
        for arch in native.ARCHES:
            registries = [release_registry(other, SHA, Env=['FIXTURE'] if other == arch else ['EMPTY=', 'VALUE=a=b'])[0]
                          for other in native.ARCHES]
            with self.subTest(arch=arch), patch.object(native, 'Registry', side_effect=registries), \
                    patch.object(native, 'current_tag') as tag, patch.object(native, 'push_manifest') as push, \
                    self.assertRaisesRegex(ValueError, 'NAME=VALUE') as error:
                native.promote(dict(GROUP, images=['workbench']), {'workbench': {'latest': DIGEST, GROUP['week']: DIGEST}},
                               {other: {'workbench': DIGEST} for other in native.ARCHES}, Path('.'))
            self.assertNotIn('FIXTURE', str(error.exception))
            tag.assert_not_called()
            push.assert_not_called()

    def test_missing_extra_unbound_provenance_or_different_source_is_rejected(self):
        for defect in ('missing','unexpected-child','wrong-index-subject','wrong-statement-subject','source','predicate'):
            registry, statement = release_registry('arm64', SHA)
            children = registry.tagged_index()['manifests']
            if defect == 'missing': children.pop()
            if defect == 'unexpected-child': children.append(dict(children[1],platform={'os':'other'}))
            if defect == 'wrong-index-subject': children[1]['annotations']['vnd.docker.reference.digest']=DIGEST
            if defect == 'wrong-statement-subject': statement['subject'][0]['digest']['sha256']='f'*64
            if defect == 'predicate': statement['predicateType']='https://example.invalid/'
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                native.manifests(registry,'arm64','c'*40 if defect=='source' else SHA)

    def test_check_all_tags_before_promotion_and_resume_only_own_partial_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            old = dict.fromkeys(native.IMAGES,{'latest':DIGEST,'202648':None})
            values = {native.REGISTRY+name+':'+tag:value for name in native.IMAGES for tag,value in old[name].items()}
            states = dict(values)
            inputs = {arch:dict.fromkeys(native.IMAGES,DIGEST) for arch in native.ARCHES}
            def index(repository, indexes, source):return {'schemaVersion':2,'mediaType':native.INDEX,'manifests':[repository]}
            def push(repo, content, dest):
                record=descriptor(encode(content),native.INDEX)
                path=dest/(record['digest'][7:]+'.json')
                path.write_bytes(encode(content))
                return record,path
            def move(_,__,___,media,tag,path): states[tag]=descriptor(path.read_bytes(),media)['digest']
            with patch.object(native,'assemble',side_effect=index),patch.object(native,'push_manifest',side_effect=push), \
                    patch.object(native,'current_tag',side_effect=lambda repo,tag:states[repo+':'+tag]), \
                    patch.object(native,'oras',side_effect=move) as mutate:
                states[native.REGISTRY+'claude-codex:202648']='sha256:'+'f'*64
                with self.assertRaises(RuntimeError):
                    native.promote(GROUP,old,inputs,directory)
                mutate.assert_not_called()
                states.update(values)
                already=descriptor(encode(index(native.REGISTRY+'workbench', inputs, SHA)),native.INDEX)['digest']
                states[native.REGISTRY+'workbench:latest']=already
                result=native.promote(GROUP,old,inputs,directory)
                self.assertEqual(mutate.call_count,3)
                self.assertEqual(result['workbench'],already)
                for name in native.IMAGES:
                    self.assertEqual({states[native.REGISTRY+name+':'+tag] for tag in old[name]},{result[name]})
