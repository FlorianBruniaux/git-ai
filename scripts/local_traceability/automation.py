#!/usr/bin/env python3
"""Opt-in periodic metadata collection. No hooks, model calls or test execution."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import sys
import tempfile
import time

if __package__:
    from . import pilot
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from local_traceability import pilot

MAX_PROJECTS = 16
MAX_SESSIONS = 500
MAX_RECEIPTS = 100
MAX_PRS = 30
LABEL = 'fr.florian.git-ai-traceability'


def checked_path(value, excludes=(), exists=True):
    p = Path(value)
    if not p.is_absolute() or any(x.is_symlink() for x in (p, *p.parents)):
        raise pilot.Refusal('absolute non-symlink path required')
    p = p.resolve(strict=False)
    if any(p == root or root in p.parents for root in excludes):
        raise pilot.Refusal('excluded path refused before access')
    if exists and not p.exists():
        raise pilot.Refusal('configured path unavailable')
    return p


def remote_aliases(url):
    match = re.fullmatch(r'https://github.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)', url)
    if not match or match[2].endswith('.git'):
        raise pilot.Refusal('select canonical GitHub repository URLs')
    path = '/'.join(match.groups())
    return [f'https://github.com/{path}', f'https://github.com/{path}.git',
            f'git@github.com:{path}', f'git@github.com:{path}.git',
            f'ssh://git@github.com/{path}', f'ssh://git@github.com/{path}.git']


def load_config(path):
    path = checked_path(str(path))
    if path.stat().st_mode & 0o077 or path.stat().st_size > 65536:
        raise pilot.Refusal('configuration must be private and bounded')
    cfg = pilot.strict_json(pilot.regular_bytes(path, 65536))
    fields = {'version', 'state_dir', 'source_db', 'source_id', 'days', 'interval_seconds',
              'github_cli', 'exclude_roots', 'github_repositories', 'projects'}
    if not isinstance(cfg, dict) or set(cfg) != fields or cfg['version'] != 1:
        raise pilot.Refusal('unexpected automation configuration')
    if not isinstance(cfg['exclude_roots'], list) or not cfg['exclude_roots'] or len(cfg['exclude_roots']) > 32:
        raise pilot.Refusal('explicit excluded roots required')
    excludes = [checked_path(p, exists=False) for p in cfg['exclude_roots']]
    for key in ('state_dir', 'source_db', 'github_cli'):
        cfg[key] = str(checked_path(cfg[key], excludes, exists=key != 'state_dir'))
    checked_path(str(path), excludes)
    pilot.identifier(cfg['source_id'])
    if type(cfg['days']) is not int or cfg['days'] not in (7, 15, 30):
        raise pilot.Refusal('invalid discovery window')
    if type(cfg['interval_seconds']) is not int or not 60 <= cfg['interval_seconds'] <= 86400:
        raise pilot.Refusal('invalid periodic interval')
    projects = cfg['projects']
    if not isinstance(projects, list) or not 1 <= len(projects) <= MAX_PROJECTS:
        raise pilot.Refusal('bounded explicit project list required')
    names = set()
    all_remotes = set()
    for project in projects:
        if set(project) != {'id', 'path', 'remotes', 'receipt_roots'}:
            raise pilot.Refusal('unexpected project fields')
        name = pilot.identifier(project['id'])
        if not re.fullmatch('[A-Za-z0-9_-]+', name) or name in names:
            raise pilot.Refusal('unique simple project identifiers required')
        names.add(name)
        project['path'] = str(checked_path(project['path'], excludes))
        if not isinstance(project['remotes'], list) or not 1 <= len(project['remotes']) <= 8:
            raise pilot.Refusal('explicit repository identities required')
        for url in project['remotes']:
            remote_aliases(url)
            all_remotes.add(pilot.remote_key(url))
        roots = project['receipt_roots']
        if not isinstance(roots, list) or len(roots) > 8:
            raise pilot.Refusal('receipt roots must be bounded')
        project['receipt_roots'] = [str(checked_path(p, excludes, exists=False)) for p in roots]
        state = Path(cfg['state_dir'])
        repo = Path(project['path'])
        if state == repo or repo in state.parents or state in repo.parents:
            raise pilot.Refusal('state must be separate from project checkouts')
    repos = cfg['github_repositories']
    if not isinstance(repos, list) or len(repos) > MAX_PROJECTS or len(repos) != len(set(repos)):
        raise pilot.Refusal('bounded GitHub repositories required')
    for repo in repos:
        if not re.fullmatch('[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo) or pilot.remote_key('https://github.com/' + repo) not in all_remotes:
            raise pilot.Refusal('GitHub target must match an opted-in remote')
    cfg['exclude_roots'] = [str(p) for p in excludes]
    return cfg


def atomic_json(path, value):
    fd, temporary = tempfile.mkstemp(prefix='.trace-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def cycle_lock(cfg):
    state = checked_path(cfg['state_dir'], [Path(p) for p in cfg['exclude_roots']], exists=False)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not state.is_dir() or state.stat().st_mode & 0o077:
        raise pilot.Refusal('state directory must be private')
    fd = os.open(state / 'cycle.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise pilot.Refusal('another cycle owns the state') from exc
        # A changed scope needs a new ledger, never an old report with a narrowed label.
        binding = state / 'scope.json'
        identity = pilot.digest(cfg)
        if binding.exists():
            if pilot.strict_json(pilot.regular_bytes(binding, 4096)) != {'digest': identity}:
                raise pilot.Refusal('configuration changed; select a new state directory')
        else:
            if (state / 'ledger.sqlite').exists():
                raise pilot.Refusal('existing ledger lacks its scope binding')
            atomic_json(binding, {'digest': identity})
        yield state
    finally:
        os.close(fd)


def discover(cfg, since):
    aliases = sorted({alias for p in cfg['projects'] for url in p['remotes'] for alias in remote_aliases(url)})
    marks = ','.join('?' for _ in aliases)
    # Fetch only identities already associated with an allowed remote. Mixed-scope
    # sessions are omitted wholesale: their per-repository tokens cannot be split.
    query = f'''SELECT DISTINCT t.session_id FROM tracked_files t
 WHERE t.repo_url IN ({marks}) AND EXISTS
 (SELECT 1 FROM usage_entries u WHERE u.session_id=t.session_id AND u.bucket_ts>=?)'''
    with pilot.readonly(cfg['source_db']) as conn:
        if conn.execute('SELECT MAX(version) FROM schema_version').fetchone()[0] != 5:
            raise pilot.Refusal('unqualified usage schema')
        candidates = [pilot.identifier(x[0]) for x in conn.execute(query + ' LIMIT 501', [*aliases, since])]
        if len(candidates) > MAX_SESSIONS:
            raise pilot.Refusal('session discovery cap reached')
        if not candidates:
            return [], 0
        selected = ','.join('?' for _ in candidates)
        mixed = {x[0] for x in conn.execute(f'''SELECT DISTINCT session_id FROM tracked_files
 WHERE session_id IN ({selected}) AND repo_url IS NOT NULL AND repo_url NOT IN ({marks})''', [*candidates, *aliases])}
    return [sid for sid in candidates if sid not in mixed], len(mixed)


def checked_repository(path, excludes):
    """Resolve Git administration pointers before spawning any Git reader."""
    repo = checked_path(path, excludes)
    entry = checked_path(str(repo / '.git'), excludes)
    if entry.is_dir():
        gitdir = entry
    else:
        text = os.fsdecode(pilot.regular_bytes(entry, 4096)).rstrip('\n')
        if not text.startswith('gitdir: ') or '\n' in text:
            raise pilot.Refusal('unsupported Git directory pointer')
        value = Path(text[8:])
        gitdir = checked_path(str(value if value.is_absolute() else repo / value), excludes)
    common = gitdir
    pointer = checked_path(str(gitdir / 'commondir'), excludes, exists=False)
    if pointer.exists():
        value = os.fsdecode(pilot.regular_bytes(pointer, 4096)).rstrip('\n')
        if not value or '\n' in value:
            raise pilot.Refusal('unsupported common directory pointer')
        value = Path(value)
        common = checked_path(str(value if value.is_absolute() else gitdir / value), excludes)
    # These can redirect Git reads beyond checked administration roots.
    for config in (gitdir / 'config.worktree', common / 'config'):
        config = checked_path(str(config), excludes, exists=False)
        if config.exists() and re.search(rb'(?im)^\s*\[\s*include(?:if)?\b', pilot.regular_bytes(config, 1024 * 1024)):
            raise pilot.Refusal('local Git configuration includes require explicit qualification')
    alternates = checked_path(str(common / 'objects/info/alternates'), excludes, exists=False)
    if alternates.exists() and pilot.regular_bytes(alternates, 65536).strip():
        raise pilot.Refusal('alternate object roots require explicit qualification')
    # rev-parse resolves metadata only; reject core.worktree before log/status
    # or snapshots may read that effective working tree.
    actual_common, actual_worktree = pilot.repository_paths(repo)
    if actual_common != common or actual_worktree != repo:
        raise pilot.Refusal('effective Git paths redirect outside the configured checkout')
    return repo


def github_api(cli, repository, endpoint):
    # Fixed public GitHub hostname and read-only GET. gh manages existing auth;
    # credentials and arbitrary response bodies are never persisted here.
    env = dict(os.environ, GH_HOST='github.com', GH_PROMPT_DISABLED='1', GH_PAGER='cat')
    raw = pilot.bounded([cli, 'api', '--hostname', 'github.com', '--method', 'GET',
                         'repos/' + repository + '/' + endpoint], env=env,
                        timeout=30, max_bytes=4 * 1024 * 1024)
    return pilot.strict_json(raw)


def observe_prs(cfg, ledger, gaps):
    observed = 0
    for repository in cfg['github_repositories']:
        try:
            # One bounded recent page; report truncation rather than claiming all PRs.
            page = github_api(cfg['github_cli'], repository, 'pulls?state=all&sort=updated&direction=desc&per_page=100')
            if not isinstance(page, list) or len(page) > 100:
                raise pilot.Refusal('PR discovery cap reached')
            if len(page) > MAX_PRS:
                gaps.append({'stage': 'github', 'repository': repository, 'state': 'recent_pr_sample_capped'})
            numbers = [x['number'] for x in page[:MAX_PRS]]
        except (pilot.Refusal, OSError, KeyError, TypeError, ValueError):
            gaps.append({'stage': 'github', 'repository': repository, 'state': 'discovery_unavailable_or_capped'})
            continue
        for number in numbers:
            try:
                if type(number) is not int or number < 1:
                    raise pilot.Refusal('invalid PR number')
                p = github_api(cfg['github_cli'], repository, f'pulls/{number}')
                if p['number'] != number:
                    raise pilot.Refusal('API PR identity mismatch')
                commits = github_api(cfg['github_cli'], repository, f'pulls/{number}/commits?per_page=100')
                if not isinstance(commits, list) or len(commits) >= 100 or len(commits) != p['commits']:
                    raise pilot.Refusal('incomplete PR commit page')
                head = pilot.oid(p['head']['sha'])
                checks = github_api(cfg['github_cli'], repository, f'commits/{head}/check-runs?per_page=100')
                runs = checks['check_runs']
                if len(runs) != checks['total_count'] or len(runs) > 100 or any(x['head_sha'] != head for x in runs):
                    raise pilot.Refusal('incomplete or mismatched checks')
                current = github_api(cfg['github_cli'], repository, f'pulls/{number}')
                signature = lambda x: (x['head']['sha'], x['base']['sha'], x['commits'], x['state'], x.get('merged', False))
                if signature(p) != signature(current):
                    raise pilot.Refusal('PR changed during observation')
                if pilot.remote_key(p['base']['repo']['html_url']) != pilot.remote_key('https://github.com/' + repository):
                    raise pilot.Refusal('API repository identity mismatch')
                observation = pilot.pr_observation(number, 'https://github.com/' + repository,
                    p['base']['sha'], head, [x['sha'] for x in commits],
                    state='merged' if p.get('merged') else p['state'],
                    checks=[{'name': 'github-check/' + str(x['id']),
                             'state': x['conclusion'] if x['status'] == 'completed' else x['status'],
                             'sha': x['head_sha']} for x in runs])
                if len(observation['commits']) != len(commits):
                    raise pilot.Refusal('duplicate PR commit identity')
                pilot.import_pr(ledger, observation)
                observed += 1
            except (pilot.Refusal, OSError, KeyError, TypeError, ValueError):
                gaps.append({'stage': 'github', 'repository': repository, 'state': 'pr_unavailable_or_incomplete'})
    return observed


def receipt_paths(root):
    root = Path(root)
    if not root.exists():
        return []
    # Never recurse through projects or transcripts, only one receipt level.
    entries = []
    for i, child in enumerate(root.iterdir()):
        if i >= MAX_RECEIPTS:
            raise pilot.Refusal('receipt directory cap reached')
        if child.name == 'receipt.json':
            entries.append(child)
        elif not child.is_symlink() and child.is_dir() and (child / 'receipt.json').exists():
            entries.append(child / 'receipt.json')
    return entries


def preflight_receipts(repo, excludes):
    """Only the declared checkout's standard harness directory, never disk discovery."""
    repo = checked_repository(str(repo), excludes)
    raw = pilot.git_read(repo, ['rev-parse', '--absolute-git-dir'])
    if not raw.endswith(b'\n') or raw.count(b'\n') != 1:
        raise pilot.Refusal('unsupported Git directory path')
    gitdir = checked_path(os.fsdecode(raw[:-1]), excludes)
    root = checked_path(str(gitdir / 'contribution-preflight'), excludes, exists=False)
    if not root.exists():
        return []
    receipts = []
    for i, run in enumerate(root.iterdir()):
        if i >= MAX_RECEIPTS:
            raise pilot.Refusal('preflight run cap reached')
        if not run.name.startswith('run-'):
            continue
        run = checked_path(str(run), excludes)
        if not run.is_dir():
            raise pilot.Refusal('preflight run must be a regular directory')
        for n, child in enumerate(run.iterdir()):
            if n >= MAX_RECEIPTS * 2 + 10:
                raise pilot.Refusal('preflight step cap reached')
            if not re.fullmatch(r'test-[0-9]{2,4}', child.name):
                continue
            child = checked_path(str(child), excludes)
            receipt = checked_path(str(child / 'receipt.json'), excludes, exists=False)
            if receipt.exists():
                receipts.append(receipt)
                if len(receipts) > MAX_RECEIPTS:
                    raise pilot.Refusal('preflight receipt cap reached')
    return receipts


