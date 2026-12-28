"""Exercise the workflow's actual decision script without a runner or network."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = json.loads(subprocess.check_output(
    ['ruby', '-rjson', '-ryaml', '-e',
     'puts JSON.generate(YAML.load_file(ARGV[0]))',
     str(ROOT / '.github/workflows/go-ci.yml')], text=True))
STEPS = WORKFLOW['jobs']['test']['steps']
SELECTOR = next(s for s in STEPS if s.get('id') == 'execution')['run']
SHA = 'a' * 40
CONTRACT = {
    'image': 'ghcr.io/example/test@sha256:' + 'b' * 64,
    'config_id': 'sha256:' + 'c' * 64,
    'platform': 'linux/amd64',
    'command': '/usr/local/bin/test-contract',
    'signing_identity': 'https://github.com/example/repo/.github/workflows/image.yml@refs/heads/main',
}


class TestContractSelection(unittest.TestCase):
    def select(self, contract='', reuse='', **overrides):
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / 'output'
            env = dict(os.environ, CONTRACT=contract, REUSE_SHA=reuse,
                       CANDIDATE_SHA=SHA, CROSS_PLATFORM='false', MODULE_PATH='.',
                       COVERAGE='true', GITHUB_OUTPUT=str(output))
            env.update(overrides)
            result = subprocess.run(['bash', '-c', SELECTOR], env=env,
                                    text=True, capture_output=True, check=False)
            return result.returncode, output.read_text() if output.exists() else ''

    def test_existing_callers_keep_host_tests(self):
        self.assertEqual(self.select(), (0, 'mode=host\n'))

    def test_container_runs_by_default(self):
        self.assertEqual(self.select(json.dumps(CONTRACT)), (0, 'mode=container\n'))

    def test_only_exact_candidate_authorizes_reuse(self):
        self.assertEqual(self.select(json.dumps(CONTRACT), SHA), (0, 'mode=reuse\n'))
        for wrong in ['b' * 40, 'HEAD', 'a' * 39, SHA + '\n', '']:
            with self.subTest(wrong=wrong):
                self.assertEqual(self.select(json.dumps(CONTRACT), wrong),
                                 (0, 'mode=container\n'))

    def test_no_contract_cannot_skip_host_tests(self):
        status, output = self.select(reuse=SHA)
        self.assertNotEqual(status, 0)
        self.assertNotIn('mode=reuse', output)

    def test_invalid_contracts_never_authorize_reuse(self):
        invalid = ['{}', 'null', '[]', '{', json.dumps(CONTRACT) + '\n{}']
        for key, value in [('image', 'example:latest'), ('config_id', 'sha256:bad'),
                           ('platform', 'linux/arm64'), ('command', 'echo pass'),
                           ('command', '/bin/test;echo_pass'), ('signing_identity', ''),
                           ('extra', 'unreviewed')]:
            invalid.append(json.dumps(dict(CONTRACT, **{key: value})))
        for contract in invalid:
            with self.subTest(contract=contract):
                status, output = self.select(contract, SHA)
                self.assertNotEqual(status, 0)
                self.assertNotIn('mode=reuse', output)

    def test_unsupported_scopes_fail_closed(self):
        for override in [{'CROSS_PLATFORM': 'true'}, {'MODULE_PATH': 'submodule'},
                         {'COVERAGE': 'false'}]:
            with self.subTest(override=override):
                status, output = self.select(json.dumps(CONTRACT), SHA, **override)
                self.assertNotEqual(status, 0)
                self.assertNotIn('mode=reuse', output)

    def test_no_checkout_or_install_before_reuse_decision(self):
        self.assertEqual(STEPS[0]['id'], 'execution')
        for step in STEPS:
            if 'uses' in step:
                self.assertIn('steps.execution.outputs.mode', step['if'])
                self.assertNotEqual(step['if'], "steps.execution.outputs.mode == 'reuse'")

    def test_container_runs_candidate_head_and_original_check_survives(self):
        checkout = next(s for s in STEPS if 'actions/checkout@' in s.get('uses', ''))
        self.assertFalse(checkout['with']['persist-credentials'])
        self.assertIn('github.event.pull_request.head.sha', checkout['with']['ref'])
        self.assertEqual(WORKFLOW['jobs']['test']['name'], 'Test')
        self.assertEqual(WORKFLOW['jobs']['test']['permissions'], {'contents': 'read'})

    def test_run_command_preserves_observation_boundaries(self):
        script = next(s for s in STEPS if s.get('name') == 'Run signed offline test contract')['run']
        for required in ['cosign verify --certificate-identity',
                         '--certificate-oidc-issuer https://token.actions.githubusercontent.com',
                         '.config.digest == $config', '.[0].Id == $config',
                         '--pull never --network none --user 10001:10001',
                         'test -s coverage.out']:
            self.assertIn(required, script)
        self.assertLess(script.index('cosign verify'), script.index('imagetools inspect --raw'))
        self.assertLess(script.index('imagetools inspect --raw'), script.index('docker pull'))
        self.assertLess(script.index('docker image inspect'), script.index('docker run'))


class TestContainerBoundary(unittest.TestCase):
    # The registry's view of the pinned image: the exact manifest bytes, whose
    # sha256 is the digest the contract pins, naming the reviewed config.
    MANIFEST = json.dumps({
        'schemaVersion': 2,
        'mediaType': 'application/vnd.oci.image.manifest.v1+json',
        'config': {'mediaType': 'application/vnd.oci.image.config.v1+json',
                   'digest': CONTRACT['config_id'], 'size': 1234},
        'layers': [],
    }, separators=(',', ':'))

    @classmethod
    def manifest_digest(cls, manifest):
        return 'sha256:' + hashlib.sha256(manifest.encode()).hexdigest()

    def run_contract(self, signature_ok=True, manifest=None, pinned=None, inspect_id='config'):
        """Run the step against stubbed tools.

        manifest: bytes the registry returns (default: the reviewed manifest).
        pinned:   the digest the contract pins (default: the reviewed manifest's).
        inspect_id: what the local store reports as the image ID: 'config' for the
                  classic store, 'manifest' for the containerd store, or a literal.
        """
        manifest = self.MANIFEST if manifest is None else manifest
        pinned = pinned or self.manifest_digest(self.MANIFEST)
        contract = dict(CONTRACT, image='ghcr.io/example/test@' + pinned)
        local_id = {'config': CONTRACT['config_id'], 'manifest': pinned}.get(inspect_id, inspect_id)
        script = next(s for s in STEPS if s.get('name') == 'Run signed offline test contract')['run']
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            calls = root / 'calls'
            stub = root / 'stub'
            stub.write_text(r"""#!/usr/bin/env python3
import json, os, pathlib, sys
name = pathlib.Path(sys.argv[0]).name
with open(os.environ['CALLS'], 'a') as out:
    out.write(json.dumps([name] + sys.argv[1:]) + '\n')
if name == 'cosign' and os.environ['SIGNATURE_OK'] != 'true':
    sys.exit(1)
if name == 'docker' and sys.argv[1:5] == ['buildx', 'imagetools', 'inspect', '--raw']:
    sys.stdout.write(os.environ['MANIFEST'])
if name == 'docker' and sys.argv[1:3] == ['image', 'inspect']:
    print(json.dumps([{'Id': os.environ['INSPECT_ID'], 'Os': 'linux', 'Architecture': 'amd64'}]))
if name == 'docker' and sys.argv[1] == 'run':
    pathlib.Path('coverage.out').write_text('mode: atomic\n')
""")
            stub.chmod(0o755)
            for name in ['cosign', 'docker', 'sudo']:
                (root / name).symlink_to(stub)
            env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ['PATH'],
                       CONTRACT=json.dumps(contract), GITHUB_WORKSPACE=d,
                       CALLS=str(calls), SIGNATURE_OK=str(signature_ok).lower(),
                       MANIFEST=manifest, INSPECT_ID=local_id)
            result = subprocess.run(['bash', '-c', script], cwd=d, env=env,
                                    capture_output=True, text=True, check=False)
            return result.returncode, [json.loads(line) for line in calls.read_text().splitlines()]

    def assert_runs_offline_non_root(self, inspect_id, want_ref):
        status, calls = self.run_contract(inspect_id=inspect_id)
        self.assertEqual(status, 0)
        self.assertEqual([c[:2] for c in calls],
                         [['cosign', 'verify'], ['docker', 'buildx'], ['docker', 'pull'],
                          ['docker', 'image'], ['sudo', 'chown'], ['docker', 'run']])
        run = calls[-1]
        self.assertEqual(run[:11], ['docker', 'run', '--rm', '--pull', 'never', '--network', 'none',
                                    '--user', '10001:10001', '--env', 'HOME=/tmp'])
        self.assertEqual(run[-2:], [want_ref, CONTRACT['command']])

    def test_verified_image_executes_offline_non_root(self):
        # Classic image store: the local image ID is the config digest.
        self.assert_runs_offline_non_root('config', CONTRACT['config_id'])

    def test_containerd_store_runs_the_pinned_manifest(self):
        # containerd image store (Docker 29 default): the local image ID is the
        # manifest digest, and no image is addressable by the config digest.
        self.assert_runs_offline_non_root('manifest', self.manifest_digest(self.MANIFEST))

    def test_untrusted_signature_never_pulls_or_executes(self):
        status, calls = self.run_contract(signature_ok=False)
        self.assertNotEqual(status, 0)
        self.assertEqual([c[0] for c in calls], ['cosign'])

    def test_manifest_not_matching_the_pin_never_pulls(self):
        # A registry answer whose bytes do not hash to the pinned digest cannot
        # vouch for the config it names.
        tampered = self.MANIFEST.replace('"size":1234', '"size":1235')
        status, calls = self.run_contract(manifest=tampered)
        self.assertNotEqual(status, 0)
        self.assertFalse(any(c[:2] in (['docker', 'pull'], ['docker', 'run']) for c in calls))

    def test_wrong_image_config_never_executes(self):
        # The pinned manifest is genuine but names a config nobody reviewed.
        other = self.MANIFEST.replace(CONTRACT['config_id'], 'sha256:' + 'd' * 64)
        status, calls = self.run_contract(manifest=other, pinned=self.manifest_digest(other))
        self.assertNotEqual(status, 0)
        self.assertFalse(any(c[:2] in (['docker', 'pull'], ['docker', 'run']) for c in calls))

    def test_index_manifest_never_executes(self):
        # A multi-platform index has no single config; it must not be accepted.
        index = json.dumps({'schemaVersion': 2, 'manifests': [], 'config': {'digest': CONTRACT['config_id']}})
        status, calls = self.run_contract(manifest=index, pinned=self.manifest_digest(index))
        self.assertNotEqual(status, 0)
        self.assertFalse(any(c[:2] == ['docker', 'run'] for c in calls))

    def test_unbound_local_image_never_executes(self):
        # The local store holds something that is neither the reviewed config
        # nor the pinned manifest.
        status, calls = self.run_contract(inspect_id='sha256:' + 'e' * 64)
        self.assertNotEqual(status, 0)
        self.assertFalse(any(c[:2] == ['docker', 'run'] for c in calls))

    def test_host_test_timeout_is_validated_and_bounds_the_job(self):
        # YAML 1.1 reads the bare key `on` as boolean true; JSON then spells it "true".
        inputs = (WORKFLOW.get('on') or WORKFLOW['true'])['workflow_call']['inputs']
        self.assertEqual(inputs['test-timeout']['default'], '10m')
        self.assertEqual(inputs['test-job-timeout-minutes']['default'], 20)
        self.assertEqual(WORKFLOW['jobs']['test']['timeout-minutes'],
                         '${{ inputs.test-job-timeout-minutes }}')
        step = next(s for s in STEPS if s.get('name') == 'Test (race + coverage)')
        self.assertEqual(step['env']['TEST_TIMEOUT'], '${{ inputs.test-timeout }}')
        self.assertNotIn('inputs.test-timeout', step['run'])
        self.assertLess(step['run'].index('=~'), step['run'].index('go test'))
        self.assertIn('-timeout "$TEST_TIMEOUT"', step['run'])


class TestOneRaceRun(unittest.TestCase):
    """coverage-single-run: every test once, floors read from that run."""

    CONFIG = 'policy:\n  domains:\n    - match: [./cmd/...]\n    - match: [./a/..., ./cmd/...]\n'
    STEP = next(s for s in STEPS if s.get('name') == 'Test and coverage (one race run)')

    def run_step(self, config=CONFIG, timeout='30m', failing='none'):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            if config is not None:
                (root / '.coverctl.yaml').write_text(config)
            for tool in ('go', 'coverctl'):
                (root / 'bin').mkdir(exist_ok=True)
                fake = root / 'bin' / tool
                fake.write_text('#!/bin/sh\necho "%s $*" >> calls\ncase "%s $*" in "$FAILING"*) exit 1;; esac\n' % (tool, tool))
                fake.chmod(0o755)
            env = {'PATH': f"{root / 'bin'}:/usr/bin:/bin", 'TEST_TIMEOUT': timeout, 'FAILING': failing,
                   'COVERCTL_VERSION': self.STEP['env']['COVERCTL_VERSION']}
            result = subprocess.run(['bash', '-c', self.STEP['run']], cwd=d, env=env,
                                    text=True, capture_output=True, check=False)
            calls = root / 'calls'
            return result.returncode, calls.read_text().splitlines() if calls.exists() else []

    def test_is_off_by_default_and_leaves_the_two_runs_alone(self):
        inputs = (WORKFLOW.get('on') or WORKFLOW['true'])['workflow_call']['inputs']
        self.assertIs(inputs['coverage-single-run']['default'], False)
        # Most callers use this file at main: with the switch off, the commands
        # stay byte for byte what they were before it existed.
        for name, digest in (('Test (race + coverage)', '5aaa7ad110f93e2dea58f82fb8a914632a8922e2a7d71c3c040667d45b1f3adf'), ('Coverage gate', '6eb8064b0a635e99762b8626da71339ec5d2d3093d0bc55cf8eeae3a3c50f507')):
            run = next(s for s in STEPS if s.get('name') == name)['run']
            self.assertEqual(hashlib.sha256(run.encode()).hexdigest(), digest, name)

    def test_exactly_one_way_runs(self):
        old = [next(s for s in STEPS if s.get('name') == n)['if'] for n in ('Test (race + coverage)', 'Coverage gate')]

        def holds(condition, mode, coverage, single, system):
            for name, value in (('steps.execution.outputs.mode', mode), ('inputs.coverage-single-run', single),
                                ('inputs.coverage', coverage), ('runner.os', system)):
                condition = condition.replace(name, repr(value))
            return eval(condition.replace('&&', ' and ').replace('||', ' or ').replace('!(', 'not (')
                        .replace('!True', 'not True').replace('!False', 'not False'), {})

        for mode in ('host', 'container', 'reuse'):
            for coverage in (True, False):
                for single in (True, False):
                    for system in ('Linux', 'macOS', 'Windows'):
                        with self.subTest(mode=mode, coverage=coverage, single=single, system=system):
                            args = (mode, coverage, single, system)
                            one = mode == 'host' and coverage and single and system == 'Linux'
                            self.assertEqual(holds(self.STEP['if'], *args), one)
                            self.assertEqual(holds(old[0], *args), mode == 'host' and not one)
                            self.assertEqual(holds(old[1], *args),
                                             mode == 'host' and coverage and system == 'Linux' and not one)

    def test_tests_run_once_with_a_pinned_coverctl(self):
        self.assertRegex(self.STEP['env']['COVERCTL_VERSION'], r'^v\d+\.\d+\.\d+$')
        self.assertEqual(self.run_step(), (0, [
            'go install go.klarlabs.de/coverctl@' + self.STEP['env']['COVERCTL_VERSION'],
            'coverctl check --validate',
            'go test -count=1 -race -timeout 30m -covermode=atomic -coverpkg=./cmd/...,./a/... -coverprofile=coverage.out ./...',
            'coverctl check --from-profile --profile=coverage.out',
        ]))

    def test_every_failure_turns_the_step_red(self):
        for failing in ('go install', 'coverctl check --validate', 'go test', 'coverctl check --from-profile'):
            with self.subTest(failing=failing):
                status, calls = self.run_step(failing=failing)
                self.assertNotEqual(status, 0)
                self.assertTrue(calls[-1].startswith(failing))

    def test_unusable_input_stops_before_the_tests(self):
        for case in ({'config': None}, {'config': 'policy: {}\n'}, {'config': 'policy:\n  domains: []\n'},
                     {'config': 'policy:\n  domains:\n    - match: ["./a b"]\n'}, {'timeout': '30m; true'}):
            with self.subTest(case=case):
                status, calls = self.run_step(**case)
                self.assertNotEqual(status, 0)
                self.assertEqual(calls, [])


if __name__ == '__main__':
    unittest.main()
