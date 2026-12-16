"""Disposable SQLite/Git fixtures; no global configuration or live clients."""
import importlib.util
import json
import os
import shutil
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from unittest import mock
import unittest

MODULE = Path(__file__).resolve().parents[1] / 'local_traceability' / 'pilot.py'
spec = importlib.util.spec_from_file_location('trace_pilot', MODULE)
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM='1', GIT_TRACE2_EVENT='0',
                        GIT_TRACE2='0', GIT_TRACE2_PERF='0')
        for key in list(self.env):
            if key.startswith('GIT_CONFIG_') and key not in ('GIT_CONFIG_GLOBAL', 'GIT_CONFIG_NOSYSTEM'):
                self.env.pop(key)
        patch=mock.patch.dict(os.environ,self.env,clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.git('init', '-q')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('remote', 'add', 'origin', 'https://github.com/fixture/project.git')
        (self.repo / 'code.txt').write_text('known fixture\n')
        self.git('add', 'code.txt')
        self.git('commit', '-qm', 'fixture')
        self.head = self.git('rev-parse', 'HEAD').decode().strip()
        self.native = '11111111-1111-4111-8111-111111111111'
        self.sid = 'internal-claude'
        self.source = self.root / 'tokens.sqlite'
        with sqlite3.connect(self.source) as c:
            c.executescript('''
CREATE TABLE schema_version(version INTEGER PRIMARY KEY);
INSERT INTO schema_version VALUES(5);
CREATE TABLE tracked_files(session_id TEXT,tool TEXT,external_session_id TEXT,
 external_parent_session_id TEXT,repo_url TEXT,processing_errors INTEGER);
CREATE TABLE usage_entries(session_id TEXT,entry_key TEXT,model TEXT,bucket_ts INTEGER,
 input_tokens INTEGER,output_tokens INTEGER,cache_read_tokens INTEGER,cache_write_tokens INTEGER,
 cache_write_1h_tokens INTEGER,reasoning_output_tokens INTEGER,total_tokens INTEGER);
''')
            c.execute('INSERT INTO tracked_files VALUES(?,?,?,?,?,?)',
                      (self.sid, 'claude', self.native, None, 'git@github.com:fixture/project.git', 0))
            c.execute('INSERT INTO usage_entries VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                      (self.sid, 'entry-1', 'fixture-model', 1797336000, 10, 5, 80, 5, 0, None, 100))
        self.ledger = self.root / 'ledger.sqlite'
        self.note()

    def git(self, *args, cwd=None):
        return subprocess.check_output(['/usr/bin/git', '-C', str(cwd or self.repo), *args], env=self.env)

    def note(self, tool='claude', native=None, extra=None):
        record = {'agent_id': {'tool': tool, 'id': native or self.native, 'model': 'fixture-model'}}
        if extra:
            record.update(extra)
        data = {'schema_version': 'authorship/3.0.0', 'prompts': {}, 'sessions': {'short': record}}
        self.git('notes', '--ref=ai', 'add', '-f', '-m', '---\n' + json.dumps(data), self.head)

    def collect(self, **kw):
        return pilot.collect(self.ledger, self.source, 'fixture-profile', self.repo,
                             git='/usr/bin/git', **kw)

    def report(self, **kw):
        return pilot.report(self.ledger, **kw)

    def test_exact_native_join_and_idempotent_import(self):
        self.collect()
        first = self.report()
        self.collect()
        second = self.report()
        self.assertEqual(first['tokens'], second['tokens'])
        self.assertEqual(second['tokens']['total'], 100)
        self.assertEqual(second['commits'][0]['links'][0]['state'], 'exact_native_id')
        self.assertEqual(second['commits'][0]['links'][0]['native_id'], self.native)

    def test_revision_replaces_charge_instead_of_adding(self):
        self.collect()
        with sqlite3.connect(self.source) as c:
            c.execute('UPDATE usage_entries SET input_tokens=20,total_tokens=110')
        self.collect()
        r = self.report()
        self.assertEqual(r['tokens']['total'], 110)
        self.assertEqual(r['coverage']['usage_revisions'], 1)

    def test_wrong_native_id_never_joins_by_date(self):
        self.note(native='22222222-2222-4222-8222-222222222222')
        self.collect()
        self.assertEqual(self.report()['commits'][0]['links'][0]['state'], 'unresolved')

    def test_tool_namespace_collision_remains_unresolved(self):
        self.note(tool='codex')
        self.collect()
        self.assertEqual(self.report()['commits'][0]['links'][0]['state'], 'unresolved')

    def test_multiple_internal_sessions_for_native_id_are_ambiguous(self):
        with sqlite3.connect(self.source) as c:
            c.execute('INSERT INTO tracked_files SELECT ?,tool,external_session_id,NULL,repo_url,0 FROM tracked_files', ('another-internal',))
        self.collect()
        self.assertEqual(self.report()['commits'][0]['links'][0]['state'], 'ambiguous')

    def test_multi_repository_session_not_silently_assigned(self):
        with sqlite3.connect(self.source) as c:
            c.execute('INSERT INTO tracked_files SELECT session_id,tool,external_session_id,NULL,?,0 FROM tracked_files', ('https://github.com/fixture/other.git',))
        self.collect()
        self.assertEqual(self.report()['sessions'][0]['repository_state'], 'multiple')

    def test_parent_and_child_are_distinct(self):
        with sqlite3.connect(self.source) as c:
            c.execute('INSERT INTO tracked_files VALUES(?,?,?,?,?,?)', ('child', 'claude', 'child-native', self.native, None, 0))
            c.execute('INSERT INTO usage_entries SELECT ?,?,model,bucket_ts,1,1,0,0,0,0,2 FROM usage_entries', ('child','child-entry'))
        self.collect()
        r = self.report()
        self.assertEqual(len(r['sessions']), 2)
        self.assertEqual(r['tokens']['total'], 102)
        self.assertEqual(next(x for x in r['sessions'] if x['internal_id']=='child')['parent_native_id'],self.native)

    def test_unknown_cache_counter_stays_unknown(self):
        with sqlite3.connect(self.source) as c:
            c.execute('UPDATE usage_entries SET cache_write_tokens=NULL')
        self.collect()
        r = self.report()
        self.assertIsNone(r['tokens']['cache_write'])
        self.assertGreater(r['coverage']['unknown_counter_entries'], 0)

    def test_invalid_counter_refuses_without_overwriting_previous_import(self):
        self.collect()
        with sqlite3.connect(self.source) as c:
            c.execute('UPDATE usage_entries SET input_tokens=-1')
        with self.assertRaises(pilot.Refusal):
            self.collect()
        self.assertEqual(self.report()['tokens']['total'], 100)

    def test_changed_note_invalidates_old_link(self):
        self.collect()
        self.note(native='changed-native')
        self.collect()
        r = self.report()
        self.assertEqual(r['commits'][0]['links'][0]['state'], 'unresolved')
        self.assertEqual(r['coverage']['note_revisions'], 1)

    def test_missing_and_malformed_notes_are_distinct(self):
        self.git('notes', '--ref=ai', 'remove', self.head)
        self.collect()
        self.assertEqual(self.report()['commits'][0]['note_state'], 'absent')
        self.git('notes','--ref=ai','add','-m','not a note',self.head)
        self.collect()
        self.assertEqual(self.report()['commits'][0]['note_state'], 'malformed')

    def test_source_disappearance_is_gap_not_fresh_zero(self):
        self.collect()
        self.source.unlink()
        with self.assertRaises(pilot.Refusal):
            self.collect()
        self.assertEqual(self.report()['tokens']['total'],100)

    def test_caps_refuse_instead_of_silent_truncation(self):
        with self.assertRaises(pilot.Refusal):
            self.collect(max_entries=0)
        self.assertFalse(self.ledger.exists())

    def test_prompts_authors_and_custom_payloads_not_persisted(self):
        self.note(extra={'human_author':'PRIVATE_AUTHOR','custom_attributes':{'prompt':'PRIVATE_PROMPT'}})
        self.collect()
        self.assertNotIn(b'PRIVATE_',self.ledger.read_bytes())
        self.assertNotIn('PRIVATE_', json.dumps(self.report()))

    def test_shared_session_not_summed_twice_across_prs(self):
        self.collect()
        for number in [1,2]:
            pilot.import_pr(self.ledger, pilot.pr_observation(
                number,'https://github.com/fixture/project',self.head,self.head,[self.head],
                synthetic=True))
        r = self.report()
        self.assertEqual(r['tokens']['total'],100)
        self.assertTrue(all(x['tokens']['total']==100 and x['allocation']=='shared_session_usage' for x in r['prs']))

    def test_pr_change_does_not_inherit_tests(self):
        self.collect()
        pilot.import_pr(self.ledger,pilot.pr_observation(1,'https://github.com/fixture/project',self.head,self.head,[self.head],synthetic=True))
        (self.repo/'code.txt').write_text('new\n')
        self.git('add','code.txt'); self.git('commit','-qm','next')
        new = self.git('rev-parse','HEAD').decode().strip()
        pilot.import_pr(self.ledger,pilot.pr_observation(1,'https://github.com/fixture/project',self.head,new,[new],synthetic=True))
        self.assertEqual(self.report()['prs'][0]['head'],new)
        self.assertEqual(self.report()['prs'][0]['validation_state'],'not_observed')

    def test_source_read_only(self):
        before=self.source.read_bytes()
        self.collect()
        self.assertEqual(self.source.read_bytes(),before)

    def test_removed_source_entry_reports_gap_without_erasing_history(self):
        self.collect()
        with sqlite3.connect(self.source) as c:
            c.execute('DELETE FROM usage_entries')
        self.collect()
        r=self.report()
        self.assertEqual(r['tokens']['total'],100)
        self.assertEqual(r['coverage']['entries_missing_latest_scan'],1)

    def test_same_database_cannot_be_renamed_to_double_count(self):
        self.collect()
        with self.assertRaises(pilot.Refusal):
            pilot.collect(self.ledger,self.source,'second-profile',self.repo)
        self.assertEqual(self.report()['tokens']['total'],100)

    def test_source_identity_cannot_switch_database(self):
        self.collect()
        other=self.root/'other.sqlite'
        shutil.copyfile(self.source,other)
        with sqlite3.connect(other) as c:
            c.execute("UPDATE usage_entries SET entry_key='different-entry'")
        with self.assertRaises(pilot.Refusal):
            pilot.collect(self.ledger,other,'fixture-profile',self.repo)
        self.assertEqual(self.report()['tokens']['total'],100)

    def test_copied_database_under_new_source_does_not_double_count(self):
        self.collect()
        other=self.root/'copied.sqlite'
        shutil.copyfile(self.source,other)
        with self.assertRaises(pilot.Refusal):
            pilot.collect(self.ledger,other,'another-profile',self.repo)
        self.assertEqual(self.report()['tokens']['total'],100)

    def test_two_worktrees_remain_separate_observations_in_one_family(self):
        self.collect()
        other=self.root/'other-worktree'
        self.git('worktree','add','-qb','other',str(other))
        (other/'code.txt').write_text('second worktree\n')
        self.git('add','code.txt',cwd=other)
        self.git('commit','-qm','second',cwd=other)
        pilot.collect(self.ledger,self.source,'fixture-profile',other)
        repos=self.report()['repositories']
        self.assertEqual(len(repos),2)
        self.assertEqual(len({x['family'] for x in repos}),1)
        self.assertEqual(len({x['worktree'] for x in repos}),2)

    def test_rewritten_commit_does_not_inherit_missing_note(self):
        self.collect()
        self.git('commit','--amend','-qm','rewritten')
        new=self.git('rev-parse','HEAD').decode().strip()
        self.assertNotEqual(new,self.head)
        self.collect()
        co=next(x for x in self.report()['commits'] if x['commit']==new)
        self.assertEqual(co['note_state'],'absent')
        self.assertEqual(co['links'],[])

    def test_empty_pr_usage_is_unknown_not_confirmed_zero(self):
        self.collect()
        pilot.import_pr(self.ledger,pilot.pr_observation(1,'https://github.com/fixture/other',self.head,self.head,[self.head],synthetic=True))
        self.assertIsNone(self.report()['prs'][0]['tokens']['total'])

    def test_bounded_subprocess_handles_large_stdin_and_times_out(self):
        import sys
        data=b'x'*200000
        command=[sys.executable,'-c','import sys; sys.stdout.buffer.write(b"y"*200000);sys.stdout.flush();sys.stdin.buffer.read()']
        self.assertEqual(len(pilot.bounded(command,input_data=data,timeout=3)),200000)
        with self.assertRaises(pilot.Refusal):
            pilot.bounded([sys.executable,'-c','import time;time.sleep(10)'],timeout=.1)
        with self.assertRaises(pilot.Refusal):
            pilot.bounded([sys.executable,'-c','print("x"*10000)'],max_bytes=100)

    def test_window_does_not_claim_historical_entries_as_current(self):
        self.collect()
        with sqlite3.connect(self.source) as c:
            c.execute('UPDATE usage_entries SET bucket_ts=1')
        self.collect()
        # A corrected timestamp outside the source window cannot silently erase
        # the historical observation; its absence is an explicit coverage gap.
        self.assertEqual(self.report()['coverage']['entries_missing_latest_scan'],1)

    def test_incomplete_api_commit_list_refused(self):
        p={'number':1,'commits':2,'base':{'sha':self.head,'repo':{'id':1,'html_url':'https://github.com/fixture/project'}},
           'head':{'sha':self.head,'repo':{'id':1}},'state':'open'}
        a,b=self.root/'pr.json',self.root/'commits.json'
        a.write_text(json.dumps(p));b.write_text(json.dumps([{'sha':self.head}]))
        with self.assertRaises(pilot.Refusal):
            pilot.github_observation(a,b)
        b.write_text(json.dumps([{'sha':self.head},{'sha':self.head}]))
        with self.assertRaises(pilot.Refusal):
            pilot.github_observation(a,b)

    def test_normalized_pr_cannot_smuggle_free_form_metadata(self):
        self.collect()
        p=pilot.pr_observation(1,'https://github.com/fixture/project',self.head,self.head,[self.head],synthetic=True)
        p['checks']=[{'name':'safe','state':'passed','sha':self.head,'prompt':'PRIVATE_PROMPT'}]
        with self.assertRaises(pilot.Refusal):
            pilot.import_pr(self.ledger,p)

    def test_historical_replay_is_explicit_and_excludes_future_entries(self):
        self.collect(since=0)
        before=pilot.report(self.ledger,as_of=1797335999)
        self.assertIsNone(before['tokens']['total'])
        after=pilot.report(self.ledger,as_of=1797336001)
        self.assertEqual(after['tokens']['total'],100)
        self.assertEqual(after['window_as_of'],1797336001)
        self.assertTrue(after['historical_replay'])

    def preflight_receipt(self, dirty=False):
        task=os.environ.get('PREFLIGHT_TEST_TASK') or shutil.which('task')
        if not task:
            self.fail('PREFLIGHT_TEST_TASK is required for receipt behavior tests')
        (self.repo/'AGENTS.md').write_text('Fixture rules\n')
        (self.repo/'CONTRIBUTING.md').write_text('Fixture contribution rules\n')
        (self.repo/'fixture.rs').write_text('#[test] fn positive(){assert_eq!(2+2,4);}\n#[test] fn second(){assert!(true);}\n')
        (self.repo/'Taskfile.yml').write_text("""version: '3'
tasks:
  fmt:
    cmds: ['true']
  lint:
    cmds: ['true']
  test:
    cmds:
      - rustc --test fixture.rs -o .git/fixture-tests
      - .git/fixture-tests {{.TEST_FILTER}}
""")
        self.git('add','AGENTS.md','CONTRIBUTING.md','fixture.rs','Taskfile.yml')
        self.git('commit','-qm','receipt fixture')
        self.head=self.git('rev-parse','HEAD').decode().strip()
        if dirty:
            (self.repo/'code.txt').write_text('uncommitted fix\n')
        self.collect()
        import sys
        proc=subprocess.run([sys.executable,str(MODULE.parents[1]/'contribution_preflight.py'),
                             '--repo',str(self.repo),'--task',task,'--output-dir',str(self.root/'receipts')],
                            capture_output=True,text=True,env=self.env,timeout=60)
        self.assertEqual(proc.returncode,0,proc.stderr)
        return Path(proc.stdout.strip().splitlines()[-1]),task

    def test_clean_receipt_links_to_exact_pr_head(self):
        receipt,task=self.preflight_receipt()
        pilot.import_preflight(self.ledger,receipt,self.repo,task)
        pilot.import_pr(self.ledger,pilot.pr_observation(1,'https://github.com/fixture/project',self.head,self.head,[self.head],synthetic=True))
        r=self.report()['prs'][0]
        self.assertEqual(r['validation_state'],'verified_at_import')
        self.assertEqual(r['validations'][0]['tests_passed'],2)

    def test_dirty_receipt_never_validates_commit_alone(self):
        receipt,task=self.preflight_receipt(dirty=True)
        pilot.import_preflight(self.ledger,receipt,self.repo,task)
        pilot.import_pr(self.ledger,pilot.pr_observation(1,'https://github.com/fixture/project',self.head,self.head,[self.head],synthetic=True))
        self.assertEqual(self.report()['prs'][0]['validation_state'],'worktree_only')

    def test_altered_log_or_changed_head_refuses_receipt(self):
        receipt,task=self.preflight_receipt()
        data=json.loads(receipt.read_text())
        log=receipt.parent/data['steps'][-1]['log']
        log.write_text(log.read_text()+'tampered\n')
        with self.assertRaises(pilot.Refusal):
            pilot.import_preflight(self.ledger,receipt,self.repo,task)

    def test_receipt_replacement_during_verify_refused(self):
        receipt,task=self.preflight_receipt()
        original=Path.read_bytes
        reads=[0]
        def swapping(path):
            b=original(path)
            if path==receipt:
                reads[0]+=1
                if reads[0]>=2:
                    return b+b' '
            return b
        with mock.patch.object(Path,'read_bytes',swapping):
            with self.assertRaises(pilot.Refusal):
                pilot.import_preflight(self.ledger,receipt,self.repo,task)

    def test_fsmonitor_not_executed_when_importing_receipt(self):
        receipt,task=self.preflight_receipt()
        hook=self.root/'monitor.sh'
        marker=self.root/'unexpected-fsmonitor'
        hook.write_text('#!/bin/sh\ntouch "'+str(marker)+'"\n')
        hook.chmod(0o700)
        self.git('config','core.fsmonitor',str(hook))
        with self.assertRaises(pilot.Refusal):
            pilot.import_preflight(self.ledger,receipt,self.repo,task)
        self.assertFalse(marker.exists())

    def test_explicit_test_records_failure_and_success_without_claiming_full_suite(self):
        receipt,task=self.preflight_receipt()
        command=[str(self.repo/'.git/fixture-tests')]
        result=pilot.record_test(self.ledger,self.repo,self.root/'local-test',command)
        self.assertEqual(result['status'],'passed')
        self.assertEqual(result['tests_passed'],2)
        self.assertEqual(result['scope'],'focused')
        import sys
        failed=pilot.record_test(self.ledger,self.repo,self.root/'failed-test',
                                 [sys.executable,'-c','raise SystemExit(7)'])
        self.assertEqual(failed['status'],'failed')
        self.assertEqual(failed['exit_code'],7)

    def test_explicit_receipt_rechecks_logs_and_invalidates_tampering(self):
        receipt,task=self.preflight_receipt()
        directory=self.root/'recorded-test'
        result=pilot.record_test(self.ledger,self.repo,directory,[str(self.repo/'.git/fixture-tests')])
        pilot.verify_test(self.ledger,directory/'receipt.json',self.repo)
        pilot.import_pr(self.ledger,pilot.pr_observation(1,'https://github.com/fixture/project',self.head,self.head,[self.head],synthetic=True))
        self.assertEqual(self.report()['prs'][0]['validation_state'],'verified_at_import')
        (directory/'test.log').write_text('tampered\n')
        with self.assertRaises(pilot.Refusal):
            pilot.verify_test(self.ledger,directory/'receipt.json',self.repo)
        self.assertEqual(self.report()['prs'][0]['validation_state'],'not_passed')

    def test_explicit_receipt_cannot_claim_another_head(self):
        receipt,task=self.preflight_receipt()
        directory=self.root/'recorded-test'
        pilot.record_test(self.ledger,self.repo,directory,[str(self.repo/'.git/fixture-tests')])
        target=directory/'receipt.json'
        payload=json.loads(target.read_text())
        payload['head']='f'*40
        payload['receipt_digest']=pilot.digest({k:v for k,v in payload.items() if k!='receipt_digest'})
        target.write_text(json.dumps(payload))
        with self.assertRaises(pilot.Refusal):
            pilot.verify_test(self.ledger,target,self.repo)

    def test_explicit_receipt_cannot_persist_private_extra_fields(self):
        receipt,task=self.preflight_receipt()
        directory=self.root/'recorded-test'
        pilot.record_test(self.ledger,self.repo,directory,[str(self.repo/'.git/fixture-tests')])
        target=directory/'receipt.json'
        payload=json.loads(target.read_text())
        payload['prompt']='PRIVATE_PROMPT'
        payload['receipt_digest']=pilot.digest({k:v for k,v in payload.items() if k!='receipt_digest'})
        target.write_text(json.dumps(payload))
        with self.assertRaises(pilot.Refusal):
            pilot.verify_test(self.ledger,target,self.repo)
        self.assertNotIn(b'PRIVATE_',self.ledger.read_bytes())

    def test_zero_tests_is_not_a_passing_test_run(self):
        import sys
        self.collect()
        result=pilot.record_test(self.ledger,self.repo,self.root/'zero-tests',
                                 [sys.executable,'-c','print("no tests")'])
        self.assertEqual(result['status'],'unknown')

    def test_index_flags_cannot_hide_a_dirty_worktree(self):
        receipt,task=self.preflight_receipt()
        command=[str(self.repo/'.git/fixture-tests')]
        for flag,reset in [('--assume-unchanged','--no-assume-unchanged'),
                           ('--skip-worktree','--no-skip-worktree')]:
            with self.subTest(flag=flag):
                self.git('update-index',flag,'code.txt')
                (self.repo/'code.txt').write_text('hidden modified file\n')
                result=pilot.record_test(self.ledger,self.repo,self.root/flag.lstrip('-'),command)
                self.assertEqual(result['status'],'passed')
                self.assertFalse(result['commit_clean'])
                self.git('update-index',reset,'code.txt')
                (self.repo/'code.txt').write_text('known fixture\n')

    def test_new_failure_replaces_previous_pass_for_same_command(self):
        receipt,task=self.preflight_receipt()
        binary=self.repo/'.git/fixture-tests'
        command=[str(binary)]
        pilot.record_test(self.ledger,self.repo,self.root/'first-pass',command)
        binary.write_text('#!/bin/sh\nexit 7\n');binary.chmod(0o700)
        pilot.record_test(self.ledger,self.repo,self.root/'later-failure',command)
        pilot.import_pr(self.ledger,pilot.pr_observation(1,'https://github.com/fixture/project',self.head,self.head,[self.head],synthetic=True))
        self.assertEqual(self.report()['prs'][0]['validation_state'],'not_passed')


if __name__ == '__main__':
    unittest.main()