def invalidate(ledger, key):
    with pilot.ledger_write(ledger) as conn:
        old = conn.execute("SELECT payload FROM facts WHERE kind='validation' AND key=?", (key,)).fetchone()
        if old:
            payload = pilot.strict_json(old[0])
            payload['status'] = 'invalidated'
            pilot.put(conn, 'validation', key, payload, int(time.time()))


def reconcile_receipts(project, cfg, ledger, previous, current, gaps):
    keys, seen = [], set()
    excludes = [Path(p) for p in cfg['exclude_roots']]
    try:
        paths = preflight_receipts(Path(project['path']), excludes)
        for root in project['receipt_roots']:
            root = checked_path(root, excludes, exists=False)
            if not root.exists():
                gaps.append({'stage': 'tests', 'project': project['id'], 'state': 'receipt_root_unavailable'})
            paths.extend(receipt_paths(root))
        candidates = []

        def unverified(location):
            if location in previous:
                current[location] = previous[location]
                invalidate(ledger, previous[location]['digest'])
            gaps.append({'stage': 'tests', 'project': project['id'], 'state': 'receipt_not_verified'})

        for receipt in dict.fromkeys(paths):
            location = str(receipt)
            seen.add(location)
            try:
                checked_path(location, excludes)
                payload = pilot.strict_json(pilot.regular_bytes(receipt,1024*1024))
                policy = payload.get('snapshot_policy','inert') if isinstance(payload,dict) else None
                if policy not in pilot.SNAPSHOT_POLICIES:
                    raise pilot.Refusal('unknown receipt snapshot policy')
                candidates.append((receipt, policy))
            except (pilot.Refusal, OSError, ValueError):
                unverified(location)
        needed = {policy for _, policy in candidates}
        contexts = {policy:pilot.verification_context(Path(project['path']),policy)
                    for policy in pilot.SNAPSHOT_POLICIES if policy in needed}
        for receipt, policy in candidates:
            location = str(receipt)
            try:
                result = pilot.verify_test(ledger, receipt, Path(project['path']),
                                           allow_nonpassing=True, _context=contexts[policy])
                key = result['receipt_digest']
                keys.append(key)
                current[location] = {'project': project['id'], 'digest': key}
            except (pilot.Refusal, OSError, ValueError):
                unverified(location)
        for policy,context in contexts.items():
            if pilot.verification_context(Path(project['path']),policy) != context:
                raise pilot.Refusal('checkout changed during receipt batch')
    except (pilot.Refusal, OSError, ValueError):
        for key in keys:
            invalidate(ledger, key)
        gaps.append({'stage': 'tests', 'project': project['id'], 'state': 'receipt_batch_unavailable_or_changed'})
    for location, record in previous.items():
        if record['project'] == project['id'] and location not in seen:
            invalidate(ledger, record['digest'])
            current[location] = record
            gaps.append({'stage': 'tests', 'project': project['id'], 'state': 'expected_receipt_missing'})


