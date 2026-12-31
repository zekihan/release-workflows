import hashlib
from pathlib import Path
import tempfile
import unittest
import json
import subprocess
import os
import shutil
import importlib.util
from unittest.mock import patch

registry_spec = importlib.util.spec_from_file_location('test_registry', Path(__file__).with_name('test_registry.py'))
registry = importlib.util.module_from_spec(registry_spec)
registry_spec.loader.exec_module(registry)
fixture_archive = registry.fixture_archive

ROOT = Path(__file__).parents[1]
SKOPEO = shutil.which('skopeo')
if not SKOPEO and os.environ.get('REQUIRE_SKOPEO') == '1':
    raise RuntimeError('REQUIRE_SKOPEO=1 but skopeo is not installed or not on PATH')

@unittest.skipUnless(SKOPEO, 'skopeo is required for native archive merge tests')
class MergeTests(unittest.TestCase):
    def test_archive_platforms_must_match_the_selected_image_configs(self):
        namespace = {'__name__': 'test'}
        for script in ['policy.py', 'registry.py']:
            exec(compile((ROOT / 'scripts' / script).read_text(), script, 'exec'), namespace)
        with tempfile.TemporaryDirectory() as directory:
            archive = fixture_archive(directory, ('amd64', 'arm64'), config_arch='amd64')
            with self.assertRaisesRegex(ValueError, 'linux/arm64.*linux/amd64'):
                namespace['inspect_image'](f'oci-archive:{archive}')

    def test_platform_variants_match_indexes_and_single_manifests(self):
        namespace = {'__name__': 'test'}
        for script in ['policy.py', 'registry.py']:
            exec(compile((ROOT / 'scripts' / script).read_text(), script, 'exec'), namespace)
        for indexed in (True, False):
            with self.subTest(indexed=indexed), tempfile.TemporaryDirectory() as directory:
                archive = fixture_archive(directory, ('arm',), indexed=indexed, variant='v7')
                info = namespace['inspect_image'](f'oci-archive:{archive}')
                namespace['validate_platforms'](info['index'], 'linux/arm/v7', info['platform'])
                namespace['validate_platforms'](info['index'], 'linux/arm', info['platform'])
                with self.assertRaisesRegex(ValueError, 'linux/arm/v6'):
                    namespace['validate_platforms'](info['index'], 'linux/arm/v6', info['platform'])

    def test_inspect_and_verify_access_to_arm64_only_index(self):
        namespace = {'__name__': 'test'}
        for script in ['policy.py', 'registry.py']:
            exec(compile((ROOT / 'scripts' / script).read_text(), script, 'exec'), namespace)
        with tempfile.TemporaryDirectory() as directory:
            archive = fixture_archive(directory, architectures=('arm64',))
            source = f'oci-archive:{archive}'
            top_descriptor, = json.loads((Path(directory) / 'layout/index.json').read_text())['manifests']
            info = namespace['inspect_image'](source)
            self.assertEqual(info['digest'], top_descriptor['digest'])
            self.assertEqual(info['platform'], 'linux/arm64')
            self.assertEqual(info['fingerprint'], 'fixture')
            with patch.dict(os.environ, {'PUBLIC_IMAGE': 'true'}):
                namespace['verify_access'](source, top_descriptor['digest'])
                with self.assertRaisesRegex(ValueError, 'Anonymous pull'):
                    namespace['verify_access'](source, 'sha256:' + '0' * 64)

    def test_native_archives_merge_deterministically_and_preserve_platforms(self):
        namespace = {'__name__': 'test'}
        for script in ['policy.py', 'registry.py', 'merge_oci.py']:
            exec(compile((ROOT / 'scripts' / script).read_text(), script, 'exec'), namespace)
        with tempfile.TemporaryDirectory() as directory:
            source = fixture_archive(directory)
            checksum = hashlib.sha256(source.read_bytes()).hexdigest()
            first, second = Path(directory) / 'first.tar', Path(directory) / 'second.tar'
            namespace['merge_archives']([(source, checksum)], first)
            namespace['merge_archives']([(source, checksum)], second)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            raw = subprocess.check_output(['skopeo', 'inspect', '--raw', f'oci-archive:{first}'])
            self.assertEqual({x['platform']['architecture'] for x in json.loads(raw)['manifests']}, {'amd64', 'arm64'})
            with self.assertRaisesRegex(ValueError, 'checksum'):
                namespace['merge_archives']([(source, '0' * 64)], first)

    def test_local_archive_requires_consistent_build_labels_on_all_platforms(self):
        namespace = {'__name__': 'test'}
        for script in ['policy.py', 'registry.py', 'merge_oci.py']:
            exec(compile((ROOT / 'scripts' / script).read_text(), script, 'exec'), namespace)
        for key, value in [('org.opencontainers.image.version', '0.9.0'),
                           ('org.opencontainers.image.revision', 'b' * 40),
                           ('io.zekihan.build-inputs', 'previous')]:
            with self.subTest(label=key), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                amd = fixture_archive(root / 'amd', ('amd64',))
                arm = fixture_archive(root / 'arm', ('arm64',), labels={key: value})
                sources = [(path, hashlib.sha256(path.read_bytes()).hexdigest()) for path in (amd, arm)]
                target = root / 'combined.tar'
                namespace['merge_archives'](sources, target)
                with self.assertRaisesRegex(ValueError, 'Inconsistent image build metadata'):
                    namespace['inspect_image'](f'oci-archive:{target}')

    def test_native_single_manifest_archives_merge_without_attestations(self):
        namespace = {'__name__': 'test'}
        for script in ['policy.py', 'registry.py', 'merge_oci.py']:
            exec(compile((ROOT / 'scripts' / script).read_text(), script, 'exec'), namespace)
        with tempfile.TemporaryDirectory() as directory:
            sources = []
            for arch in ['amd64', 'arm64']:
                archive = fixture_archive(Path(directory) / arch, architectures=(arch,), indexed=False)
                sources.append((archive, hashlib.sha256(archive.read_bytes()).hexdigest()))
            target = Path(directory) / 'combined.tar'
            namespace['merge_archives'](sources, target)
            info = namespace['inspect_image'](f'oci-archive:{target}')
            namespace['validate_platforms'](info['index'], 'linux/amd64,linux/arm64', info['platform'])
            info = namespace['inspect_image'](f'oci-archive:{sources[0][0]}')
            namespace['validate_platforms'](info['index'], 'linux/amd64', info['platform'])
            with self.assertRaises(ValueError):
                namespace['validate_platforms'](info['index'], 'linux/amd64,linux/arm64', info['platform'])
