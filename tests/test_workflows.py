import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

WORKFLOWS = Path(__file__).parents[1] / '.github/workflows'


class WorkflowConditionTests(unittest.TestCase):
    def test_reusable_workflows_select_runner(self):
        for name in ('decide', 'image', 'release', 'go-checks'):
            with self.subTest(workflow=name):
                workflow = yaml.load((WORKFLOWS / f'{name}.yaml').read_text(), Loader=yaml.BaseLoader)
                runner = workflow['on']['workflow_call']['inputs']['runs-on']
                self.assertEqual(runner, {'type': 'string', 'default': 'ubuntu-latest'})
                for job_name, job in workflow['jobs'].items():
                    with self.subTest(job=job_name):
                        if (name, job_name) == ('image', 'build-arm'):
                            self.assertRegex(job['runs-on'], r'^ubuntu-\d+\.\d+-arm$')
                        else:
                            self.assertEqual(job['runs-on'], '${{ inputs.runs-on }}')

    def test_goreleaser_setup_covers_default_configs_and_release_binaries(self):
        config_check = (
            "hashFiles('.config/goreleaser.yml', '.config/goreleaser.yaml', '.goreleaser.yml', "
            "'.goreleaser.yaml', 'goreleaser.yml', 'goreleaser.yaml') != ''"
        )
        for name, job, condition in (
            ('image', 'build', config_check),
            ('image', 'build-arm', config_check),
            ('release', 'build', f'inputs.binaries || {config_check}'),
        ):
            with self.subTest(workflow=name, job=job):
                workflow = yaml.safe_load((WORKFLOWS / f'{name}.yaml').read_text())
                step = next(step for step in workflow['jobs'][job]['steps']
                            if step.get('uses', '').startswith('goreleaser/goreleaser-action@'))
                self.assertEqual(step['if'], '${{ ' + condition + ' }}')

    def test_image_archive_uses_gzip_for_docker_daemon_smoke_import(self):
        jobs = yaml.safe_load((WORKFLOWS / 'image.yaml').read_text())['jobs']
        for job in ('build', 'build-arm'):
            with self.subTest(job=job):
                step = next(step for step in jobs[job]['steps']
                            if step.get('uses', '').startswith('docker/build-push-action@'))
                exporter = dict(part.split('=', 1) for part in step['with']['outputs'].split(','))
                self.assertEqual(exporter['type'], 'oci')
                self.assertEqual(exporter['compression'], 'gzip')
                self.assertEqual(exporter['force-compression'], "${{ inputs.smoke-command != 'true' }}")

    def test_native_arm_artifact_and_cache_scope_do_not_collide_with_another_image(self):
        jobs = yaml.safe_load((WORKFLOWS / 'image.yaml').read_text())['jobs']
        for action, field in (
            ('actions/upload-artifact@', 'name'),
            ('docker/build-push-action@', 'cache-from'),
            ('docker/build-push-action@', 'cache-to'),
        ):
            with self.subTest(field=field):
                values = []
                for job, image in (('build', 'widget'), ('build-arm', 'widget'), ('build', 'widget-arm64')):
                    step = next(step for step in jobs[job]['steps'] if step.get('uses', '').startswith(action))
                    value = step['with'][field].replace('${{ inputs.image }}', image)
                    if field.startswith('cache-'):
                        value = re.search(r'(?:^|,)scope=([^,]+)', value).group(1)
                    values.append(value)
                self.assertEqual(len(set(values)), len(values), values)

    def test_release_has_no_unused_notes_file_input(self):
        release = yaml.safe_load((WORKFLOWS / 'release.yaml').read_text())
        self.assertNotIn('notes-file', release['on']['workflow_call']['inputs'])
        step = next(step for step in release['jobs']['build']['steps'] if step.get('id') == 'manifest')
        self.assertNotIn('NOTES_FILE', step.get('env', {}))
        self.assertNotIn('NOTES_FILE', step.get('run', ''))

    def test_image_qemu_defaults_to_false(self):
        image = yaml.safe_load((WORKFLOWS / 'image.yaml').read_text())
        self.assertEqual(image['on']['workflow_call']['inputs']['qemu'], {'type': 'boolean', 'default': False})

    def test_no_bare_always_in_generated_workflows(self):
        for path in sorted(WORKFLOWS.glob('*.yaml')):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if re.search(r'\balways\(\)', line):
                    self.assertIn('!cancelled()', line, f'{path.name}:{number} uses always() without !cancelled()')

    def test_every_external_uses_has_version_comment(self):
        for path in sorted(WORKFLOWS.glob('*.yaml')):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                match = re.search(r'\buses: (\S+)(.*)$', line)
                if match and not match.group(1).startswith('./'):
                    self.assertRegex(match.group(2), r'^ # v\d+\.\d+\.\d+$', f'{path.name}:{number} uses lacks version comment')


class GoChecksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load((WORKFLOWS / 'go-checks.yaml').read_text())
        cls.inputs = cls.workflow['on']['workflow_call']['inputs']
        cls.jobs = cls.workflow['jobs']
        cls.steps = cls.jobs['go']['steps']

    def test_pilot_steps_keep_their_order(self):
        names = [step.get('name') or step['uses'].split('@')[0] for step in self.steps]
        self.assertEqual(names, [
            'actions/checkout', 'actions/setup-node', 'actions/setup-go', 'goreleaser/goreleaser-action',
            'Prepare build inputs', 'Tidy', 'Check for reachable Go vulnerabilities',
            'golangci/golangci-lint-action', 'Lint', 'Fail if there are any changes', 'Test', 'Build snapshot',
        ])
        commands = [line for step in self.steps for line in step.get('run', '').splitlines()]
        self.assertIn('make tidy', commands)
        self.assertIn('make lint', commands)
        self.assertIn('git diff --exit-code', commands)
        self.assertIn('make test', commands)
        self.assertTrue(any(re.fullmatch(r'go run golang\.org/x/vuln/cmd/govulncheck@v[\d.]+ \./\.\.\.', command)
                            for command in commands))
        self.assertEqual(self.inputs['goreleaser-id']['default'], 'all')
        self.assertEqual(self.workflow['permissions'], {'contents': 'read'})
        for job in self.jobs.values():
            checkout_options = job['steps'][0]['with']
            self.assertEqual(checkout_options, {'ref': '${{ github.sha }}', 'fetch-depth': 0,
                                               'persist-credentials': False})

    def test_caller_options_reach_the_tools(self):
        node = self.steps[1]
        self.assertEqual(node['if'], "${{ inputs.node-version != '' }}")
        self.assertEqual(node['with']['node-version'], '${{ inputs.node-version }}')
        self.assertEqual(node['with']['cache-dependency-path'], '${{ inputs.node-cache-dependency-path }}')
        self.assertEqual(self.steps[2]['with']['go-version-file'], 'go.mod')
        self.assertEqual(self.steps[4]['env']['PREPARE'], '${{ inputs.prepare-command }}')
        self.assertEqual(self.steps[7]['with']['version'], '${{ inputs.lint-version }}')
        self.assertIn("format('--build-tags={0}', inputs.build-tags)", self.steps[7]['with']['args'])
        self.assertIn("format('-tags={0}', inputs.build-tags)", self.jobs['go']['env']['GOFLAGS'])

    def test_tracked_file_check_detects_staged_and_unstaged_changes(self):
        step = next(step for step in self.steps if step.get('name') == 'Fail if there are any changes')
        with tempfile.TemporaryDirectory() as directory:
            env = {'PATH': os.environ['PATH'], 'HOME': directory, 'GIT_CONFIG_NOSYSTEM': '1'}
            subprocess.run(['git', 'init', '-q'], cwd=directory, env=env, check=True)
            command = ['bash', '-ec', step['run']]
            subprocess.run(command, cwd=directory, env=env, check=True)
            (Path(directory) / 'go.sum').write_text('generated dependency data\n')
            for args in (['--intent-to-add'], []):
                with self.subTest(args=args):
                    subprocess.run(['git', 'add', *args, 'go.sum'], cwd=directory, env=env, check=True)
                    result = subprocess.run(command, cwd=directory, env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn('go.sum', result.stdout)

    def test_optional_jobs_are_opt_in_and_do_not_publish(self):
        for name, workflow_input in [('chart', 'chart-path'), ('container', 'container-context')]:
            with self.subTest(job=name):
                self.assertEqual(self.inputs[workflow_input], {'type': 'string', 'default': ''})
                self.assertEqual(self.jobs[name]['if'], "${{ inputs." + workflow_input + " != '' }}")
        self.assertEqual(self.jobs['chart']['steps'][-1]['env']['CHART_PATH'], '${{ inputs.chart-path }}')
        container_options = self.jobs['container']['steps'][-1]['with']
        self.assertEqual(container_options, {'context': '${{ inputs.container-context }}', 'push': False})

    def test_snapshot_command_preserves_single_target_build(self):
        snapshot = self.steps[-1]
        self.assertEqual(snapshot['if'], self.steps[3]['if'])
        self.assertEqual(snapshot['if'], "${{ inputs.goreleaser-id != '' }}")
        self.assertEqual(snapshot['env']['GORELEASER_ID'], '${{ inputs.goreleaser-id }}')
        result = subprocess.run(
            ['bash', '-ec', 'goreleaser() { printf "%s\\n" "$@"; }\n' + snapshot['run']],
            env={'GORELEASER_ID': 'app'}, check=True, capture_output=True, text=True,
        )
        self.assertEqual(result.stdout.splitlines(),
                         ['build', '--clean', '--snapshot', '--single-target', '--id', 'app', '--skip=before'])


class ImageBuildTests(unittest.TestCase):
    def test_checksum_step_only_succeeds_with_a_hashed_archive(self):
        jobs = yaml.safe_load((WORKFLOWS / 'image.yaml').read_text())['jobs']
        for job in ('build', 'build-arm'):
            with self.subTest(job=job), tempfile.TemporaryDirectory() as directory:
                step = next(step for step in jobs[job]['steps'] if step.get('id') == 'checksum')
                output = Path(directory) / 'outputs'
                output.touch()
                env = {'PATH': os.environ['PATH'], 'RUNNER_TEMP': directory, 'GITHUB_OUTPUT': str(output)}
                command = ['bash', '-ec', step['run']]
                result = subprocess.run(command, cwd=directory, env=env, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(output.read_text(), '')

                (Path(directory) / 'image.tar').write_bytes(b'fixture')
                subprocess.run(command, cwd=directory, env=env, check=True)
                self.assertEqual(output.read_text(), f"sha256={hashlib.sha256(b'fixture').hexdigest()}\n")

    def test_smoke_copy_uses_native_platform_when_goarch_is_set(self):
        jobs = yaml.safe_load((WORKFLOWS / 'image.yaml').read_text())['jobs']
        stubs = '''sudo() { :; }
go() { printf '%s\\n' "$GOARCH"; }
skopeo() { printf '%s\\n' "$@" > "$COPY_ARGS"; }
'''
        for job in ('build', 'build-arm'):
            with self.subTest(job=job), tempfile.TemporaryDirectory() as directory:
                step = next(step for step in jobs[job]['steps'] if step.get('name', '').startswith('Smoke-test'))
                copy_args = Path(directory) / 'copy-args'
                env = {'PATH': os.environ['PATH'], 'GOARCH': 's390x', 'RUNNER_TEMP': directory,
                       'COPY_ARGS': str(copy_args), 'SMOKE': 'test -s "$COPY_ARGS"'}
                result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', stubs + step['run']],
                                        cwd=directory, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(copy_args.read_text().splitlines(),
                                 ['copy', f'oci-archive:{directory}/image.tar',
                                  'docker-daemon:local/publishing-smoke:latest'])


class ReleaseBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        release = yaml.safe_load((WORKFLOWS / 'release.yaml').read_text())
        cls.inputs = release['on']['workflow_call']['inputs']
        cls.steps = release['jobs']['build']['steps']
        cls.publish_steps = release['jobs']['publish']['steps']

    def test_only_image_or_chart_releases_install_skopeo(self):
        self.assertEqual(self.inputs['image']['default'], '')
        self.assertEqual(self.inputs['chart-path']['default'], '')
        setup = next(step for step in self.publish_steps if 'command -v skopeo' in step.get('run', ''))
        self.assertEqual(setup.get('if'), "${{ inputs.image != '' || inputs.chart-path != '' }}")

    def test_goreleaser_uses_the_workflow_tag(self):
        step = next(step for step in self.steps if step.get('run', '').startswith('goreleaser release '))
        self.assertEqual(step.get('env', {}).get('GORELEASER_CURRENT_TAG'), '${{ github.ref_name }}')

    @unittest.skipUnless(shutil.which('helm'), 'helm is required for chart build tests')
    def test_chart_packaging_preserves_existing_release_archives(self):
        step = next(step for step in self.steps if 'helm package ' in step.get('run', ''))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chart = root / 'charts/widget'
            chart.mkdir(parents=True)
            (chart / 'Chart.yaml').write_text('apiVersion: v2\nname: widget\nversion: 0.1.0\n')
            env = {'PATH': os.environ['PATH'], 'CHART_PATH': 'charts/widget', 'CHART_NAME': 'widget',
                   'VERSION': '2.0.0', 'HELM_CONFIG_HOME': str(root / 'config'),
                   'HELM_CACHE_HOME': str(root / 'cache'), 'KUBECONFIG': str(root / 'kubeconfig')}
            command = ['bash', '-e', '-o', 'pipefail', '-c', step['run']]
            package = root / 'dist/widget-2.0.0.tgz'
            package.parent.mkdir()
            package.write_bytes(b'binary archive')
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Duplicate release asset name: widget-2.0.0.tgz', result.stderr)
            self.assertEqual(package.read_bytes(), b'binary archive')

            result = subprocess.run(command, cwd=root, env=env | {'CHART_NAME': 'other'}, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(package.read_bytes(), b'binary archive')

            binary = package.rename(root / 'dist/widget-linux-amd64.tgz')
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(package.is_file())
            self.assertEqual(binary.read_bytes(), b'binary archive')

    @unittest.skipUnless(shutil.which('helm'), 'helm is required for chart build tests')
    def test_chart_lint_checks_the_packaged_release_metadata(self):
        step = next(step for step in self.steps if 'helm package ' in step.get('run', ''))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chart = root / 'charts/widget'
            (chart / 'templates').mkdir(parents=True)
            (chart / 'Chart.yaml').write_text(
                'apiVersion: v2\nname: widget\nversion: 0.1.0\nappVersion: "0.1.0"\n')
            (chart / 'templates/settings.yaml').write_text('''apiVersion: v1
kind: ConfigMap
metadata:
  name: widget
data:
  settings: {{ if and (eq .Chart.Version "2.0.0") (eq .Chart.AppVersion "2.0.0") }}[unclosed{{ else }}ok{{ end }}
''')
            env = {'PATH': os.environ['PATH'], 'CHART_PATH': 'charts/widget', 'CHART_NAME': 'widget',
                   'VERSION': '2.0.0', 'HELM_CONFIG_HOME': str(root / 'config'),
                   'HELM_CACHE_HOME': str(root / 'cache'), 'KUBECONFIG': str(root / 'kubeconfig')}
            result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', step['run']], cwd=root, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('templates/settings.yaml: unable to parse YAML', result.stdout)
        self.assertEqual(step.get('env', {}).get('CHART_NAME'), '${{ inputs.chart-name }}')

    def test_manifest_includes_goreleaser_archive_formats(self):
        step = next(step for step in self.steps if step.get('id') == 'manifest')
        archives = [
            'widget.tar.gz', 'widget.tgz', 'widget.zip', 'widget.tar.xz', 'widget.txz',
            'widget.tar.zst', 'widget.tzst', 'widget.tar', 'widget.gz', 'widget.xz',
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dist = root / 'dist'
            dist.mkdir()
            for name in archives:
                (dist / name).write_bytes(name.encode())
            (dist / 'artifacts.json').write_text('[]')
            output = root / 'output'
            subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', step['run']], cwd=root, check=True,
                           env={'PATH': os.environ['PATH'], 'GITHUB_OUTPUT': str(output)})
            staged = root / 'release-assets'
            manifest_data = (staged / 'manifest.json').read_bytes()
            manifest = json.loads(manifest_data)
            self.assertEqual(set(manifest), {*archives, 'SHA256SUMS'})
            for name in archives:
                self.assertEqual((staged / name).read_bytes(), name.encode())
                self.assertEqual(manifest[name], hashlib.sha256(name.encode()).hexdigest())
            self.assertEqual(output.read_text(), f'sha256={hashlib.sha256(manifest_data).hexdigest()}\n')

    def test_public_checksums_verify_downloadable_release_assets(self):
        build = next(step for step in self.steps if step.get('id') == 'manifest')
        publish = self.publish_steps[-1]
        archive = 'widget-linux-amd64.zip'
        chart = 'widget-2.0.0.tgz'
        sbom = 'widget.sbom.json'
        changelog = 'CHANGELOG.md'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dist = root / 'dist'
            dist.mkdir()
            for name in (archive, chart, sbom, changelog, 'checksums.txt'):
                (dist / name).write_text(name)
            (dist / 'artifacts.json').write_text(json.dumps([{'type': 'SBOM', 'path': f'dist/{sbom}'}]))
            output = root / 'output'
            subprocess.run(['bash', '-e', '-c', build['run']], cwd=root, check=True,
                           env={'PATH': os.environ['PATH'], 'GITHUB_OUTPUT': str(output), 'BINARIES': 'true'})
            artifact = root / 'artifact'
            (root / 'release-assets').rename(artifact)

            # Model GitHub by copying only the filenames passed as upload arguments.
            gh = root / 'gh'
            gh.write_text("""#!/bin/bash
set -e
case "$1 $2" in
    'release view') exit 1 ;;
    'api '*) echo '[]' ;;
    'release create')
        while [[ "$1" != --notes-file ]]; do shift; done
        test "$2" = artifact/CHANGELOG.md
        test "$3" = --
        shift 3
        mkdir public
        cp -- "$@" public/
        ;;
    *) exit 2 ;;
esac
""")
            gh.chmod(0o755)
            env = {'PATH': f'{root}:{os.environ["PATH"]}', 'VERSION': '2.0.0', 'GITHUB_REF': 'refs/tags/v2.0.0',
                   'GITHUB_RELEASE': 'true', 'GITHUB_REPOSITORY': 'owner/widget', 'CHART_PATH': '', 'IMAGE': '',
                   'MANIFEST_SHA256': output.read_text().strip().removeprefix('sha256=')}
            publish_command = ['bash', '-e', '-c', publish['run']]
            (artifact / changelog).write_text('tampered notes')
            result = subprocess.run(publish_command, cwd=root, env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Artifact checksum does not match build job output', result.stderr)
            self.assertFalse((root / 'public').exists())

            (artifact / changelog).write_text(changelog)
            subprocess.run(publish_command, cwd=root, env=env, check=True)
            public = root / 'public'
            self.assertEqual({path.name for path in public.iterdir()}, {archive, chart, sbom, 'checksums.txt', 'SHA256SUMS'})
            result = subprocess.run(['sha256sum', '--check', 'SHA256SUMS'], cwd=public, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(set(result.stdout.splitlines()), {f'{name}: OK' for name in (archive, chart, sbom)})

    def test_manifest_omits_public_checksums_for_notes_only(self):
        step = next(step for step in self.steps if step.get('id') == 'manifest')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'dist').mkdir()
            (root / 'dist/CHANGELOG.md').write_text('Release notes')
            subprocess.run(['bash', '-e', '-c', step['run']], cwd=root, check=True,
                           env={'PATH': os.environ['PATH'], 'GITHUB_OUTPUT': str(root / 'output')})
            staged = root / 'release-assets'
            manifest = json.loads((staged / 'manifest.json').read_text())
            self.assertEqual(manifest, {'CHANGELOG.md': hashlib.sha256(b'Release notes').hexdigest()})
            self.assertFalse((staged / 'SHA256SUMS').exists())

    def test_manifest_includes_goreleaser_sbom_outputs(self):
        step = next(step for step in self.steps if step.get('id') == 'manifest')
        sboms = {'widget_2.0.0_linux_amd64.tar.gz.sbom.json': b'{"bomFormat":"CycloneDX"}',
                 'widget-inventory.json': b'{"spdxVersion":"SPDX-2.3"}'}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dist = root / 'dist'
            dist.mkdir()
            for name, data in sboms.items():
                (dist / name).write_bytes(data)
            (dist / 'metadata.json').write_text('{"version":"2.0.0"}')
            (dist / 'unlisted.sbom.json').write_text('{}')
            artifacts = [{'name': name, 'path': f'dist/{name}', 'type': 'SBOM'} for name in sboms]
            artifacts.append({'name': 'metadata.json', 'path': 'dist/metadata.json', 'type': 'Metadata'})
            (dist / 'artifacts.json').write_text(json.dumps(artifacts))
            output = root / 'output'
            subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', step['run']], cwd=root, check=True,
                           env={'PATH': os.environ['PATH'], 'GITHUB_OUTPUT': str(output), 'BINARIES': 'true'})
            staged = root / 'release-assets'
            manifest = json.loads((staged / 'manifest.json').read_text())
            self.assertEqual(set(manifest), {*sboms, 'SHA256SUMS'})
            checksums = (staged / 'SHA256SUMS').read_text().splitlines()
            for name, data in sboms.items():
                digest = hashlib.sha256(data).hexdigest()
                self.assertEqual((staged / name).read_bytes(), data)
                self.assertEqual(manifest[name], digest)
                self.assertIn(f'{digest}  {name}', checksums)
        self.assertEqual(step.get('env', {}).get('BINARIES'), '${{ inputs.binaries }}')

    def test_manifest_rejects_sbom_output_outside_dist(self):
        step = next(step for step in self.steps if step.get('id') == 'manifest')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dist = root / 'dist'
            dist.mkdir()
            (root / 'inventory.json').write_text('{}')
            (dist / 'inventory.json').symlink_to('../inventory.json')
            (dist / 'artifacts.json').write_text(
                '[{"name":"inventory.json","path":"dist/inventory.json","type":"SBOM"}]')
            env = {'PATH': os.environ['PATH'], 'GITHUB_OUTPUT': str(root / 'output'), 'BINARIES': 'true'}
            result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', step['run']], cwd=root, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn('SBOM is outside dist', result.stdout)
            self.assertFalse((root / 'release-assets/inventory.json').exists())


if __name__ == '__main__':
    unittest.main()
