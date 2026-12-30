# Local traceability pilot

This optional Python CLI joins existing Git AI usage records, native session
identities, authorship notes, PR snapshots and test receipts. It is a local
metadata ledger, separate from the daemon and dashboard caches. It installs
nothing, changes no hooks and starts no Claude/Codex clients. It has no network
adapter. No BPI configuration or data is part of this pilot.

Python 3.9+ supports the CLI; the complete contributor harness requires Python
3.11+, Task and rustc. No additional Python package is required. This pilot is
qualified on macOS, with synthetic tests also intended for the existing Linux
harness job. Native Windows behavior is not claimed.

## Commands

Run from the checkout root. Select a personal repository and a source profile
explicitly. The following is an example, with `REPO` set to your chosen checkout:

```sh
umask 077
TRACE_WORK=$(mktemp -d /private/tmp/git-ai-trace.XXXXXX)
python3 -B scripts/local_traceability/pilot.py collect \
  --ledger "$TRACE_WORK/ledger.sqlite" \
  --source-db "$HOME/.git-ai/internal/token-usage-db" \
  --source-id mac-default --repo "$REPO"
python3 -B scripts/local_traceability/pilot.py report \
  --ledger "$TRACE_WORK/ledger.sqlite" --days 7
```

`collect` reads a SQLite transaction in `mode=ro` with `query_only=ON`. The
qualified source schema is Git AI token database version 5. It reads no
transcript database, credentials, prompts, source-file contents or free-form
session error messages. Git notes are parsed transiently and projected onto
tool, native session ID and reported model. Raw note bodies and authors are
not stored. The source database itself may retain conversations elsewhere;
this pilot neither changes that policy nor makes those copies disappear.

`--session INTERNAL_ID` may be repeated to restrict the source scan. It selects
Git AI's internal ID, not the native client UUID. `--since EPOCH_SECONDS` sets
the import cutoff; the default is 30 days. `report --days 7|15|30` chooses the
token window. `--as-of EPOCH_SECONDS` explicitly replays a historical window
and sets `historical_replay=true`; it does not describe current consumption.
Source discovery is never presented as a complete machine-wide inventory.

The source identity is bound to the selected database's resolved path digest.
Renaming that identity or pointing it at a different database is refused.
A deliberate database relocation needs an explicit migration, not another
alias that adds its counters. Separate source profiles can remain ambiguous
when they expose the same tool/native session identity.
Importing another source whose tool/native or tool/internal session identities
overlap the ledger is refused, including database copies at different paths.
Those sources need explicit reconciliation before their usage can be additive.

## Git and identity boundaries

Sessions retain source profile, tool, internal ID, native ID and parent where
available. A native note ID joins only one exact tool/native session match.
Missing and multiple matches remain unresolved and ambiguous. No timestamp,
short alias or branch-name similarity creates a link.

Repositories retain physical-family and exact normalized remote digests.
Each observed worktree has a separate identity within that physical family;
this identifies the collection checkout, not a session's unobserved historical
working directory.
Standard SSH/HTTPS forms normalize to the same host/path; non-default SSH
ports remain distinct. Forks are not merged by substring. A session with
multiple recorded repositories is marked as such. Notes and commit OIDs are
observations, not authenticated provenance or proof of the model served.

Git runs in fixed batches, never one spawn per commit. The collector disables
trace2, hooks, fsmonitor, replacement objects, prompting and lazy fetching for
its Git reads. It neither fetches notes nor changes history. Missing notes and
malformed/unsupported metadata are distinct. Readable metadata does not attest
that the full note's line attribution is valid. The selected notes ref and HEAD
are checked for observed changes; concurrent changes between observations are
not excluded by a writer lock.

Defaults are 200 commits, 500,000 usage entries, 100,000 tracked-file rows,
32 MiB subprocess output and 30 seconds per Git subprocess. Commit and entry
caps can be explicitly raised to 2,000 and 1,000,000. SQLite has a 20-second
query budget. An exceeded entry/byte/time cap refuses the import. A history
sample cap is reported as `history_capped`, not silently called complete.

