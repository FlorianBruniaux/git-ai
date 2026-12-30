"""Kill real collector processes over owned Git/SQLite fixtures, then recover."""
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest import mock

import test_local_traceability_automation as fixtures

auto = fixtures.auto


class RecoveryTests(unittest.TestCase):
    git = fixtures.AutomationTests.git
    note = fixtures.AutomationTests.note
    save_config = fixtures.AutomationTests.save_config
    response = fixtures.AutomationTests.response
    cycle = fixtures.AutomationTests.cycle
    make_attempt = fixtures.AutomationTests.make_attempt
    setUp = fixtures.AutomationTests.setUp

    def interrupt(self, phase):
        ready = self.root / 'paused'
        script = '''
import json, sys, time
from pathlib import Path
from unittest import mock
sys.path.insert(0, sys.argv[1])
from local_traceability import automation as auto
ready, phase = Path(sys.argv[3]), sys.argv[4]
def pause(*args, **kwargs):
    ready.write_text('owned process paused')
    time.sleep(60)
    raise AssertionError('parent failed to interrupt')
original = auto.atomic_json
def publish(path, value):
    if path.name == 'latest.json':
        pause()
    return original(path, value)
target = 'discover' if phase == 'discovery' else 'atomic_json'
with mock.patch.object(auto, target, side_effect=pause if phase == 'discovery' else publish), \
     mock.patch.object(auto, 'github_api', side_effect=auto.pilot.Refusal('offline fixture')), \
     mock.patch.object(auto.time, 'time', return_value=1797336200):
    auto.run_once(Path(sys.argv[2]))
'''
        process = subprocess.Popen([sys.executable, '-B', '-c', script,
                                    str(Path(auto.__file__).resolve().parents[1]),
                                    str(self.config_path), str(ready), phase],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 30
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready.exists(), 'collector never reached interruption point')
            # The child has no running grandchildren at either interruption point.
            process.kill()
            stdout, stderr = process.communicate(timeout=10)
            self.assertLess(process.returncode, 0, (stdout, stderr))
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)

    def check_recovery(self, phase):
        self.make_attempt()
        with mock.patch.object(auto.time, 'time', return_value=1797336100):
            first = self.cycle()
        previous = (self.state / 'latest.json').read_bytes()
        self.interrupt(phase)
        self.assertEqual((self.state / 'latest.json').read_bytes(), previous)
        if phase == 'discovery':
            with auto.pilot.readonly(self.state / 'ledger.sqlite') as conn:
                payloads = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM facts WHERE kind='validation'")]
            self.assertTrue(payloads)
            self.assertTrue(all(p['status'] == 'invalidated' for p in payloads))
        with mock.patch.object(auto.time, 'time', return_value=1797336300):
            resumed = self.cycle()
            repeated = self.cycle()
        self.assertEqual(resumed['status'], 'complete')
        self.assertGreater(resumed['observed_at'], first['observed_at'])
        self.assertEqual(resumed['reports']['30']['tokens']['total'], 100)
        self.assertEqual(resumed['reports']['30']['tokens'], repeated['reports']['30']['tokens'])
        pr = resumed['reports']['30']['prs'][0]
        self.assertEqual(pr['linked_sessions'], 1)
        self.assertEqual(pr['validation_state'], 'verified_at_import')
        self.assertEqual(pr['checks'][0]['state'], 'success')

    def test_killed_after_invalidation_recovers_and_reverifies_receipts(self):
        self.check_recovery('discovery')

    def test_killed_before_report_publication_preserves_previous_report(self):
        self.check_recovery('publication')

    def test_offline_cycle_retains_old_checks_then_refreshes_on_recovery(self):
        with mock.patch.object(auto.time, 'time', return_value=1797336100):
            good = self.cycle()
        with mock.patch.object(auto.time, 'time', return_value=1797336200):
            offline = self.cycle(lambda endpoint: (_ for _ in ()).throw(auto.pilot.Refusal('offline')))
        self.assertEqual(offline['status'], 'partial')
        self.assertEqual(offline['reports']['30']['prs'][0]['observed_at'], good['reports']['30']['prs'][0]['observed_at'])
        with mock.patch.object(auto.time, 'time', return_value=1797336300):
            recovered = self.cycle()
        self.assertEqual(recovered['status'], 'complete')
        self.assertGreater(recovered['reports']['30']['prs'][0]['observed_at'], good['reports']['30']['prs'][0]['observed_at'])
        self.assertEqual(recovered['reports']['30']['tokens']['total'], 100)


if __name__ == '__main__':
    unittest.main()
