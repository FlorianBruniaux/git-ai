#!/usr/bin/env python3
"""Prepare and verify an inert, durable macOS collector installation. Never load it."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import sys
import tempfile

if __package__:
    from . import automation as auto
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from local_traceability import automation as auto

FILES = ('scripts/local_traceability/__init__.py',
         'scripts/local_traceability/automation.py',
         'scripts/local_traceability/pilot.py',
         'scripts/local_traceability/installation.py',
         'scripts/contribution_preflight.py')


def fingerprint(path, limit=64 * 1024 * 1024):
    path = auto.checked_path(str(path))
    return hashlib.sha256(auto.pilot.regular_bytes(path, limit)).hexdigest()


def private_directory(path):
    path = auto.checked_path(str(path), exists=False)
    if not path.parent.exists():
        private_directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir() or path.stat().st_mode & 0o077:
        raise auto.pilot.Refusal('installation directories must be private')
    return path


def check_layout(root, config, policy):
    root = auto.checked_path(str(root))
    if root.stat().st_mode & 0o077 or '.codex/worktrees' in root.as_posix():
        raise auto.pilot.Refusal('private durable installation root required')
    if Path(config) != root / 'config.json' or Path(policy) != root / 'collector-boundary.sb':
        raise auto.pilot.Refusal('configuration and explicit boundary must belong to installation')
    cfg = auto.load_config(config)
    state = Path(cfg['state_dir'])
    if root / 'states' not in state.parents:
        raise auto.pilot.Refusal('state must have a durable installation namespace')
    excludes = [Path(p) for p in cfg['exclude_roots']]
    for project in cfg['projects']:
        repo = Path(project['path'])
        if (root / 'checkouts' not in repo.parents or not (repo / '.git').is_dir()
                or os.path.lexists(repo / '.git/commondir')):
            raise auto.pilot.Refusal('independent durable checkouts required; no managed worktrees')
        auto.checked_repository(str(repo), excludes)
        for receipts in project['receipt_roots']:
            if state not in Path(receipts).parents:
                raise auto.pilot.Refusal('receipt roots must remain in the configured state')
    fingerprint(policy, 65536)  # Existing reviewed boundary, never generated or weakened here.
    return cfg


def immutable_file(path, content, staging):
    """Publish a complete file exclusively, never replace an existing preimage."""
    auto.checked_path(str(path), exists=False)
    if path.exists():
        if auto.pilot.regular_bytes(path, 8 * 1024 * 1024) != content:
            raise auto.pilot.Refusal('immutable installation file changed')
        return
    # A kill may leave this file. Keep it outside the verified runtime tree so
    # another preparation can resume without deleting somebody else's preimage.
    fd, temporary = tempfile.mkstemp(prefix='.prepare-', dir=staging)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        # A concurrent preparation cannot replace a different existing file.
        try:
            os.link(temporary, path)
        except FileExistsError:
            if auto.pilot.regular_bytes(path, 8 * 1024 * 1024) != content:
                raise auto.pilot.Refusal('installation publication race')
    finally:
        os.unlink(temporary)


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, indent=2) + '\n').encode()


def prepare(root, config, policy):
    root, config, policy = map(Path, (root, config, policy))
    cfg = check_layout(root, config, policy)
    source = Path(__file__).resolve().parents[2]
    contents = {name: auto.pilot.regular_bytes(source / name, 8 * 1024 * 1024) for name in FILES}
    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in contents.items()}
    staging = private_directory(root / 'staging')
    runtime = private_directory(private_directory(root / 'releases') / auto.pilot.digest(hashes))
    for name, content in contents.items():
        target = runtime / name
        private_directory(target.parent)
        immutable_file(target, content, staging)
    python = Path(sys.executable).resolve()
    log_dir = private_directory(root / 'state')
    plist = plistlib.dumps(auto.launchagent(cfg, config, runtime=runtime, python=python,
                                           policy=policy, log_dir=log_dir))
    bindings = {str(path): fingerprint(path) for path in (config, policy, python, Path(cfg['github_cli']), Path('/usr/bin/git'))}
    data = {'schema': 1, 'root': str(root), 'runtime': str(runtime), 'files': hashes,
            'bindings': bindings, 'plist_sha256': hashlib.sha256(plist).hexdigest()}
    bundle = private_directory(private_directory(root / 'installations') / auto.pilot.digest(data))
    data['plist'] = str(bundle / 'launchagent.plist')
    immutable_file(bundle / 'launchagent.plist', plist, staging)
    manifest = bundle / 'manifest.json'
    immutable_file(manifest, json_bytes(data), staging)
    verify(manifest)
    return manifest


def verify(manifest):
    manifest = auto.checked_path(str(manifest))
    data = auto.pilot.strict_json(auto.pilot.regular_bytes(manifest, 65536))
    fields = {'schema', 'root', 'runtime', 'files', 'bindings', 'plist_sha256', 'plist'}
    if (not isinstance(data, dict) or set(data) != fields or type(data['schema']) is not int
            or data['schema'] != 1 or not isinstance(data['files'], dict)
            or set(data['files']) != set(FILES) or not isinstance(data['bindings'], dict)
            or len(data['bindings']) > 5):
        raise auto.pilot.Refusal('invalid installation manifest')
    root, runtime = Path(data['root']), Path(data['runtime'])
    if runtime != root / 'releases' / auto.pilot.digest(data['files']):
        raise auto.pilot.Refusal('runtime identity mismatch')
    identity = {key: value for key, value in data.items() if key != 'plist'}
    bundle = root / 'installations' / auto.pilot.digest(identity)
    if manifest != bundle / 'manifest.json' or Path(data['plist']) != bundle / 'launchagent.plist':
        raise auto.pilot.Refusal('installation identity mismatch')
    cfg = check_layout(root, root / 'config.json', root / 'collector-boundary.sb')
    python = str(Path(sys.executable).resolve())
    required = {str(root / 'config.json'), str(root / 'collector-boundary.sb'),
                python, cfg['github_cli'], '/usr/bin/git'}
    if set(data['bindings']) != required:
        raise auto.pilot.Refusal('incomplete installation bindings')
    for path, digest in data['bindings'].items():
        if fingerprint(path) != digest:
            raise auto.pilot.Refusal('installation binding changed')
    for name, digest in data['files'].items():
        if fingerprint(runtime / name, 8 * 1024 * 1024) != digest:
            raise auto.pilot.Refusal('runtime file changed')
    # Refuse extra importable code as well as changes to the expected files.
    expected_tree = {
        runtime: {'scripts'}, runtime / 'scripts': {'local_traceability', 'contribution_preflight.py'},
        runtime / 'scripts/local_traceability': {Path(name).name for name in FILES if '/local_traceability/' in name}}
    for directory, expected_names in expected_tree.items():
        names = set()
        for entry in directory.iterdir():
            names.add(entry.name)
            if len(names) > len(expected_names) or entry.is_symlink():
                raise auto.pilot.Refusal('unexpected runtime entry')
        if names != expected_names:
            raise auto.pilot.Refusal('incomplete runtime tree')
    raw = auto.pilot.regular_bytes(bundle / 'launchagent.plist', 65536)
    plist = plistlib.loads(raw)
    if hashlib.sha256(raw).hexdigest() != data['plist_sha256']:
        raise auto.pilot.Refusal('incomplete installation bindings')
    expected = auto.launchagent(cfg, root / 'config.json', runtime=runtime, python=python,
                               policy=root / 'collector-boundary.sb', log_dir=root / 'state')
    if plist != expected:
        raise auto.pilot.Refusal('unexpected service definition')
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    prep = sub.add_parser('prepare')
    prep.add_argument('--root', type=Path, required=True)
    check = sub.add_parser('verify')
    check.add_argument('--manifest', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'prepare':
            path = prepare(args.root, args.root / 'config.json', args.root / 'collector-boundary.sb')
            print(json.dumps({'manifest': str(path), 'service_loaded': False}))
        else:
            verify(args.manifest)
            print(json.dumps({'verified': True, 'service_loaded': False}))
        return 0
    except (auto.pilot.Refusal, OSError, ValueError, TypeError, KeyError):
        print('traceability installation: refused', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