## PR observations

Supply independently retrieved GitHub REST snapshots using `import-pr`:

```sh
python3 -B scripts/local_traceability/pilot.py import-pr \
  --ledger "$TRACE_WORK/ledger.sqlite" \
  --pr-json /path/to/pr.json --commits-json /path/to/commits.json
```

The input is one PR response and its complete commits page, with fewer than
100 commits. The adapter checks the advertised count and head membership;
larger/paginated PRs are refused until pagination is implemented. It stores a
strict projection, without descriptions, comments, authors or API tokens.
The snapshots remain declarations observed at import, not authenticated live
server readings. Synthetic normalized observations are explicitly marked.

One session may contribute to several commits and PRs. Each PR shows the usage
of its linked sessions, not an exact allocation of their tokens. Shared session
usage is labeled. The ledger-wide total does not sum the PR totals. A changed
PR head cannot inherit receipts for a different SHA. Remote status checks are
not treated as proof that local tests executed.

## Test evidence

`record-test` is an explicit execution command, distinct from inert collection
and import. Select an absolute trusted executable and follow the target
repository's own test instructions. This example runs focused Git AI tests
with an already selected Task binary:

```sh
python3 -B scripts/local_traceability/pilot.py record-test \
  --ledger "$TRACE_WORK/ledger.sqlite" --repo "$REPO" \
  --output-dir "$TRACE_WORK/test-attempt-1" --scope focused --timeout 600 \
  -- /absolute/path/to/task test --force TEST_FILTER=codex \
  'CARGO_TEST_ARGS=--locked --offline'
python3 -B scripts/local_traceability/pilot.py verify-test \
  --ledger "$TRACE_WORK/ledger.sqlite" --repo "$REPO" \
  --receipt "$TRACE_WORK/test-attempt-1/receipt.json"
```

The output directory must be new. Keep it outside tracked working files.
The recorder reuses the contribution helper's snapshot and complete Rust test
summary parser. It records before/after state, command/executable/log digests,
exit code, test count, scope and whether the checkout was clean. It preserves
failed and blocked attempts; a zero exit without nonzero complete Rust test
summaries is unknown. A non-passing `record-test` exits 1. Collection/verification
refusals exit 2. Scope is caller-declared and retained; a focused run is not
full-suite evidence. This CLI currently does not parse Python test summaries.

`verify-test` rechecks the selected receipt, current snapshot and complete log,
without executing its recorded command. A changed log or code invalidates an
existing receipt in the ledger. A worktree-only result cannot become evidence
for the clean commit alone. Within each command/scope, the latest observed
attempt supersedes the earlier one for the summary; all attempts remain visible.
Results are observations at execution/import/verification time, not continuous
checks or a merge authorization. Toolchain version strings are not re-probed.
A clean-commit qualification also refuses index entries marked assume-unchanged
or skip-worktree, since an empty status can otherwise hide changed files. Their
test results remain usable as worktree-only observations.

Existing contribution preflight receipts can be imported with `import-preflight
--ledger PATH --report PATH --repo PATH --task ABSOLUTE_TASK`. The owning helper
checks snapshots, command plans and complete log digests. The adapter neutralizes
fsmonitor and checks selected executable hashes without executing version probes,
Cargo aliases or rustup. Historical version strings are retained as declarations,
not independently revalidated live versions. Unavailable or changed tools,
stale inputs and receipts changing during verification are refused.

## Counters, persistence and limits

Counters retain input, output, cache read, cache write and total separately.
Subcategories are checked but not added a second time. Revisions replace the
current charge and retain prior projections for audit. Null remains unknown;
negative or non-integral counters are refused. Recorded Codex cache-write zeros
are not independently qualified and must not be interpreted as measured absence
of writes. No invoice, subscription-quota or productivity claim is made.