def run_once(path):
    cfg = load_config(path)
    with cycle_lock(cfg) as state:
        ledger = state / 'ledger.sqlite'
        with pilot.ledger_write(ledger) as conn:
            # Crash recovery does not depend on the separate location inventory.
            # Every managed positive must be reverified in the current cycle.
            for key, raw in list(conn.execute("SELECT key,payload FROM facts WHERE kind='validation'")):
                payload = pilot.strict_json(raw)
                if payload.get('kind') == 'explicit_local_test' and payload['status'] in ('passed', 'verified_at_import'):
                    payload['status'] = 'invalidated'
                    pilot.put(conn, 'validation', key, payload, int(time.time()))
        gaps = []
        inventory = state / 'receipts.json'
        previous = pilot.strict_json(pilot.regular_bytes(inventory, 8 * 1024 * 1024)) if inventory.exists() else {}
        if not isinstance(previous, dict) or any(set(x) != {'project', 'digest'} for x in previous.values()):
            raise pilot.Refusal('invalid receipt inventory')
        current = {}
        since = int(time.time()) - cfg['days'] * 86400
        selected, mixed = [], 0
        discovery_ok = False
        try:
            selected, mixed = discover(cfg, since)
            discovery_ok = True
            if mixed:
                gaps.append({'stage': 'sessions', 'state': 'mixed_scope_omitted', 'count': mixed})
        except (pilot.Refusal, OSError, ValueError, sqlite3.Error):
            gaps.append({'stage': 'sessions', 'state': 'unavailable_or_capped'})
        if discovery_ok:
            with pilot.readonly(ledger) as conn:
                retained = any(entry['timestamp'] >= since and entry['internal_id'] not in selected
                               for (raw,) in conn.execute("SELECT payload FROM facts WHERE kind='usage'")
                               for entry in [pilot.strict_json(raw)])
            if retained:
                gaps.append({'stage': 'sessions', 'state': 'previous_usage_no_longer_discovered'})
        for project in cfg['projects']:
            try:
                # Refuse a stale/misdirected checkout before importing source data.
                repo = checked_repository(project['path'], [Path(p) for p in cfg['exclude_roots']])
                notes = pilot.read_notes(repo, '/usr/bin/git', 200)
                allowed = {pilot.remote_key(x) for x in project['remotes']}
                if not allowed.intersection(notes['remotes']):
                    raise pilot.Refusal('configured checkout remote changed')
                if selected:
                    try:
                        pilot.collect(ledger, cfg['source_db'], cfg['source_id'], Path(project['path']),
                                      selected=selected, since=since, max_commits=200,
                                      allowed_remotes={pilot.remote_key(url) for p in cfg['projects'] for url in p['remotes']})
                    except (pilot.Refusal, OSError, ValueError, sqlite3.Error):
                        gaps.append({'stage': 'sessions', 'project': project['id'], 'state': 'usage_refresh_refused'})
                        raise
                else:
                    # collect(selected=[]) means unrestricted in the original CLI.
                    # Import only Git metadata instead, never broaden an empty selection.
                    with pilot.ledger_write(ledger) as conn:
                        for commit in notes['commits']:
                            pilot.put(conn, 'commit', pilot.digest([notes['family'], commit['commit']]),
                                      dict(commit, family=notes['family'], remotes=notes['remotes']), int(time.time()))
                        pilot.put(conn, 'repository', notes['worktree'], {k: v for k, v in notes.items() if k != 'commits'}, int(time.time()))
                if notes['history_capped']:
                    gaps.append({'stage': 'history', 'project': project['id'], 'state': 'capped'})
                reconcile_receipts(project, cfg, ledger, previous, current, gaps)
            except (pilot.Refusal, OSError, ValueError, sqlite3.Error):
                gaps.append({'stage': 'project', 'project': project['id'], 'state': 'unavailable_or_changed'})
                for location, record in previous.items():
                    if record['project'] == project['id']:
                        invalidate(ledger, record['digest'])
                        current[location] = record
        atomic_json(inventory, current)
        observed = observe_prs(cfg, ledger, gaps)
        reports = {str(days): pilot.report(ledger, days=days) for days in (7, 15, 30)}
        if any(report['coverage']['entries_missing_latest_scan'] for report in reports.values()):
            gaps.append({'stage': 'sessions', 'state': 'previous_usage_entries_missing_latest_scan'})
        usage_unknown = any(gap['stage'] == 'sessions' for gap in gaps)
        for report in reports.values():
            report['tokens_state'] = 'unknown_current_source' if usage_unknown else 'recorded_source_counters'
            if usage_unknown:
                report['retained_recorded_tokens'] = report['tokens']
                report['tokens'] = {key: None for key in pilot.COUNTERS}
                for pr in report['prs']:
                    pr['retained_recorded_tokens'] = pr['tokens']
                    pr['tokens'] = {key: None for key in pilot.COUNTERS}
                    pr['tokens_state'] = 'unknown_current_source'
        result = {'schema': 1, 'observed_at': int(time.time()), 'status': 'partial' if gaps else 'complete',
                  'scope': 'explicit_repositories_only', 'discovery': {'sessions': len(selected),
                  'mixed_scope_sessions': mixed, 'observed': discovery_ok}, 'prs_refreshed': observed,
                  'gaps': gaps, 'reports': reports}
        if not selected:
            result['discovery']['usage_state'] = 'no_selected_sessions_previous_facts_retained'
        atomic_json(state / 'latest.json', result)
        return result


