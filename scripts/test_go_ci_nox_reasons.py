"""Run the workflow's actual reason check over made-up scan results."""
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
STEPS = WORKFLOW['jobs']['security']['steps']
NAME = 'Gate on findings without a recorded reason'


def step():
    return next(s for s in STEPS if s.get('name') == NAME)


def finding(status=None, fingerprint='f1', path='a.py', line=3, rule='SEC-001', **more):
    f = {'RuleID': rule, 'Severity': 'low', 'Fingerprint': fingerprint,
         'Location': {'FilePath': path, 'StartLine': line}}
    if status is not None:
        f['Status'] = status
    f.update(more)
    return f


def entry(fingerprint='f1', reason=None):
    e = {'fingerprint': fingerprint, 'rule_id': 'SEC-001'}
    if reason is not None:
        e['reason'] = reason
    return e


class TestRequireReasons(unittest.TestCase):
    def check(self, findings, files=None, baseline=None, require='true', workdir='.', raw=None):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / workdir).mkdir(parents=True, exist_ok=True)
            for name, body in (files or {}).items():
                path = root / workdir / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body)
            if baseline is not None:
                path = root / workdir / '.nox/baseline.json'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({'entries': baseline}))
            if findings is not None or raw is not None:
                (root / 'nox-results').mkdir()
                (root / 'nox-results/findings.json').write_text(
                    raw if raw is not None else json.dumps({'findings': findings}))
            env = dict(os.environ, REQUIRE_REASONS=require, WORKDIR=workdir)
            result = subprocess.run(['bash', '-c', step()['run']], cwd=d, env=env,
                                    text=True, capture_output=True, check=False)
            return result.returncode, result.stdout + result.stderr

    def passes(self, *args, **kwargs):
        status, out = self.check(*args, **kwargs)
        self.assertEqual(status, 0, out)
        return out

    def fails(self, *args, **kwargs):
        status, out = self.check(*args, **kwargs)
        self.assertNotEqual(status, 0, out)
        return out

    def test_off_by_default_and_changes_nothing(self):
        # YAML 1.1 reads the key `on` as true.
        spec = (WORKFLOW.get('true') or WORKFLOW['on'])['workflow_call']['inputs']
        self.assertEqual(spec['nox-require-reasons']['type'], 'boolean')
        self.assertIs(spec['nox-require-reasons']['default'], False)
        self.passes([finding()], require='false')
        self.passes(None, require='false')

    def test_a_wrong_value_fails(self):
        for wrong in ['', 'yes', 'TRUE', '1', 'false ', 'on']:
            with self.subTest(wrong=wrong):
                self.fails([], require=wrong)

    def test_runs_when_an_earlier_gate_failed(self):
        self.assertEqual(step()['if'], 'always()')
        self.assertEqual(step()['env']['REQUIRE_REASONS'], '${{ inputs.nox-require-reasons }}')

    def test_no_findings_pass(self):
        self.passes([])

    def test_results_that_cannot_be_read_fail(self):
        self.fails(None)
        for raw in ['', 'nonsense', '{}', '{"findings": null}']:
            with self.subTest(raw=raw):
                self.fails([], raw=raw)

    def test_a_live_finding_fails_at_any_severity(self):
        for status in [None, '', 'new', 'vex_under_investigation', 'something-new']:
            with self.subTest(status=status):
                self.assertIn('SEC-001 a.py:3', self.fails([finding(status)]))

    def test_a_baseline_entry_needs_its_reason(self):
        found = [finding('baselined')]
        self.passes(found, baseline=[entry(reason='made up: a fixture value')])
        for baseline in [[entry()], [entry(reason='  ')], [entry('other', 'x')], [], None]:
            with self.subTest(baseline=baseline):
                self.fails(found, baseline=baseline)

    def test_an_expired_reason_does_not_cover_a_live_entry(self):
        old = dict(entry(reason='made up'), expires_at='2020-01-01T00:00:00Z')
        self.fails([finding('baselined')], baseline=[old, entry()])

    def test_a_baseline_entry_under_a_retired_fingerprint_counts(self):
        self.passes([finding('baselined', AliasFingerprints=['old'])], baseline=[entry('old', 'made up')])

    def test_the_baseline_path_of_the_nox_configuration(self):
        files = {'.nox.yaml': 'policy:\n  baseline_path: sec/base.json\n',
                 'sec/base.json': json.dumps({'entries': [entry(reason='made up')]})}
        self.passes([finding('baselined')], files=files)
        self.fails([finding('baselined')], files=files | {'sec/base.json': json.dumps({'entries': [entry()]})})

    def test_a_directive_needs_its_reason(self):
        found = [finding('suppressed')]
        for body in ['a\nb\nkey  # nox:ignore SEC-001 -- made up\n',
                     'a\n# nox:ignore SEC-001 -- made up\nkey\n',
                     'a\n// nox:disable SEC-009,SEC-001 -- made up\nkey\n',
                     '# nox:ignore SEC-001 -- made up\n# nox:ignore SEC-002 -- other\nkey\n',
                     'a\nb\nkey  /* nox:ignore SEC-001 -- made up */\n']:
            with self.subTest(body=body):
                self.passes(found, files={'a.py': body})
        for body in ['a\nb\nkey  # nox:ignore SEC-001\n',
                     'a\n# nox:ignore SEC-001 --\nkey\n',
                     'a\nb\nkey  # nox:ignore SEC-001 -- expires:2030-01-01\n',
                     'a\nb\nkey  <!-- nox:ignore SEC-001 -->\n',
                     'a\nb\nkey  # nox:ignore SEC-002 -- another rule\n',
                     '# nox:ignore SEC-001 -- far away\nother code\nkey\n',
                     'a\nb\nkey\n']:
            with self.subTest(body=body):
                self.fails(found, files={'a.py': body})
        self.fails(found)

    def test_a_vex_waiver_needs_a_justification(self):
        config = {'.nox.yaml': 'policy:\n  vex_path: vex.json\n'}
        doc = lambda *s: json.dumps({'statements': list(s)})
        said = {'status': 'not_affected', 'justification': 'vulnerable_code_not_present'}
        bare = {'status': 'not_affected'}
        found = [finding('vex_not_affected')]
        self.passes(found, files=config | {'vex.json': doc(said, {'status': 'under_investigation'})})
        self.fails(found, files=config | {'vex.json': doc(said, bare)})
        self.fails(found, files=config)
        self.fails(found)

    def test_a_module_below_the_root(self):
        self.passes([finding('suppressed', line=1)], files={'a.py': 'k  # nox:ignore SEC-001 -- made up\n'},
                    workdir='apps/api')


if __name__ == '__main__':
    unittest.main()