The ledger uses a versioned SQLite schema and mode 0600. It keeps metadata and
counter revisions; it has no automatic purge. A source scan that no longer sees
an imported entry reports a coverage gap instead of deleting historical usage
or publishing fresh zero. Imports are atomic after source observations succeed.
A failed observation leaves prior facts and timestamps intact. Interrupted
initial creation can leave an empty/invalid ledger that must not be called a
successful import. The source database and personal repositories are not edited
by `collect`, `report`, `import-pr`, `import-preflight` or `verify-test`.

JSON reports include session IDs and usage metadata. They remain private local
artifacts, not ready-made team exports. Exact source paths and free-form API
payloads are not copied into them, but identifiers and models are still usage
data. The ledger is locally mutable; digests establish consistency, not origin
authentication. Local models, other machines and native Copilot coverage remain
outside this pilot. Historical gaps cannot be reconstructed from missing logs.

## Regression and native qualification

```sh
PREFLIGHT_TEST_TASK=/absolute/path/to/task \
  python3.11 -B -m unittest discover -s scripts/tests \
  -p test_local_traceability.py -v
python3.11 -B scripts/sync-ai.py --check
```

Tests use disposable real Git repositories, SQLite fixtures and real small Rust
test binaries. They cover joins, namespaces, replay, corrections, unknowns,
shared sessions, caps, subprocess deadlock/timeout, private projections,
code/log drift, fsmonitor suppression and complete PR snapshots. Existing
harness tests and offline controls remain separate evidence.

Native qualification reads existing Claude/Codex session counters and notes,
joins their real PR snapshots, and executes tests on their exact clean commits.
For an older session, retain the explicit historical window. This demonstrates
the replay chain; it does not establish that today's clients still emit every
required event. A fresh capture canary and model/provider assertions require a
separate observation. Raw snapshots, counters, receipts and test logs stay out
of Git. A local qualification report must name versions, scope, failed attempts
and remaining unknowns before adapting the contract to another environment.

## Periodic opt-in collection

`automation.py` adds a separate scheduler-facing collector to this pilot. It
never changes Git AI's daemon, global hooks or configuration, never starts a
model, never fetches Git objects, and never executes imported test commands.
The supported scheduler is a macOS user LaunchAgent; the one-shot collector
also runs on Unix with Python 3.11+. Native Windows scheduling is unqualified.

Create a private JSON configuration (0600) outside project checkouts:

```json
{
  "version": 1,
  "state_dir": "/absolute/private/trace-state",
  "source_db": "/absolute/user/.git-ai/internal/token-usage-db",
  "source_id": "mac-default",
  "days": 30,
  "interval_seconds": 300,
  "github_cli": "/absolute/path/to/gh",
  "exclude_roots": ["/absolute/never-read-root"],
  "github_repositories": ["YOUR_ACCOUNT/YOUR_REPOSITORY"],
  "projects": [{
    "id": "personal-project",
    "path": "/absolute/project-checkout",
    "remotes": ["https://github.com/YOUR_ACCOUNT/YOUR_REPOSITORY"],
    "receipt_roots": ["/absolute/private/test-attempts"]
  }]
}
```

All paths must be canonical, absolute and free of symlink components. Local Git
configuration includes and alternate object stores require separate qualification
and are refused by this automation. The effective common directory and worktree
are resolved using metadata-only Git reads and must match the configured
checkout before object reads or status/snapshot operations. Excluded
roots are checked before repository collection. Only configured checkouts are
read; there is no disk scan or automatic sibling-project discovery. Canonical
GitHub remotes define exact allowed HTTPS/SSH aliases for SQL discovery.
Sessions recorded against both allowed and other repositories are omitted
whole, with an explicit gap. The usage adapter rechecks the allowed remotes in
the same SQLite transaction as the counters, refusing a scope race. An empty selection never becomes an unrestricted
source read. Metadata for nonmatching sessions is not retained.