def launchagent(cfg, config_path, *, runtime=None, python=None, policy=None, log_dir=None):
    state = Path(log_dir or cfg['state_dir'])
    script = Path(runtime) / 'scripts/local_traceability/automation.py' if runtime else Path(__file__).resolve()
    argv = [str(Path(python or sys.executable).resolve()), '-B',
            str(script), 'run', '--config', str(Path(config_path).resolve())]
    if policy:
        argv = ['/usr/bin/sandbox-exec', '-f', str(policy), *argv]
    return {'Label': LABEL, 'ProgramArguments': argv,
            'RunAtLoad': True, 'StartInterval': cfg['interval_seconds'], 'ThrottleInterval': 60,
            'ProcessType': 'Standard', 'Umask': 0o077,
            'WorkingDirectory': str(Path(runtime) if runtime else script.parents[2]),
            'EnvironmentVariables': {'GIT_TRACE2': '0', 'GIT_TRACE2_EVENT': '0',
                                     'GIT_TRACE2_PERF': '0', 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'},
            'StandardOutPath': str(state / 'scheduler.stdout.log'),
            'StandardErrorPath': str(state / 'scheduler.stderr.log')}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('run', 'launchagent'))
    parser.add_argument('--config', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'launchagent':
            sys.stdout.buffer.write(plistlib.dumps(launchagent(load_config(args.config), args.config)))
            return 0
        result = run_once(args.config)
        print(json.dumps({'status': result['status'], 'observed_at': result['observed_at'],
                          'sessions': result['discovery']['sessions'], 'prs_refreshed': result['prs_refreshed'],
                          'gaps': len(result['gaps'])}))
        return 0 if result['status'] == 'complete' else 1
    except (pilot.Refusal, OSError, ValueError, TypeError, KeyError) as exc:
        print('traceability automation: refused (%s)' % type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
