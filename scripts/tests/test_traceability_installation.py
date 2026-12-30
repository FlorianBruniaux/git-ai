"""Reproducible service preparation over owned, disposable Git repositories."""
import json
from pathlib import Path
import plistlib
import subprocess
import sys
import time
import unittest

import test_local_traceability_automation as fixtures

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from local_traceability import installation


class InstallationTests(unittest.TestCase):
    git = fixtures.AutomationTests.git
    note = fixtures.AutomationTests.note
    save_config = fixtures.AutomationTests.save_config
    # Reuse fixture setup/helpers without duplicating the automation test suite.
    def setUp(self):
        fixtures.AutomationTests.setUp(self)
        self.service = self.root / 'service with spaces'
        self.service.mkdir(mode=0o700)
        (self.service / 'checkouts').mkdir(mode=0o700)
        durable = self.service / 'checkouts' / 'fixture'
        self.repo.rename(durable)
        self.repo = durable
        self.config['projects'][0]['path'] = str(durable)
        self.config['state_dir'] = str(self.service / 'states' / 'active')
        self.config['projects'][0]['receipt_roots'] = [str(self.service / 'states' / 'active' / 'tests')]
        self.config_path = self.service / 'config.json'
        self.save_config()
        self.policy = self.service / 'collector-boundary.sb'
        self.policy.write_text('(version 1) (allow default)\n')
        self.policy.chmod(0o600)

    def prepare(self):
        return installation.prepare(self.service, self.config_path, self.policy)

    def test_prepare_is_idempotent_and_runtime_is_self_contained(self):
        before = self.config_path.read_bytes()
        manifest = self.prepare()
        self.assertEqual(self.prepare(), manifest)
        data = installation.verify(manifest)
        self.assertEqual(self.config_path.read_bytes(), before)
        plist = plistlib.loads(Path(data['plist']).read_bytes())
        self.assertEqual(plist['ProcessType'], 'Standard')
        self.assertEqual(plist['StartInterval'], 300)
        self.assertEqual(plist['ProgramArguments'][:3], ['/usr/bin/sandbox-exec', '-f', str(self.policy)])
        runtime = Path(data['runtime'])
        self.assertIn(str(runtime / 'scripts/local_traceability/automation.py'), plist['ProgramArguments'])
        self.assertNotIn(str(Path(installation.__file__).resolve().parents[2]), plist['ProgramArguments'])
        self.assertEqual(plist['WorkingDirectory'], str(runtime))
        self.assertTrue((runtime / 'scripts/contribution_preflight.py').is_file())
        self.assertEqual(manifest.stat().st_mode & 0o777, 0o600)
        # Loading/rewriting a real LaunchAgent is deliberately outside preparation.
        self.assertFalse((self.service / 'LaunchAgents').exists())
        result = subprocess.run([sys.executable, '-B', str(runtime / 'scripts/local_traceability/installation.py'),
                                 'verify', '--manifest', str(manifest)], cwd=self.root,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertTrue(json.loads(result.stdout)['verified'])

    def test_config_policy_and_runtime_tampering_refuse_without_replacement(self):
        manifest = self.prepare()
        data = installation.verify(manifest)
        original = self.policy.read_bytes()
        self.policy.write_bytes(original + b'\n')
        with self.assertRaises(fixtures.auto.pilot.Refusal):
            installation.verify(manifest)
        self.policy.write_bytes(original)
        runtime_file = Path(data['runtime']) / 'scripts/local_traceability/automation.py'
        runtime_file.write_text('broken runtime\n')
        with self.assertRaises(fixtures.auto.pilot.Refusal):
            self.prepare()
        self.assertEqual(runtime_file.read_text(), 'broken runtime\n')

    def test_checkout_outside_durable_root_or_gitfile_is_refused(self):
        self.config['projects'][0]['path'] = str(self.root)
        self.save_config()
        with self.assertRaises(fixtures.auto.pilot.Refusal):
            self.prepare()
        self.config['projects'][0]['path'] = str(self.repo)
        self.save_config()
        (self.repo / '.git').rename(self.root / 'administration')
        (self.repo / '.git').write_text('gitdir: ' + str(self.root / 'administration') + '\n')
        with self.assertRaises(fixtures.auto.pilot.Refusal):
            self.prepare()

    def test_changed_config_is_rejected_by_existing_manifest(self):
        manifest = self.prepare()
        self.config['interval_seconds'] = 600
        self.save_config()
        with self.assertRaises(fixtures.auto.pilot.Refusal):
            installation.verify(manifest)

    def test_symlink_installation_root_is_refused(self):
        link = self.root / 'alias'
        link.symlink_to(self.service, target_is_directory=True)
        with self.assertRaises(fixtures.auto.pilot.Refusal):
            installation.prepare(link, self.config_path, self.policy)

    def test_extra_importable_runtime_file_is_refused(self):
        manifest = self.prepare()
        data = installation.verify(manifest)
        (Path(data['runtime']) / 'scripts/local_traceability/json.py').write_text('unexpected code')
        with self.assertRaises(fixtures.auto.pilot.Refusal):
            installation.verify(manifest)

    def test_git_directory_with_external_common_admin_is_refused(self):
        administration = self.root / 'shared-administration'
        (self.repo / '.git').rename(administration)
        (self.repo / '.git').mkdir()
        (self.repo / '.git/HEAD').write_bytes((administration / 'HEAD').read_bytes())
        (self.repo / '.git/commondir').write_text(str(administration) + '\n')
        # This is valid Git metadata; a mere .git.is_dir() check is insufficient.
        self.assertEqual(self.git('rev-parse', '--git-common-dir').decode().strip(), str(administration))
        with self.assertRaises(fixtures.auto.pilot.Refusal):
            self.prepare()

    def test_killed_prepare_with_orphan_staging_file_can_resume(self):
        ready = self.root / 'prepare-paused'
        script = '''
import sys, time
from pathlib import Path
from unittest import mock
sys.path.insert(0, sys.argv[1])
from local_traceability import installation
def pause(*args, **kwargs):
    Path(sys.argv[3]).write_text('before exclusive publication')
    time.sleep(60)
    raise AssertionError('parent failed to interrupt')
root = Path(sys.argv[2])
with mock.patch.object(installation.os, 'link', side_effect=pause):
    installation.prepare(root, root / 'config.json', root / 'collector-boundary.sb')
'''
        process = subprocess.Popen([sys.executable, '-B', '-c', script,
                                    str(Path(installation.__file__).resolve().parents[1]),
                                    str(self.service), str(ready)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 30
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready.exists(), 'preparation never reached publication')
            process.kill()
            output, error = process.communicate(timeout=10)
            self.assertLess(process.returncode, 0, (output, error))
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)
        staging = self.service / 'staging'
        self.assertTrue(staging.is_dir())
        orphans = list(staging.iterdir())
        self.assertEqual(len(orphans), 1)
        before = orphans[0].read_bytes()
        manifest = self.prepare()
        installation.verify(manifest)
        self.assertEqual(self.prepare(), manifest)
        self.assertEqual(orphans[0].read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