```sh
python3.11 -B scripts/local_traceability/automation.py run --config /private/config.json
python3.11 -B scripts/local_traceability/automation.py launchagent \
  --config /private/config.json > /private/traceability.plist
```

The second command only emits a plist. Installing it into `~/Library/LaunchAgents`
and loading that user service is a separate, explicit operation. It runs once at
login and then every configured interval. No shell is involved. Keep the source
checkout and Python executable available while the service is installed.
Unloading the service stops scheduling; removing its plist does not erase the
ledger. A nonblocking per-state lock prevents overlapping collectors.

### Reproducible durable macOS installation

For a collector that must outlive a development worktree, use the separate
installation preparer. It copies only the collector, receipt verifier and
installation helper into a content-addressed runtime. It does not clone,
fetch, install clients, change hooks, execute tests or load a service.

Use a private installation root, for example
`~/Library/Application Support/git-ai-traceability`, with:

- `config.json` (0600), using the explicit configuration schema above;
- `checkouts/<project>`: independent local clones with their own `.git`
  directories, no Git alternates, no shared targets and no symlink paths;
- `states/<scope>`: the configured ledger/report directory, with explicit
  receipt roots beneath it;
- `collector-boundary.sb`: the existing, separately reviewed macOS policy.
  The helper preserves and fingerprints it rather than inventing a policy.

Keep the configured Python, GitHub CLI and source usage database available.
The helper fingerprints Python, Git and the GitHub CLI, but does not vendor
their dependencies, auth, the source database or the policy's meaning. A tool
upgrade requires a fresh prepared bundle. This is reproducibility of the
declared collector installation, not provisioning of an empty machine.

```sh
python3.11 -B scripts/local_traceability/installation.py prepare \
  --root "$HOME/Library/Application Support/git-ai-traceability"
# Use the exact manifest path printed above.
python3.11 -B scripts/local_traceability/installation.py verify \
  --manifest /absolute/root/installations/IDENTITY/manifest.json
```

Preparation is inert and repeatable: identical inputs select the same
`releases/<code-digest>` and `installations/<bundle-digest>`. Existing changed
files are refused, never overwritten. The manifest binds runtime files,
configuration, policy, selected tools and the complete generated plist.
Verification uses bounded reads and rejects extra importable runtime files.
The copied installation helper can verify its own manifest without the source
checkout. Keep old runtimes while they are referenced by an active plist.
Unpublished staging files live separately under `staging/`; a killed
preparation can leave one there without blocking an identical preparation.
They are retained, never purged automatically. Shared `commondir` metadata is
refused even when the checkout has a real `.git` directory.

The prepared plist runs that durable runtime under the existing policy with
`ProcessType=Standard`, `RunAtLoad`, the configured `StartInterval`, a private
umask and fixed trace-disabled environment. `Background` was observed to
throttle this bounded local workload into refusals; Standard changes the
scheduling class, not collection budgets or tests. Logs have the stable
`<root>/state/scheduler.{stdout,stderr}.log` paths even when scope changes.

Activation remains an explicit coordinator operation: verify the manifest
and `plutil -lint` the candidate, compare the current service/plist identity,
stop only this owned user service, preserve its plist, recheck its preimage,
then atomically install the candidate and bootstrap the same label. Do not
copy a running ledger or modify global agent hooks. Verify the loaded argv,
policy, Standard class and subsequent report before calling activation good.
No step authorizes a merge or enrollment of another repository.

For interruption qualification, the disposable regressions kill a real
collector after receipt invalidation and before report publication. They
check lock release, the unchanged last completed report, reverified receipts,
exact joins and unchanged usage after repeated recovery. Offline recovery
retains old check timestamps until a successful refresh. These are process
interruption proofs, not power-loss, reboot, sleep or continuous-monitoring
proofs. On the real service, record whether a cycle came from RunAtLoad, an
explicit restart or the periodic timer, and compare the exact PR heads,
check IDs and token counters after recovery.

