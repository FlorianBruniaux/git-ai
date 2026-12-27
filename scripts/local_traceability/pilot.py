#!/usr/bin/env python3
"""Read-only source adapters and an explicit, private local metadata ledger.

No hooks, daemon changes, network calls, model calls, raw transcripts or guessed
session/commit links. All outputs describe observations, not authenticated origin.
"""
import argparse
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

VERSION = 1
OID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})\Z')
SAFE = re.compile(r'[A-Za-z0-9._:/@+\-]{1,256}\Z')
COUNTERS = ('input', 'output', 'cache_read', 'cache_write', 'total')
SNAPSHOT_POLICIES = ('inert', 'effective_config')
MAX_BYTES = 32 * 1024 * 1024
OWNER = Path(__file__).resolve().parents[1]


class Refusal(Exception):
    """An incomplete/invalid input must not publish a new successful import."""


def regular_bytes(path, limit):
    """Bounded nonblocking read of one stable regular file, without symlinks."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise Refusal('bounded regular file required')
        blocks, size = [], 0
        while True:
            block = os.read(fd, min(65536, limit + 1 - size))
            if not block:
                break
            blocks.append(block)
            size += len(block)
            if size > limit:
                raise Refusal('file byte cap reached')
        after = os.fstat(fd)
        current = os.stat(path, follow_symlinks=False)
        identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if identity(before) != identity(after) or identity(after) != identity(current):
            raise Refusal('file changed while reading')
        return b''.join(blocks)
    finally:
        os.close(fd)


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else encoded(value).encode()).hexdigest()


def identifier(value):
    if not isinstance(value, str) or not SAFE.fullmatch(value) or re.search(r'(?:sk-|gh[pousr]_|Bearer)', value):
        raise Refusal('invalid metadata identifier')
    return value


def integer(value, nullable=False):
    if value is None and nullable:
        return None
    if type(value) is not int or value < 0 or value > 2**63 - 1:
        raise Refusal('invalid nonnegative counter')
    return value


def oid(value):
    if not isinstance(value, str) or not OID.fullmatch(value):
        raise Refusal('full Git object identity required')
    return value


def strict_json(data):
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise Refusal('duplicate JSON key')
            out[k] = v
        return out
    try:
        return json.loads(data, object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(Refusal('non-finite JSON')))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise Refusal('invalid JSON') from exc


def remote_key(value):
    """Exact host/path identity; normalize protocol forms, never substring-match."""
    if not isinstance(value, str) or not value or len(value) > 4096:
        return None
    if '://' not in value:
        m = re.fullmatch(r'(?:[^/@:]+@)?([^/:]+):(.+)', value)
        if not m:
            return None
        host, path = m.groups()
    else:
        try:
            parsed = urlsplit(value)
            if parsed.scheme not in ('http', 'https', 'ssh', 'git') or not parsed.hostname:
                return None
            host, path = parsed.hostname, parsed.path
            # A non-default SSH endpoint is distinct from the ordinary endpoint.
            if parsed.port and parsed.port not in (22, 80, 443):
                host += ':' + str(parsed.port)
        except ValueError:
            return None
    path = path.strip('/')
    if path.endswith('.git'):
        path = path[:-4]
    return digest([host.lower(), path]) if path else None


def bounded(command, cwd=None, input_data=b'', max_bytes=MAX_BYTES, timeout=30, env=None,
            allow_failure=False, combined=False):
    """Finite pipe reads, process-group timeout, no shell and no stderr payload."""
    if len(input_data) > 1024 * 1024:
        raise Refusal('subprocess input budget reached')
    with tempfile.TemporaryFile() as request:
        request.write(input_data)
        request.seek(0)
        return _bounded(command, cwd, request, max_bytes, timeout, env, allow_failure, combined)


def _bounded(command, cwd, request, max_bytes, timeout, env, allow_failure, combined):
    with subprocess.Popen(command, cwd=cwd, env=env, stdin=request,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT if combined else subprocess.PIPE,
                          start_new_session=True) as proc:
        try:
            sel = selectors.DefaultSelector()
            sel.register(proc.stdout, selectors.EVENT_READ, 'out')
            if proc.stderr:
                sel.register(proc.stderr, selectors.EVENT_READ, 'err')
            chunks, total, start = [], 0, time.monotonic()
            while sel.get_map():
                if time.monotonic() - start > timeout:
                    raise Refusal('subprocess time budget reached')
                for key, _ in sel.select(0.1):
                    block = os.read(key.fileobj.fileno(), 65536)
                    if not block:
                        sel.unregister(key.fileobj)
                        continue
                    total += len(block)
                    if total > max_bytes:
                        raise Refusal('subprocess byte budget reached')
                    if key.data == 'out':
                        chunks.append(block)
            sel.close()
            code = proc.wait(timeout=max(0.1, timeout - (time.monotonic() - start)))
            if code and not allow_failure:
                raise Refusal('subprocess failed (exit %d)' % code)
            out=b''.join(chunks)
            return (code,out) if allow_failure else out
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refusal('subprocess unavailable') from exc
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


def git_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TRACE2_EVENT='0', GIT_TRACE2='0', GIT_TRACE2_PERF='0',
               GIT_NO_LAZY_FETCH='1', GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0',
               GIT_ATTR_NOSYSTEM='1', GIT_NO_REPLACE_OBJECTS='1', GIT_PAGER='cat', LC_ALL='C')
    return env


def git_read(repo, args, git='/usr/bin/git', data=b'', effective_config=False):
    if not Path(git).is_absolute():
        raise Refusal('select an absolute Git executable')
    env=git_env()
    if effective_config:
        # Match the owning harness's ignore rules, preserving only configuration
        # selection. Executable Git features remain neutralized by fixed flags.
        env.pop('GIT_CONFIG_NOSYSTEM',None)
        env.pop('GIT_CONFIG_GLOBAL',None)
        env.update({k:v for k,v in os.environ.items() if k.startswith('GIT_CONFIG_')})
    return bounded([str(git), '-c', 'core.hooksPath=/dev/null',
                    '-c', 'core.fsmonitor=false', '-c', 'core.untrackedCache=false',
                    '-c', 'protocol.allow=never', '-C', str(repo), *args],
                   input_data=data, env=env)


def repository_paths(repo, git='/usr/bin/git', effective_config=False):
    raw=git_read(repo,['rev-parse','--path-format=absolute','--git-common-dir','--show-toplevel'],git,
                 effective_config=effective_config)
    paths=raw.splitlines()
    if len(paths)!=2:
        raise Refusal('repository paths with line separators are unsupported')
    common,worktree=[Path(os.fsdecode(p)).resolve() for p in paths]
    if not common.is_absolute() or not worktree.is_absolute():
        raise Refusal('absolute repository identities required')
    return common,worktree


def commit_is_clean(repo, snapshot_policy='inert'):
    effective=snapshot_policy=='effective_config'
    if repository_paths(repo,effective_config=effective)[1]!=Path(repo).resolve():
        raise Refusal('effective worktree differs from the selected checkout')
    # Status alone can hide a modified file through either of these index flags.
    entries=git_read(repo,['ls-files','-v','-z'],effective_config=effective).split(b'\0')
    if any(entry and (entry[:1].islower() or entry[:1]==b'S') for entry in entries):
        return False
    return not git_read(repo,['status','--porcelain=v1','--untracked-files=normal'],effective_config=effective)


def read_notes(repo, git, max_commits):
    if type(max_commits) is not int or not 1 <= max_commits <= 2000:
        raise Refusal('commit cap must be 1..2000')
    raw = git_read(repo, ['log', '--no-show-signature', '-%d' % (max_commits + 1), '--format=%H'], git)
    commits = [oid(x) for x in raw.decode('ascii').splitlines()]
    capped = len(commits) > max_commits
    commits = commits[:max_commits]
    common,worktree=repository_paths(repo,git)
    family = digest(os.fsencode(str(common)))
    remotes = git_read(repo, ['config', '--local', '--null', '--list'], git)
    keys = set()
    for line in remotes.split(b'\0'):
        key, sep, value = line.partition(b'\n')
        if sep and key.startswith(b'remote.') and key.endswith(b'.url'):
            k = remote_key(os.fsdecode(value))
            if k:
                keys.add(k)
    refs = git_read(repo, ['for-each-ref', '--format=%(objectname)', 'refs/notes/ai'], git).decode().splitlines()
    mapping = {}
    if refs:
        raw = git_read(repo, ['notes', '--ref=ai', 'list'], git)
        for line in raw.decode('ascii').splitlines():
            note, commit = line.split()
            mapping[oid(commit)] = oid(note)
    selected = list(dict.fromkeys(mapping[c] for c in commits if c in mapping))
    blobs = {}
    if selected:
        raw = git_read(repo, ['cat-file', '--batch'], git, ('\n'.join(selected) + '\n').encode())
        pos = 0
        for expected in selected:
            end = raw.find(b'\n', pos)
            fields = raw[pos:end].decode('ascii').split()
            if len(fields) != 3 or fields[0] != expected or fields[1] != 'blob':
                raise Refusal('unexpected batch object')
            size = int(fields[2])
            if size > 2 * 1024 * 1024 or len(raw) < end + size + 2:
                raise Refusal('note size budget reached or truncated object')
            blobs[expected] = raw[end + 1:end + 1 + size]
            pos = end + size + 2
        if pos != len(raw):
            raise Refusal('unexpected trailing batch data')
    results = []
    for commit in commits:
        note = mapping.get(commit)
        state, agents = 'absent', []
        if note:
            state = 'readable_metadata'
            try:
                content = blobs[note]
                parts = content.split(b'\n---\n', 1) if not content.startswith(b'---\n') else [b'', content[4:]]
                if len(parts) != 2:
                    raise Refusal('missing note metadata divider')
                meta = strict_json(parts[1])
                if meta.get('schema_version') != 'authorship/3.0.0':
                    raise Refusal('unsupported note schema')
                for group in ('prompts', 'sessions'):
                    records = meta.get(group, {})
                    if not isinstance(records, dict):
                        raise Refusal('invalid note sessions')
                    for record in records.values():
                        a = record['agent_id']
                        agents.append({'tool': identifier(a['tool']), 'native_id': identifier(a['id']),
                                       'model': identifier(a['model'])})
                agents = [strict_json(x) for x in sorted(set(encoded(a) for a in agents))]
            except (Refusal, KeyError, TypeError, AttributeError):
                state, agents = 'malformed', []
        results.append({'commit': commit, 'note_oid': note, 'note_state': state, 'agents': agents})
    # Detect a note ref changing while the batch is read.
    if refs != git_read(repo, ['for-each-ref', '--format=%(objectname)', 'refs/notes/ai'], git).decode().splitlines():
        raise Refusal('notes changed during observation')
    if git_read(repo,['rev-parse','HEAD'],git).decode().strip() != commits[0]:
        raise Refusal('HEAD changed during observation')
    return {'family': family, 'worktree':digest(os.fsencode(str(worktree))),
            'remotes': sorted(keys), 'head': commits[0],
            'history_capped': capped, 'commits': results}


@contextmanager
def readonly(path):
    path = Path(path).resolve(strict=True)
    c = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)
    started = time.monotonic()
    c.set_progress_handler(lambda: int(time.monotonic() - started > 20), 10000)
    try:
        c.execute('PRAGMA query_only=ON')
        c.execute('BEGIN')
        yield c
    finally:
        c.close()


def read_usage(path, source_id, selected, since, max_entries, allowed_remotes=None):
    if type(max_entries) is not int or not 1 <= max_entries <= 1000000:
        raise Refusal('entry cap must be 1..1000000')
    selected = [identifier(s) for s in selected]
    if len(selected) > 500:
        raise Refusal('session selection cap reached')
    sessions, entries = {}, []
    with readonly(path) as c:
        if c.execute('SELECT MAX(version) FROM schema_version').fetchone()[0] != 5:
            raise Refusal('unqualified Git AI source schema')
        clause = ' AND session_id IN (%s)' % ','.join('?' for _ in selected) if selected else ''
        rows = c.execute('SELECT session_id,tool,external_session_id,external_parent_session_id,repo_url,processing_errors '
                         'FROM tracked_files WHERE 1=1' + clause, selected)
        for n, (sid, tool, native, parent, remote, errors) in enumerate(rows):
            if n >= 100000:
                raise Refusal('tracked file cap reached')
            key = (identifier(tool), identifier(sid))
            s = sessions.setdefault(key, {'native': set(), 'parents': set(), 'remotes': set(), 'errors': 0})
            if native:
                s['native'].add(identifier(native))
            if parent:
                s['parents'].add(identifier(parent))
            r = remote_key(remote)
            if allowed_remotes is not None and remote is not None and (r is None or r not in allowed_remotes):
                raise Refusal('raw session repository association is outside the allowed scope')
            if r:
                s['remotes'].add(r)
            s['errors'] += integer(errors or 0)
        tool_by_sid = {}
        for tool,sid in sessions:
            tool_by_sid.setdefault(sid,set()).add(tool)
        rows = c.execute('SELECT session_id,entry_key,model,bucket_ts,input_tokens,output_tokens,cache_read_tokens,'
                         'cache_write_tokens,cache_write_1h_tokens,reasoning_output_tokens,total_tokens '
                         'FROM usage_entries WHERE bucket_ts>=?' + clause, [since, *selected])
        for n, row in enumerate(rows):
            if n >= max_entries:
                raise Refusal('usage entry cap reached')
            sid, entry, model, ts, inp, out, read, write, hour, reasoning, total = row
            tools = list(tool_by_sid.get(sid,()))
            if len(tools) != 1:
                raise Refusal('usage entry has missing or ambiguous tool namespace')
            values = [integer(v, nullable=True) for v in (inp, out, read, write, total)]
            integer(hour, nullable=True); integer(reasoning, nullable=True)
            if None not in values and sum(values[:4]) != total:
                raise Refusal('token category conservation failed')
            if hour is not None and write is not None and hour > write:
                raise Refusal('cache subcategory exceeds parent')
            if reasoning is not None and out is not None and reasoning > out:
                raise Refusal('reasoning subcategory exceeds output')
            e = {'source': source_id, 'tool': tools[0], 'internal_id': sid,
                 'entry': digest([sid, str(entry)]), 'model': identifier(model),
                 'timestamp': integer(ts), **dict(zip(COUNTERS, values))}
            entries.append(e)
    projected = []
    for (tool, sid), s in sessions.items():
        if allowed_remotes is not None and (not s['remotes'] or not s['remotes'].issubset(allowed_remotes)):
            raise Refusal('session repository scope changed during discovery')
        projected.append({'source': source_id, 'tool': tool, 'internal_id': sid,
                          'native_id': next(iter(s['native'])) if len(s['native']) == 1 else None,
                          'identity_state': 'single' if len(s['native']) == 1 else 'ambiguous_or_missing',
                          'parent_native_id': next(iter(s['parents'])) if len(s['parents']) == 1 else None,
                          'parent_state': 'multiple' if len(s['parents']) > 1 else 'single_or_absent',
                          'repository_state': ('none' if not s['remotes'] else 'single' if len(s['remotes']) == 1 else 'multiple'),
                          'remotes': sorted(s['remotes']), 'processing_errors': s['errors']})
    return projected, entries


SCHEMA = '''
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE facts(kind TEXT,key TEXT,payload TEXT NOT NULL,observed INTEGER NOT NULL,
 PRIMARY KEY(kind,key));
CREATE TABLE revisions(kind TEXT,key TEXT,payload TEXT NOT NULL,observed INTEGER NOT NULL);
CREATE TABLE seen(key TEXT PRIMARY KEY,batch TEXT NOT NULL);
'''


@contextmanager
def ledger_write(path):
    path = Path(path)
    if path.is_symlink():
        raise Refusal('ledger symlink refused')
    new = not path.exists()
    if new:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    elif path.stat().st_mode & 0o077:
        raise Refusal('existing ledger must be private (0600)')
    c = sqlite3.connect(path, timeout=3)
    try:
        if new:
            c.executescript(SCHEMA)
            c.execute('INSERT INTO meta VALUES(?,?)', ('schema', str(VERSION)))
            c.commit()
        if c.execute("SELECT value FROM meta WHERE key='schema'").fetchone() != (str(VERSION),):
            raise Refusal('unsupported ledger schema')
        with c:
            yield c
    finally:
        c.close()


def put(c, kind, key, payload, now):
    value = encoded(payload)
    old = c.execute('SELECT payload,observed FROM facts WHERE kind=? AND key=?', (kind,key)).fetchone()
    if old and old[0] != value:
        c.execute('INSERT INTO revisions VALUES(?,?,?,?)', (kind,key,*old))
    c.execute('INSERT OR REPLACE INTO facts VALUES(?,?,?,?)', (kind,key,value,now))


def collect(ledger, source_db, source_id, repo, git='/usr/bin/git', selected=(),
            since=None, max_entries=500000, max_commits=200, allowed_remotes=None):
    source_id = identifier(source_id)
    if Path(ledger).resolve() == Path(source_db).resolve():
        raise Refusal('source cannot be the output ledger')
    now = int(time.time())
    batch = digest([source_id,time.time_ns()])
    since = now - 30 * 86400 if since is None else integer(since)
    try:
        sessions, entries = read_usage(source_db, source_id, selected, since, max_entries, allowed_remotes)
        notes = read_notes(repo, git, max_commits)
    except (OSError, sqlite3.Error, UnicodeError, ValueError) as exc:
        raise Refusal('source observation failed; previous import retained') from exc
    with ledger_write(ledger) as c:
        fingerprint = digest(os.fsencode(str(Path(source_db).resolve())))
        for row in c.execute("SELECT key,payload FROM facts WHERE kind='source'"):
            old_identity = strict_json(row[1]).get('database_identity')
            if row[0] == source_id and old_identity != fingerprint:
                raise Refusal('source identity cannot be rebound to another database')
            if row[0] != source_id and old_identity == fingerprint:
                raise Refusal('database already registered under another source identity')
        # A copied DB has a different path but the same sessions. Source labels
        # are not evidence of independence and must not make these charges add.
        native={(s['tool'],s['native_id']) for s in sessions if s['native_id']}
        internal={(s['tool'],s['internal_id']) for s in sessions}
        for (payload,) in c.execute("SELECT payload FROM facts WHERE kind='session'"):
            previous=strict_json(payload)
            if previous['source']!=source_id and (
                    (previous['tool'],previous['native_id']) in native or
                    (previous['tool'],previous['internal_id']) in internal):
                raise Refusal('overlapping source sessions require explicit reconciliation')
        for s in sessions:
            put(c, 'session', digest([source_id,s['tool'],s['internal_id']]), s, now)
        for e in entries:
            key = digest([source_id,e['tool'],e['entry']])
            put(c, 'usage', key, e, now)
            c.execute('INSERT OR REPLACE INTO seen VALUES(?,?)',(key,batch))
        for commit in notes['commits']:
            put(c, 'commit', digest([notes['family'],commit['commit']]),
                dict(commit,family=notes['family'],remotes=notes['remotes']), now)
        put(c, 'repository', notes['worktree'], {k:v for k,v in notes.items() if k != 'commits'}, now)
        put(c, 'source', source_id, {'source':source_id,'since':since,
                                    'database_identity':fingerprint,'batch':batch,
                                    'selected_sessions':list(selected), 'entries_observed':len(entries),
                                    'semantics':'Git AI recorded counters; Codex cache writes require separate qualification'}, now)
    return {'sessions':len(sessions),'entries':len(entries),'commits':len(notes['commits']),
            'history_capped':notes['history_capped']}


def pr_observation(number, repository, base, head, commits, synthetic=False, state='open', checks=()):
    number = integer(number)
    if not number or state not in ('open','closed','merged') or len(commits)>2000:
        raise Refusal('invalid PR observation')
    remote = remote_key(repository)
    if remote is None:
        raise Refusal('PR repository identity missing')
    return {'number':number,'remote':remote,'base':oid(base),'head':oid(head),
            'commits':sorted(set(oid(x) for x in commits)), 'synthetic':bool(synthetic),
            'state':state,'checks':[{'name':identifier(x['name']),
                                     'state':identifier(x['state']), 'sha':oid(x['sha'])} for x in checks]}


def import_pr(ledger, observation):
    # Revalidate and project; do not retain arbitrary fields from an API payload.
    keys = {'number','remote','base','head','commits','synthetic','state','checks'}
    if set(observation) != keys or not re.fullmatch('[0-9a-f]{64}',observation['remote']):
        raise Refusal('invalid normalized PR observation')
    if (not integer(observation['number']) or type(observation['synthetic']) is not bool or
            observation['state'] not in ('open','closed','merged') or
            not isinstance(observation['commits'],list) or len(observation['commits'])>2000 or
            not isinstance(observation['checks'],list) or len(observation['checks'])>1000):
        raise Refusal('invalid normalized PR metadata')
    oid(observation['base']);oid(observation['head'])
    for x in observation['commits']:
        oid(x)
    if len(set(observation['commits']))!=len(observation['commits']):
        raise Refusal('duplicate PR commit identity')
    for check in observation['checks']:
        if not isinstance(check,dict) or set(check)!={'name','state','sha'}:
            raise Refusal('unexpected check fields')
        identifier(check['name']);identifier(check['state']);oid(check['sha'])
    if observation['head'] not in observation['commits']:
        raise Refusal('PR head missing from complete commit observation')
    with ledger_write(ledger) as c:
        put(c,'pr',digest([observation['remote'],observation['number']]),observation,int(time.time()))


def github_observation(pr_path, commits_path):
    def load(path):
        if Path(path).stat().st_size>MAX_BYTES:
            raise Refusal('API snapshot byte cap reached')
        return strict_json(Path(path).read_bytes())
    p, commits = load(pr_path), load(commits_path)
    if isinstance(commits,dict) or not isinstance(commits,list) or len(commits)>=100:
        raise Refusal('require one complete GitHub commit page with fewer than 100 commits')
    if len(commits)!=p.get('commits'):
        raise Refusal('incomplete PR commit snapshot')
    if len({oid(x['sha']) for x in commits})!=len(commits):
        raise Refusal('duplicate API commit identity')
    base = p['base']
    return pr_observation(p['number'],base['repo']['html_url'],base['sha'],p['head']['sha'],
                          [x['sha'] for x in commits],state='merged' if p.get('merged') else p['state'])


def preflight_module(snapshot_policy='inert'):
    """Load only the owning checkout's helper, with inert Git snapshot reads."""
    if snapshot_policy not in SNAPSHOT_POLICIES:
        raise Refusal('unknown snapshot policy')
    spec = importlib.util.spec_from_file_location('owned_preflight',OWNER/'contribution_preflight.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Snapshot Git reads must not activate a repository fsmonitor. Configuration
    # is hashed by an inert `git config` read with the original effective scope.
    def safe_git(target, *args):
        if args[0]=='config':
            env=dict(os.environ,GIT_TRACE2_EVENT='0',GIT_TRACE2='0',GIT_TRACE2_PERF='0',GIT_OPTIONAL_LOCKS='0')
            return bounded(['/usr/bin/git','-C',str(target),*args],env=env)
        return git_read(target,list(args),effective_config=snapshot_policy=='effective_config')
    module.git=safe_git
    return module


def import_preflight(ledger, path, repo, task):
    """Reuse code/log verification without executing version probes or aliases."""
    if Path(path).stat().st_size>4*1024*1024:
        raise Refusal('receipt byte cap reached')
    original=Path(path).read_bytes()
    data=strict_json(original)
    for step in data.get('steps',[]):
        log=Path(path).parent/step['log']
        if log.is_symlink() or log.parent!=Path(path).parent or log.stat().st_size>64*1024*1024:
            raise Refusal('receipt log unavailable or outside bounds')
    module=preflight_module('effective_config')
    # Reuse the verifier's snapshot, command plan and complete-log checks without
    # executing cargo aliases, rustup or programs selected by a receipt. Version
    # strings remain historical declarations, explicitly not re-executed here.
    expected=data['prerequisites']
    def tool_digests(selected_task,target):
        for name,cmd in [('task',selected_task),('git','git'),('cargo','cargo'),('rustc','rustc')]:
            current=module.executable(cmd,target)
            if current!=expected[name]['path'] or module.file_digest(Path(current))!=expected[name]['sha256']:
                raise ValueError('selected tool identity changed')
        return expected
    module.prerequisites=tool_digests
    try:
        module.verify(Path(path).resolve(),Path(repo).resolve(),str(task))
    except (ValueError,OSError,subprocess.SubprocessError) as exc:
        raise Refusal('preflight evidence is stale, invalid or unavailable') from exc
    clean=commit_is_clean(repo,'effective_config')
    if Path(path).read_bytes()!=original:
        raise Refusal('receipt changed during verification')
    # Only metadata; complete logs remain private at their existing location.
    payload = {'head':oid(data['after']['head']), 'receipt_digest':digest(original),
               'snapshot':data['after'], 'scope':'focused' if data['test_filters'] else 'full',
               'status':'verified_at_import', 'tests_passed':sum(s.get('tests_passed',0) or 0 for s in data['steps']),
               'commit_clean':clean,'live_tool_versions_reexecuted':False,
               'command_digest':digest([s['command'] for s in data['steps']]),
               'verified_at_ns':time.time_ns(),
               'repo_family':digest(os.fsencode(str(repository_paths(repo)[0])))}
    with ledger_write(ledger) as c:
        put(c,'validation',payload['receipt_digest'],payload,int(time.time()))


def record_test(ledger, repo, directory, command, scope='focused', timeout=300, _execute=None,
                _snapshot_policy='inert'):
    """Explicit execution, distinct from the inert collect/import commands.

    The caller selects the command. No command from a receipt is executed.
    Rust test summaries are the supported evidence format for this pilot.
    """
    if (scope not in ('focused','full') or not command or not math.isfinite(timeout) or timeout<=0 or
            (_execute is None and not 1<=timeout<=3600)):
        raise Refusal('invalid explicit test selection')
    executable=Path(command[0])
    if not executable.is_absolute() or not executable.is_file():
        raise Refusal('select an absolute executable explicitly')
    directory=Path(directory)
    directory.mkdir(mode=0o700,parents=False,exist_ok=False)
    module=preflight_module(_snapshot_policy)
    before=module.snapshot(Path(repo).resolve())
    clean_before=commit_is_clean(repo,_snapshot_policy)
    tool_digest=module.file_digest(executable)
    log=directory/'test.log'
    started=int(time.time())
    try:
        if _execute is None:
            code,out=bounded(command,cwd=repo,env=git_env(),timeout=timeout,
                             allow_failure=True,combined=True)
            with log.open('xb') as f:
                f.write(out)
            log.chmod(0o600)
            evidence=module.log_evidence(log,True)
            status='failed' if code else evidence['status']
        else:
            # Only an owning harness may supply this in-process executor. It
            # preserves that harness's environment, streaming and deadlines.
            # It is never selected by a receipt or exposed by the import CLI.
            result=_execute(log)
            code=result.get('exit_code')
            evidence=module.log_evidence(log,True)
            status=evidence['status'] if result['status']=='passed' else result['status']
    except Refusal:
        code,status,evidence=None,'blocked',{'tests_passed':0}
    after=module.snapshot(Path(repo).resolve())
    clean_after=commit_is_clean(repo,_snapshot_policy)
    if status=='passed' and (before!=after or module.file_digest(executable)!=tool_digest):
        status='changed_during_test'
    family=digest(os.fsencode(str(repository_paths(repo)[0])))
    payload={'head':oid(before['head']),'repo_family':family,'snapshot':before,
             'snapshot_after':after,'scope':scope,'status':status,'exit_code':code,
             'commit_clean':clean_before and clean_after and before==after,
             'tests_passed':evidence.get('tests_passed',0),'command_digest':digest(command),
             'executable_digest':tool_digest,'log_digest':evidence.get('sha256'),
             'started_at':started,'ended_at':int(time.time()),'kind':'explicit_local_test',
             'ended_at_ns':time.time_ns(),
             'live_tool_versions_reexecuted':False}
    if _snapshot_policy!='inert':
        payload['snapshot_policy']=_snapshot_policy
    payload['receipt_digest']=digest(payload)
    receipt=directory/'receipt.json'
    fd=os.open(receipt,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as f:
        f.write(encoded(payload))
    with ledger_write(ledger) as c:
        put(c,'validation',payload['receipt_digest'],payload,int(time.time()))
    return payload


def verification_context(repo, snapshot_policy='inert'):
    return {'snapshot':preflight_module(snapshot_policy).snapshot(Path(repo).resolve()),
            'family':digest(os.fsencode(str(repository_paths(repo)[0]))),
            'clean':commit_is_clean(repo,snapshot_policy),'snapshot_policy':snapshot_policy}


def verify_test(ledger, path, repo, allow_nonpassing=False, _context=None):
    """Recheck an explicitly selected receipt and local code; never run it."""
    path=Path(path)
    original=regular_bytes(path,1024*1024)
    payload=strict_json(original)
    fields={'head','repo_family','snapshot','snapshot_after','scope','status','exit_code',
            'commit_clean','tests_passed','command_digest','executable_digest','log_digest',
            'started_at','ended_at','ended_at_ns','kind','live_tool_versions_reexecuted','receipt_digest'}
    if isinstance(payload,dict) and 'snapshot_policy' in payload:
        fields.add('snapshot_policy')
    if not isinstance(payload,dict) or set(payload)!=fields:
        raise Refusal('unexpected explicit receipt fields')
    policy=payload.get('snapshot_policy','inert')
    if policy not in SNAPSHOT_POLICIES:
        raise Refusal('unknown snapshot policy')
    for snapshot in (payload['snapshot'],payload['snapshot_after']):
        if not isinstance(snapshot,dict) or set(snapshot)!={'head','index','worktree','git_config'}:
            raise Refusal('unexpected snapshot fields')
        oid(snapshot['head'])
        for name in ('index','worktree','git_config'):
            if not isinstance(snapshot[name],str) or not re.fullmatch('[0-9a-f]{64}',snapshot[name]):
                raise Refusal('invalid snapshot digest')
    if oid(payload['head'])!=payload['snapshot']['head'] or payload['head']!=payload['snapshot_after']['head']:
        raise Refusal('receipt HEAD contradicts tested snapshots')
    for name in ('repo_family','command_digest','executable_digest','receipt_digest'):
        if not isinstance(payload[name],str) or not re.fullmatch('[0-9a-f]{64}',payload[name]):
            raise Refusal('invalid receipt digest')
    for name in ('tests_passed','started_at','ended_at','ended_at_ns'):
        integer(payload[name])
    integer(payload['exit_code'],nullable=True)
    if (payload['scope'] not in ('focused','full') or type(payload['commit_clean']) is not bool or
            payload['live_tool_versions_reexecuted'] is not False or
            payload['ended_at']<payload['started_at']):
        raise Refusal('invalid explicit receipt metadata')
    key=payload.get('receipt_digest')
    unsigned={k:v for k,v in payload.items() if k!='receipt_digest'}
    if key!=digest(unsigned) or payload.get('kind')!='explicit_local_test':
        raise Refusal('receipt digest or type mismatch')
    try:
        module=preflight_module(policy)
        context=verification_context(repo,policy) if _context is None else _context
        if context.get('snapshot_policy','inert')!=policy:
            raise Refusal('receipt and verification snapshot policies differ')
        nonpassing=allow_nonpassing and payload['status'] in ('failed','blocked','unknown','changed_during_test')
        if not nonpassing and (payload['status']!='passed' or payload['snapshot']!=payload['snapshot_after']):
            raise Refusal('receipt is not a stable passing run')
        if context['snapshot']!=payload['snapshot_after']:
            raise Refusal('tested code or configuration changed')
        if context['family']!=payload['repo_family']:
            raise Refusal('receipt belongs to another repository family')
        if payload['status']=='blocked' and nonpassing:
            if payload['exit_code'] is not None or payload['log_digest'] is not None or payload['tests_passed']:
                raise Refusal('contradictory blocked attempt')
        else:
            evidence=module.log_evidence(path.parent/'test.log',True)
            if ((not nonpassing and evidence['status']!='passed') or evidence['sha256']!=payload['log_digest'] or
                    evidence['tests_passed']!=payload['tests_passed']):
                raise Refusal('test log changed or incomplete')
        if regular_bytes(path,1024*1024)!=original:
            raise Refusal('receipt changed during verification')
        if not nonpassing and (payload['exit_code']!=0 or not payload['tests_passed']):
            raise Refusal('receipt lacks positive executed tests')
        # A declaration in a mutable file cannot promote dirty code to a commit.
        payload['commit_clean']=payload['commit_clean'] and context['clean']
        if _context is None and verification_context(repo,policy)!=context:
            raise Refusal('tested code changed during verification')
    except (Refusal,OSError,ValueError) as exc:
        if ledger is not None:
            with ledger_write(ledger) as c:
                old=c.execute("SELECT payload FROM facts WHERE kind='validation' AND key=?",(key,)).fetchone()
                if old:
                    previous=strict_json(old[0])
                    previous['status']='invalidated'
                    put(c,'validation',key,previous,int(time.time()))
        raise Refusal('test receipt no longer verifies') from exc
    payload={name:payload[name] for name in fields}
    payload['verified_at_ns']=time.time_ns()
    if ledger is not None:
        with ledger_write(ledger) as c:
            put(c,'validation',key,payload,int(time.time()))
    return {'receipt_digest':key,'status':'imported_nonpassing' if nonpassing else 'verified_at_import','head':payload['head']}


def sums(entries):
    if not entries:
        return {k:None for k in COUNTERS}
    return {k:sum(e[k] for e in entries) if all(e[k] is not None for e in entries) else None for k in COUNTERS}


def report(ledger, days=30, as_of=None):
    if days not in (7,15,30):
        raise Refusal('report window must be 7, 15 or 30 days')
    now = int(time.time())
    end = now if as_of is None else integer(as_of)
    if end > now:
        raise Refusal('future report window refused')
    with readonly(ledger) as c:
        facts = {}
        for kind,key,payload,observed in c.execute('SELECT kind,key,payload,observed FROM facts'):
            facts.setdefault(kind,[]).append(dict(strict_json(payload),observed_at=observed))
        revisions = dict(c.execute('SELECT kind,COUNT(*) FROM revisions GROUP BY kind'))
        seen = dict(c.execute('SELECT key,batch FROM seen'))
    sessions = facts.get('session',[])
    entries = [e for e in facts.get('usage',[]) if end-days*86400 <= e['timestamp'] <= end]
    missing = 0
    for source in facts.get('source',[]):
        for e in entries:
            if (e['source']==source['source'] and e['timestamp']>=source['since'] and
                    (not source['selected_sessions'] or e['internal_id'] in source['selected_sessions'])):
                missing += seen.get(digest([e['source'],e['tool'],e['entry']])) != source['batch']
    lookup = {}
    for s in sessions:
        if s['native_id']:
            lookup.setdefault((s['tool'],s['native_id']),[]).append(s)
    commits = []
    for item in facts.get('commit',[]):
        links = []
        for agent in item['agents']:
            found = lookup.get((agent['tool'],agent['native_id']),[])
            state = 'exact_native_id' if len(found)==1 else 'unresolved' if not found else 'ambiguous'
            links.append(dict(agent,state=state,session_keys=[digest([s['source'],s['tool'],s['internal_id']]) for s in found]))
        commits.append({k:v for k,v in dict(item,links=links).items() if k!='agents'})
    pr_sessions = []
    prs = facts.get('pr',[])
    for p in prs:
        keys = set()
        for co in commits:
            if p['remote'] in co['remotes'] and co['commit'] in p['commits']:
                for link in co['links']:
                    if link['state']=='exact_native_id':
                        keys.update(link['session_keys'])
        pr_sessions.append(keys)
    for p,keys in zip(prs,pr_sessions):
        usage = [e for e in entries if digest([e['source'],e['tool'],e['internal_id']]) in keys]
        shared = any(keys & other for other in pr_sessions if other is not keys)
        p['tokens'] = sums(usage)
        p['allocation'] = 'shared_session_usage' if shared else 'linked_session_usage_not_exact_pr_cost'
        p['linked_sessions'] = len(keys)
        matches = [v for v in facts.get('validation',[]) if v['head']==p['head'] and
                   any(v['repo_family']==co['family'] and p['remote'] in co['remotes'] for co in commits)]
        latest={}
        for v in sorted(matches,key=lambda v:v.get('ended_at_ns',v.get('verified_at_ns',0))):
            latest[(v.get('kind','preflight'),v['scope'],v['command_digest'])]=v
        current=list(latest.values())
        passing=[v for v in current if v['status'] in ('passed','verified_at_import')]
        unsuccessful=any(v['status'] not in ('passed','verified_at_import') for v in current)
        p['validation_state'] = ('verified_at_import' if any(v['commit_clean'] for v in passing)
                                 else 'worktree_only' if passing else 'not_passed' if matches else 'not_observed')
        if unsuccessful:
            p['validation_state']='not_passed'
        p['validations'] = matches
    return {'schema':VERSION,'generated_at':now,'window_days':days,'window_as_of':end,
            'historical_replay':as_of is not None,'provenance_authenticated':False,
            'tokens':sums(entries),'sessions':sessions,'commits':commits,'prs':prs,
            'sources':facts.get('source',[]),'repositories':facts.get('repository',[]),
            'coverage':{'usage_revisions':revisions.get('usage',0),'note_revisions':revisions.get('commit',0),
                        'unknown_counter_entries':sum(any(e[k] is None for k in COUNTERS) for e in entries),
                        'entries':len(entries),'sessions_without_repository':sum(s['repository_state']=='none' for s in sessions),
                        'entries_missing_latest_scan':missing,
                        'sessions_with_processing_errors':sum(s['processing_errors']>0 for s in sessions)},
            'limits':['Observed sessions only; discovery completeness is not established.',
                      'Recorded zero cache writes in Codex are not independently qualified.',
                      'No local-model or Copilot coverage is claimed.',
                      'Tests were verified at import, not continuously rechecked.']}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command',required=True)
    col = sub.add_parser('collect')
    col.add_argument('--ledger',type=Path,required=True)
    col.add_argument('--source-db',type=Path,required=True)
    col.add_argument('--source-id',required=True)
    col.add_argument('--repo',type=Path,required=True)
    col.add_argument('--session',action='append',default=[])
    col.add_argument('--since',type=int)
    col.add_argument('--max-entries',type=int,default=500000)
    col.add_argument('--max-commits',type=int,default=200)
    col.add_argument('--git',default='/usr/bin/git')
    rep = sub.add_parser('report')
    rep.add_argument('--ledger',type=Path,required=True)
    rep.add_argument('--days',type=int,choices=(7,15,30),default=30)
    rep.add_argument('--as-of',type=int,help='explicit historical window end (UTC epoch seconds)')
    pr = sub.add_parser('import-pr')
    pr.add_argument('--ledger',type=Path,required=True)
    pr.add_argument('--pr-json',type=Path,required=True)
    pr.add_argument('--commits-json',type=Path,required=True)
    val = sub.add_parser('import-preflight')
    val.add_argument('--ledger',type=Path,required=True)
    val.add_argument('--report',type=Path,required=True)
    val.add_argument('--repo',type=Path,required=True)
    val.add_argument('--task',type=Path,required=True)
    run=sub.add_parser('record-test',help='explicitly execute caller-selected Rust tests')
    run.add_argument('--ledger',type=Path,required=True)
    run.add_argument('--repo',type=Path,required=True)
    run.add_argument('--output-dir',type=Path,required=True)
    run.add_argument('--scope',choices=('focused','full'),default='focused')
    run.add_argument('--timeout',type=int,default=300)
    run.add_argument('argv',nargs=argparse.REMAINDER)
    check=sub.add_parser('verify-test',help='recheck explicit receipt, code and logs without execution')
    check.add_argument('--ledger',type=Path,required=True)
    check.add_argument('--repo',type=Path,required=True)
    check.add_argument('--receipt',type=Path,required=True)
    args = parser.parse_args(argv)
    try:
        if args.command=='collect':
            result = collect(args.ledger,args.source_db,args.source_id,args.repo,args.git,args.session,
                             args.since,args.max_entries,args.max_commits)
        elif args.command=='report':
            result = report(args.ledger,args.days,args.as_of)
        elif args.command=='import-pr':
            import_pr(args.ledger,github_observation(args.pr_json,args.commits_json));result={'imported':'pr'}
        elif args.command=='import-preflight':
            import_preflight(args.ledger,args.report,args.repo,args.task);result={'imported':'preflight'}
        elif args.command=='verify-test':
            result=verify_test(args.ledger,args.receipt,args.repo)
        else:
            command=args.argv[1:] if args.argv[:1]==['--'] else args.argv
            result=record_test(args.ledger,args.repo,args.output_dir,command,args.scope,args.timeout)
        print(encoded(result))
        if args.command=='record-test' and result['status']!='passed':
            return 1
        return 0
    except (Refusal,OSError,sqlite3.Error,KeyError,TypeError,ValueError) as exc:
        print('traceability: refused (%s); no new complete observation' % type(exc).__name__,file=sys.stderr)
        return 2


if __name__=='__main__':
    sys.exit(main())
