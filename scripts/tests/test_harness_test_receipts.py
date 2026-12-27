"""Real Task/Rust/Git execution: one test run yields one verifiable receipt."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest import mock

import test_contribution_preflight as fixtures

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
from local_traceability import automation, pilot


class HarnessReceiptTests(unittest.TestCase):
    git = fixtures.PreflightTests.git
    run_preflight = fixtures.PreflightTests.run_preflight
    report = fixtures.PreflightTests.report

    def setUp(self):
        fixtures.PreflightTests.setUp(self)
        self.root = self.root.resolve()
        self.repo = self.repo.resolve()
        env_patch = mock.patch.dict(os.environ, self.env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.git('remote', 'add', 'origin', 'https://github.com/fixture/project.git')
        source = self.repo / 'tiny.rs'
        source.write_text('#[test] fn positive() { assert_eq!(2 + 2, 4); }\n#[test] fn negative() { assert!(false); }\n')
        binary = self.repo / '.git' / 'tiny-tests'
        subprocess.run([shutil.which('rustc'), '--test', str(source), '-o', str(binary)], check=True, capture_output=True)
        (self.repo / 'invoke.py').write_text('''import pathlib,subprocess,sys
p=pathlib.Path('.git/test-invocations')
p.write_text(str(int(p.read_text())+1) if p.exists() else '1')
sys.exit(subprocess.run(['.git/tiny-tests',*sys.argv[1:]]).returncode)
''')
        path = self.repo / 'Taskfile.yml'
        path.write_text(path.read_text().replace('python3 fixture.py test {{.TEST_FILTER}} {{.SUBTASK_BINARY_ARGS}}', 'python3 invoke.py {{.TEST_FILTER}}'))
        self.git('add', 'tiny.rs', 'invoke.py', 'Taskfile.yml')
        self.git('commit', '-qm', 'real Rust tests')

    def receipt(self, report_path, report):
        step = next(s for s in report['steps'] if s['command'][1] == 'test')
        info = step['test_receipt']
        path = report_path.parent / info['path']
        payload = json.loads(path.read_text())
        self.assertEqual(payload['receipt_digest'], info['digest'])
        self.assertEqual(payload['command_digest'], pilot.digest(step['command']))
        self.assertEqual(payload['log_digest'], step['sha256'])
        return path, payload

    def test_preflight_records_its_single_actual_test_execution(self):
        result = self.run_preflight('--test-filter', 'positive')
        self.assertEqual(result.returncode, 0, result.stderr)
        path, report = self.report(result)
        receipt, payload = self.receipt(path, report)
        self.assertEqual((self.repo / '.git/test-invocations').read_text(), '1')
        self.assertEqual(payload['status'], 'passed')
        self.assertEqual(payload['scope'], 'focused')
        self.assertTrue(payload['commit_clean'])
        self.assertEqual(payload['tests_passed'], 1)
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.run_preflight('--verify', str(path)).returncode, 0)
        self.assertEqual((self.repo / '.git/test-invocations').read_text(), '1')

    def test_failure_and_zero_tests_still_have_nonpassing_receipts(self):
        for test_filter, expected in [('negative', 'failed'), ('no-such-test', 'unknown')]:
            with self.subTest(test_filter=test_filter):
                result = self.run_preflight('--test-filter', test_filter)
                self.assertNotEqual(result.returncode, 0)
                path, report = self.report(result)
                _, payload = self.receipt(path, report)
                self.assertEqual(payload['status'], expected)
                self.assertEqual(payload['tests_passed'], 0)

    def test_each_scope_has_its_own_receipt_without_duplicate_runs(self):
        result = self.run_preflight('--test-filter', 'positive', '--test-filter', 'positive')
        path, report = self.report(result)
        self.assertEqual(result.returncode, 0, result.stderr)
        steps = [x for x in report['steps'] if x['command'][1] == 'test']
        self.assertEqual(len({x['test_receipt']['path'] for x in steps}), 2)
        self.assertEqual((self.repo / '.git/test-invocations').read_text(), '2')

    def test_mutated_receipt_or_copied_receipt_for_other_command_refuses_verify(self):
        result = self.run_preflight('--test-filter', 'positive')
        path, report = self.report(result)
        receipt, payload = self.receipt(path, report)
        payload['command_digest'] = 'f' * 64
        payload['receipt_digest'] = pilot.digest({k: v for k, v in payload.items() if k != 'receipt_digest'})
        receipt.write_text(json.dumps(payload))
        report['steps'][-1]['test_receipt']['digest'] = payload['receipt_digest']
        path.write_text(json.dumps(report))
        self.assertNotEqual(self.run_preflight('--verify', str(path)).returncode, 0)
        self.assertEqual((self.repo / '.git/test-invocations').read_text(), '1')

    def test_collector_discovers_preflight_receipts_without_extra_configuration(self):
        result = self.run_preflight('--test-filter', 'positive')
        path, report = self.report(result)
        receipt, _ = self.receipt(path, report)
        found = automation.preflight_receipts(self.repo, [self.root / 'excluded'])
        self.assertIn(receipt, found)
        ledger = self.root / 'collected.sqlite'
        cfg = {'exclude_roots': [str(self.root / 'excluded')]}
        project = {'id': 'fixture', 'path': str(self.repo), 'receipt_roots': []}
        current, gaps = {}, []
        automation.reconcile_receipts(project, cfg, ledger, {}, current, gaps)
        self.assertFalse(gaps)
        self.assertEqual(current[str(receipt)]['digest'], json.loads(receipt.read_text())['receipt_digest'])
        self.assertEqual(pilot.report(ledger)['prs'], [])

    def test_derived_scan_rejects_symlink_before_following(self):
        root = self.repo / '.git/contribution-preflight'
        root.mkdir()
        (root / 'run-bad').symlink_to(self.root / 'excluded', target_is_directory=True)
        with self.assertRaises(pilot.Refusal):
            automation.preflight_receipts(self.repo, [self.root / 'excluded'])

    def test_unexecuted_tests_do_not_receive_receipts(self):
        result = self.run_preflight('--test-filter', 'positive', mode='fail')
        path, report = self.report(result)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any('test_receipt' in step for step in report['steps']))
        self.assertFalse((self.repo / '.git/test-invocations').exists())
        self.assertEqual(automation.preflight_receipts(self.repo, [self.root / 'excluded']), [])

    def test_unfiltered_attempt_is_labeled_full_even_when_it_fails(self):
        result = self.run_preflight()
        path, report = self.report(result)
        _, payload = self.receipt(path, report)
        self.assertEqual(payload['scope'], 'full')
        self.assertEqual(payload['status'], 'failed')

    def loaded_helper(self):
        spec = importlib.util.spec_from_file_location('receipt_preflight_fixture', fixtures.SCRIPT)
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        return helper

    def test_receipt_swapped_after_verification_cannot_supply_other_bindings(self):
        result = self.run_preflight('--test-filter', 'positive')
        path, report = self.report(result)
        receipt, payload = self.receipt(path, report)
        helper = self.loaded_helper()
        trace = helper.trace_pilot()
        original = trace.verify_test
        def swap(*args, **kwargs):
            verified = original(*args, **kwargs)
            payload['status'] = 'failed'
            receipt.write_text(json.dumps(payload))
            return verified
        with mock.patch.object(helper, 'trace_pilot', return_value=trace), mock.patch.object(trace, 'verify_test', side_effect=swap):
            with self.assertRaises(ValueError):
                helper.verify(path, self.repo, fixtures.TASK, ['positive'])

    def test_receipt_task_digest_must_match_preflight_prerequisite(self):
        result = self.run_preflight('--test-filter', 'positive')
        path, report = self.report(result)
        receipt, payload = self.receipt(path, report)
        payload['executable_digest'] = 'f' * 64
        payload['receipt_digest'] = pilot.digest({k: v for k, v in payload.items() if k != 'receipt_digest'})
        receipt.write_text(json.dumps(payload))
        report['steps'][-1]['test_receipt']['digest'] = payload['receipt_digest']
        path.write_text(json.dumps(report))
        self.assertNotEqual(self.run_preflight('--verify', str(path)).returncode, 0)

    def test_owner_global_ignore_policy_is_preserved_in_capture_and_collection(self):
        ignore = self.root / 'ignore'
        ignore.write_text('generated.cache\n')
        config = self.root / 'global-git-config'
        config.write_text('[core]\nexcludesFile = ' + str(ignore) + '\n')
        self.env['GIT_CONFIG_GLOBAL'] = str(config)
        (self.repo / 'generated.cache').write_text('before')
        invoke = self.repo / 'invoke.py'
        invoke.write_text(invoke.read_text().replace("sys.exit(subprocess.run", "pathlib.Path('generated.cache').write_text('after')\nsys.exit(subprocess.run"))
        self.git('add', 'invoke.py')
        self.git('commit', '-qm', 'ignored generated file')
        with mock.patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(config)}):
            result = self.run_preflight('--test-filter', 'positive')
            self.assertEqual(result.returncode, 0, result.stderr)
            path, report = self.report(result)
            receipt, payload = self.receipt(path, report)
            self.assertEqual(payload['status'], 'passed')
            self.assertTrue(payload['commit_clean'])
            self.assertEqual(self.run_preflight('--verify', str(path)).returncode, 0)
            pilot.import_preflight(self.root / 'preflight-import.sqlite', path, self.repo, Path(fixtures.TASK))
            current, gaps = {}, []
            automation.reconcile_receipts({'id': 'fixture', 'path': str(self.repo), 'receipt_roots': []},
                {'exclude_roots': [str(self.root / 'excluded')]}, self.root / 'collected.sqlite', {}, current, gaps)
            self.assertFalse(gaps)
            self.assertIn(str(receipt), current)

    def test_effective_worktree_redirect_is_refused_before_file_enumeration(self):
        excluded = self.root / 'excluded'
        excluded.mkdir()
        self.git('config', 'core.worktree', str(excluded))
        helper = pilot.preflight_module('effective_config')
        original = helper.git
        calls = []
        def read(repo, *args):
            calls.append(args[0])
            return original(repo, *args)
        helper.git = read
        with mock.patch.object(pilot, 'preflight_module', return_value=helper):
            with self.assertRaises((pilot.Refusal, ValueError)):
                pilot.verification_context(self.repo, 'effective_config')
        self.assertNotIn('ls-files', calls)

    def test_unused_inert_policy_does_not_block_ignored_symlink(self):
        ignore = self.root / 'ignore'
        ignore.write_text('ignored-link\n')
        config = self.root / 'global-git-config'
        config.write_text('[core]\nexcludesFile = ' + str(ignore) + '\n')
        self.env['GIT_CONFIG_GLOBAL'] = str(config)
        outside = self.root / 'outside'
        outside.write_text('synthetic outside file')
        (self.repo / 'ignored-link').symlink_to(outside)
        with mock.patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(config)}):
            result = self.run_preflight('--test-filter', 'positive')
            self.assertEqual(result.returncode, 0, result.stderr)
            path, report = self.report(result)
            receipt, _ = self.receipt(path, report)
            current, gaps = {}, []
            automation.reconcile_receipts({'id': 'fixture', 'path': str(self.repo), 'receipt_roots': []},
                {'exclude_roots': [str(self.root / 'excluded')]}, self.root / 'collected.sqlite', {}, current, gaps)
            self.assertFalse(gaps)
            self.assertIn(str(receipt), current)

    def test_malformed_policy_is_a_receipt_gap_not_an_abort(self):
        result = self.run_preflight('--test-filter', 'positive')
        path, report = self.report(result)
        receipt, payload = self.receipt(path, report)
        payload['snapshot_policy'] = []
        receipt.write_text(json.dumps(payload))
        gaps = []
        automation.reconcile_receipts({'id': 'fixture', 'path': str(self.repo), 'receipt_roots': []},
            {'exclude_roots': [str(self.root / 'excluded')]}, self.root / 'collected.sqlite', {}, {}, gaps)
        self.assertTrue(gaps)

    def test_preflight_discovery_preserves_gitdir_trailing_space(self):
        admin = self.root / 'admin '
        (self.repo / '.git').rename(admin)
        (self.repo / '.git').write_text('gitdir: ' + str(admin) + '\n')
        directory = admin / 'contribution-preflight/run-valid'
        directory.mkdir(parents=True)
        target = directory / 'test-03'
        pilot.record_test(self.root / 'recorded.sqlite', self.repo, target, [str(admin / 'tiny-tests'), 'positive'])
        self.assertIn(target / 'receipt.json', automation.preflight_receipts(self.repo, [self.root / 'excluded']))