Each cycle discovers up to 500 sessions with recent usage, reads notes in fixed
Git batches after checking gitdir/common-dir indirections, retrieves up to 30 PRs from each configured GitHub repository and
checks their exact head SHA. PR commits and check pages must be complete within
their finite limits. A changed head/base/state during observation is refused.
One unavailable PR does not prevent its siblings from refreshing. A larger PR
page refreshes the 30 most recent records and reports the omitted coverage. Remote checks
remain distinct from local executed tests. Checks retain provider run IDs,
state and exact SHA; arbitrary names, PR bodies and conversations are not stored.

Existing explicit `record-test` attempts are discovered from each receipt root
at its top level or one child level. A root has a 100-entry cap. Collection
verifies the receipt, code snapshot and complete log without running its command.
Repository snapshots are shared across each receipt batch with a final drift
check, so Git process counts do not grow with the number of receipts. Failed
and blocked attempts are imported as non-passing evidence. A private receipt
inventory invalidates previous positives when files disappear or become corrupt.
At cycle start, managed positives are downgraded before revalidation, including
when an interrupted cycle never persisted its location inventory.
Nonregular files, including FIFOs, are rejected with bounded nonblocking reads.
Use `pilot.py record-test` with a **new** child directory under that root to
capture a new local Rust test run. A test launched outside this recorder has no
local receipt and remains unobserved, even if a remote CI check is green.

`state_dir/latest.json` is atomically replaced with a private report containing
7/15/30-day windows, source timestamps, discovery counts and gaps. No overlapping
PR token totals are added together. The state directory must be 0700, ledger and
reports 0600. A changed configuration requires a fresh state directory to avoid
relabeling previously retained facts as a narrower scope. API outages, omitted
mixed sessions, capped history and invalid receipts make the cycle `partial`
(exit 1); a healthy configured scope is `complete` (exit 0), never a machine-wide
completeness claim. Fatal configuration/lock refusals exit 2 and do not refresh
the last successful report. Always inspect its age and the scheduler's exit.

The automation keeps old observations when a source becomes unavailable. Their
original timestamps remain visible; absence is never fresh zero consumption.
Partial source disappearance also makes current token totals unknown (`null`),
with historical amounts preserved separately as `retained_recorded_tokens`.
PR allocations receive the same uncertainty marker until source reconciliation.
Raw conversations, free-form source errors and account credentials are not copied
into the ledger. Test logs remain private at their existing receipt locations.

### Harness-generated receipts

The contribution preflight automatically records each actual Task test step
through `record-test`'s owning-harness executor. The executor preserves Task's
existing environment and output/deadline handling; it is an internal callable,
never a command loaded from a receipt. Test output is copied with a bounded,
regular-file read and checked against the preflight log digest.

For declared projects only, the collector also derives the checkout's own Git
administration directory and observes its standard contribution-preflight
layout. There are at most 100 run entries, 210 entries per run and 100 discovered
receipts per checkout per cycle. An exceeded cap remains a gap. This discovery
shares the existing receipt verification batch and never executes tests. It
requires no machine configuration change and does not enroll sibling worktrees.

Receipts may declare the bounded `effective_config` snapshot policy used by the
owning preflight. Existing receipts without that field remain `inert`. A batch
builds and rechecks at most two policy contexts, independent of receipt count;
an imported receipt cannot choose an executable or arbitrary snapshot callback.
Current configuration still has to match the recorded snapshot. No configuration
or ignore file is written by selecting this policy.

Policy contexts are created only for policies present in the bounded receipt
inventory. An unused policy cannot block valid receipts. Malformed policy values
remain receipt gaps rather than aborting a cycle. Every effective snapshot and
its clean-state check resolve and validate the selected checkout root before
file enumeration.
