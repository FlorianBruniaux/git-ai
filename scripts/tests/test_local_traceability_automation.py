"""Automation regressions over disposable Git/SQLite fixtures, never live accounts."""
import json
from pathlib import Path
import sys
import unittest
import shutil
import subprocess
from unittest import mock

import test_local_traceability as fixtures

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
from local_traceability import automation as auto


class AutomationTests(unittest.TestCase):
    git = fixtures.PilotTests.git
    note = fixtures.PilotTests.note
    def setUp(self):
        fixtures.PilotTests.setUp(self)
        self.root = self.root.resolve()
        self.repo = self.repo.resolve()
        self.source = self.source.resolve()
        self.ledger = self.ledger.resolve()
        self.state = self.root / 'state'
        self.receipts = self.root / 'receipts'
        self.receipts.mkdir()
        self.config_path = self.root / 'config.json'
        self.config = {'version': 1, 'state_dir': str(self.state),
                       'source_db': str(self.source), 'source_id': 'fixture-profile',
                       'days': 30, 'interval_seconds': 300, 'github_cli': '/usr/bin/false',
                       'exclude_roots': [str(self.root / 'excluded')],
                       'github_repositories': ['fixture/project'],
                       'projects': [{'id': 'fixture', 'path': str(self.repo),
                                     'remotes': ['https://github.com/fixture/project'],
                                     'receipt_roots': [str(self.receipts)]}]}
        self.save_config()

    def save_config(self):
        self.config_path.write_text(json.dumps(self.config))
        self.config_path.chmod(0o600)

    def response(self, endpoint):
        if endpoint.startswith('pulls?'):
            return [{'number': 7}]
        if endpoint == 'pulls/7':
            return {'number': 7, 'state': 'open', 'merged': False, 'commits': 1,
                    'base': {'sha': self.head, 'repo': {'html_url': 'https://github.com/fixture/project'}},
                    'head': {'sha': self.head}}
        if endpoint.startswith('pulls/7/commits?'):
            return [{'sha': self.head}]
        if '/check-runs?' in endpoint:
            return {'total_count': 1, 'check_runs': [{'id': 42, 'name': 'Rust tests',
                    'status': 'completed', 'conclusion': 'success', 'head_sha': self.head}]}
        raise AssertionError(endpoint)

    def cycle(self, response=None):
        with mock.patch.object(auto, 'github_api', side_effect=lambda cli, repo, endpoint: (response or self.response)(endpoint)):
            return auto.run_once(self.config_path)

    def test_discovers_sessions_pr_checks_and_is_idempotent(self):
        # Fixture token timestamp is deliberately historical; use a fixed cutoff.
        with mock.patch.object(auto.time, 'time', return_value=1797336100):
            first = self.cycle()
            second = self.cycle()
        self.assertEqual(first['status'], 'complete')
        self.assertEqual(second['reports']['30']['tokens']['total'], 100)
        pr = second['reports']['30']['prs'][0]
        self.assertEqual(pr['linked_sessions'], 1)
        self.assertEqual(pr['checks'][0]['state'], 'success')
        self.assertEqual(pr['validation_state'], 'not_observed')
        self.assertEqual((self.state / 'latest.json').stat().st_mode & 0o777, 0o600)

    def test_empty_discovery_never_expands_to_entire_database(self):
        import sqlite3
        with sqlite3.connect(self.source) as conn:
            conn.execute('UPDATE tracked_files SET repo_url=?', ('https://github.com/excluded/project',))
        with mock.patch.object(auto.pilot, 'collect', side_effect=AssertionError('unscoped read')):
            result = self.cycle()
        self.assertEqual(result['discovery']['sessions'], 0)
        self.assertEqual(result['reports']['30']['sessions'], [])

    def test_mixed_repository_session_is_excluded(self):
        import sqlite3
        with sqlite3.connect(self.source) as conn:
            conn.execute('INSERT INTO tracked_files SELECT session_id,tool,external_session_id,NULL,?,0 FROM tracked_files', ('https://github.com/excluded/project',))
        with mock.patch.object(auto.time, 'time', return_value=1797336100):
            result = self.cycle()
        self.assertEqual(result['discovery']['sessions'], 0)
        self.assertEqual(result['discovery']['mixed_scope_sessions'], 1)
        self.assertEqual(result['status'], 'partial')

    def test_api_failure_does_not_refresh_a_previous_pr(self):
        with mock.patch.object(auto.time, 'time', return_value=1797336100):
            self.cycle()
        old = auto.pilot.report(self.state / 'ledger.sqlite', as_of=1797336100)['prs'][0]
        with mock.patch.object(auto.time, 'time', return_value=1797336200):
            result = self.cycle(lambda endpoint: (_ for _ in ()).throw(auto.pilot.Refusal('offline')))
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['reports']['30']['prs'][0]['observed_at'], old['observed_at'])
        self.assertTrue(result['gaps'])

    def test_scope_change_and_excluded_path_refuse_before_io(self):
        self.cycle()
        self.config['projects'][0]['remotes'] = ['https://github.com/fixture/other']
        self.save_config()
        with self.assertRaises(auto.pilot.Refusal):
            self.cycle()
        self.config['projects'][0]['path'] = str(self.root / 'excluded' / 'repo')
        self.save_config()
        with mock.patch.object(auto.pilot, 'git_read', side_effect=AssertionError('excluded read')):
            with self.assertRaises(auto.pilot.Refusal):
                self.cycle()

    def test_receipt_symlink_and_network_truncation_are_gaps(self):
        (self.receipts / 'receipt.json').symlink_to(self.root / 'excluded' / 'receipt.json')
        def response(endpoint):
            if endpoint.startswith('pulls?'):
                return [{'number': x + 1} for x in range(100)]
            return self.response(endpoint)
        result = self.cycle(response)
        self.assertEqual(result['status'], 'partial')
        self.assertTrue(result['gaps'])

    def test_lock_refuses_concurrent_collection(self):
        cfg = auto.load_config(self.config_path)
        with auto.cycle_lock(cfg):
            with self.assertRaises(auto.pilot.Refusal):
                self.cycle()

    def test_launchagent_is_explicit_scoped_and_has_no_shell(self):
        cfg = auto.load_config(self.config_path)
        p = auto.launchagent(cfg, self.config_path)
        self.assertEqual(p['StartInterval'], 300)
        self.assertIn('run', p['ProgramArguments'])
        self.assertNotIn('sh', p['ProgramArguments'])
        self.assertNotIn('WatchPaths', p)

    def test_receipt_commands_are_never_executed_by_collection(self):
        (self.receipts / 'receipt.json').write_text(json.dumps({'argv': ['/bin/touch', str(self.root / 'BAD')]}))
        result = self.cycle()
        self.assertEqual(result['status'], 'partial')
        self.assertFalse((self.root / 'BAD').exists())

    def test_remote_head_race_keeps_previous_observation(self):
        calls = 0
        def response(endpoint):
            nonlocal calls
            result = self.response(endpoint)
            if endpoint == 'pulls/7':
                calls += 1
                if calls % 2 == 0:
                    result['head']['sha'] = 'f' * 40
            return result
        result = self.cycle(response)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['reports']['30']['prs'], [])

    def test_discovers_and_reverifies_real_test_receipts(self):
        source = self.repo / '.git' / 'fixture.rs'
        source.write_text('#[test] fn positive() { assert_eq!(2 + 2, 4); }\n')
        binary = self.repo / '.git' / 'fixture-tests'
        subprocess.run([shutil.which('rustc'), '--test', str(source), '-o', str(binary)], check=True, capture_output=True)
        receipt_dir = self.receipts / 'fresh'
        auto.pilot.record_test(self.ledger, self.repo, receipt_dir, [str(binary)])
        with mock.patch.object(auto.time, 'time', return_value=1797336100):
            good = self.cycle()
        self.assertEqual(good['reports']['30']['prs'][0]['validation_state'], 'verified_at_import')
        (receipt_dir / 'test.log').write_text('tampered log')
        with mock.patch.object(auto.time, 'time', return_value=1797336200):
            bad = self.cycle()
        self.assertEqual(bad['status'], 'partial')
        self.assertEqual(bad['reports']['30']['prs'][0]['validation_state'], 'not_passed')
