# Local contribution preflight

This optional POSIX helper runs the existing Taskfile commands and records local evidence. It does not replace [CONTRIBUTING.md](../CONTRIBUTING.md), [AGENTS.md](../AGENTS.md), human review or CI. Discuss new features and architecture with maintainers before submitting them.

Requires Python 3.9+ (standard library only), Git, Task, Cargo and Rust on PATH, with rustfmt and Clippy in the selected toolchain. Python is not a dependency of the Rust build. Nothing is installed, published or merged by this helper.

```sh
python3 scripts/contribution_preflight.py --repo /absolute/path/to/checkout
# Focused evidence, not a full-suite result. Repeat the flag for separate scopes.
python3 scripts/contribution_preflight.py --repo /absolute/path/to/another-worktree \
  --task /absolute/path/to/task --test-filter usage_period
python3 scripts/contribution_preflight.py --repo /absolute/path/to/another-worktree \
  --task /absolute/path/to/task --verify /absolute/path/to/report.json
# Helper behavior tests, using real temporary Git repositories and Taskfiles.
python3 -m unittest discover -s scripts/tests -v
```

Run the helper from its own checkout while targeting another worktree with `--repo` (alias `--root`). No cherry-pick is required. Set `PREFLIGHT_TEST_TASK` to an absolute Task executable when running helper tests if Task is not on PATH.

The ordered checks are `task fmt --force`, `task lint --force`, then `task test --force`. `CARGO_TEST_ARGS`, `EXTRA_TEST_BINARY_ARGS` and `SUBTASK_BINARY_ARGS` are explicitly reset, with `TEST_FILTER` set to each requested filter or empty for the full suite. Task passes a nonempty test filter as one literal Cargo argument, including spaces and shell metacharacters; an empty filter adds no argument. Task remains responsible for Cargo flags and platform settings. Formatting can change working files outside a scoped assignment. Obtain explicit checkout-wide formatting authority before running preflight; a test filter does not narrow formatting. The helper does not stage, restore or commit them. If formatting changes inputs, the run becomes unknown. Review those edits and rerun.

Each command has a deadline (`--timeout`, seconds, default 3600) and a 64 MiB combined output limit. A timeout or output overflow kills its POSIX process group and records unknown evidence. An overflow retains at most 64 MiB of partial output, which cannot pass as complete evidence. A failed command records failure. Remaining commands are not run. Missing tools, snapshot errors, recognized output-truncation diagnostics and test runs without a nonzero passing Rust test summary cannot pass. All Cargo test binaries may include empty suites, but the selected command must execute at least one passing test in total.

The final stdout line names `report.json`. Exit 0 means every requested check passed against unchanged snapshots. Exit 1 means failed, unknown or invalid evidence. Invalid arguments exit 2. Reports and complete combined stdout/stderr logs go under the target's own Git directory in `contribution-preflight/run-*`. `--output-dir` accepts an external directory. Working files cannot be used as the report destination. New evidence is private to the current user through a restrictive umask.

Reports contain HEAD, hashes of index entries, visible tracked and nonignored untracked file contents/types/modes, effective Git configuration, helper source hashes, tool versions from the target checkout and executable hashes, exact commands, test counts and log hashes. No file contents, diffs, transcripts, environment values or Git configuration values are collected in the JSON report. Task output is retained locally, so inspect and redact logs before sharing them. Do not upload private fixtures or credentials. An ignored build artifact is outside the snapshot scope. Submodules and nonregular working files are refused. A symlink is accepted only when its resolved target is a visible regular file within the checkout, whose contents are included in the snapshot. Its resolved checkout-relative target path is also recorded, so retargeting an ignored intermediate link invalidates old evidence.

Revalidation uses only the Task executable selected by the caller through --task or PATH, and requires its path to match the report before executing any version probe. Never select an untrusted program merely because a shared report names it. An explicit --test-filter must match the recorded scopes exactly. Without it, verification checks the report's recorded scope and prints that scope on success; it does not imply a full-suite result. Revalidation checks the current checkout, helper sources, prerequisites, required command sequence and log hashes. Prerequisites include Cargo fmt/Clippy version probes from the target checkout, so removing either selected component invalidates evidence. Logs must be regular files without symlinks and fit the output limit. The same content validation runs again, including truncation checks and recomputed Rust test counts, so the recorded counts must match the logs. A new commit, staged change, visible edit, changed rule file or changed Git configuration invalidates the report. An unavailable or omitted step is never accepted as success. Keep the report with its logs. Revalidation does not run the checks again.

Snapshots detect changes at their observation boundaries. They do not lock out other writers or detect an edit reverted between observations. Stop concurrent edits while checking. The report is local evidence, not a trusted signature, a proof of an untouched environment or a merge verdict. Review, TDD reproduction and the upstream CI/Devin workflow remain separate requirements. This helper never invokes `task dev` and does not qualify installed-binary or personal-daemon behavior.

## Automatic test receipts

Every test command executed by this helper now uses the same recorder as
`local_traceability/pilot.py record-test`. No extra command or configuration is
needed. Task runs exactly once with the preflight's existing environment,
arguments, output budget and deadline. Formatting and linting are not test
receipts, and a test skipped after an earlier failure has no receipt.

Each executed scope writes `test-NN/receipt.json` and `test-NN/test.log` alongside
the report's original `NN.log`. The private per-run `test-attempts.sqlite` stays
separate from the periodic collector's ledger. Receipts bind actual command,
executable and log digests to before/after snapshots, clean-commit state, scope,
exit and observed Rust summaries. Failed, timed-out, empty and changed-code
attempts are retained without becoming passing evidence. Capture failure makes
the step unknown; the helper never retries the test just to obtain a receipt.

`--verify` checks the receipt and its exact command/scope/log bindings without
executing its command or writing a ledger. A shared context plus a final drift
check bounds Git process counts independently of receipt count. Modified,
missing or swapped receipts invalidate the preflight report.

The local periodic collector automatically checks the standard
`<worktree-git-dir>/contribution-preflight/run-*/test-NN/receipt.json` layout for
its already configured checkouts. It validates Git indirections and exclusions,
refuses symlinks and caps runs, steps and receipts. No global hooks, disk scan,
model calls or new source enrollment occur. `--output-dir` receipts outside
that standard layout still exist, but their parent must be an explicit receipt
root before the collector observes them. Direct `task test` invocations outside
this helper remain unchanged and do not automatically create these receipts.

Harness receipts name their `effective_config` snapshot policy, so global
ignore rules retain the same meaning during capture, report verification and
periodic collection. This reads existing configuration without changing it;
Git hooks, fsmonitor, replacement objects and implicit downloads remain disabled
in the recorder/verifier's Git reads. Legacy explicit receipts retain their
original `inert` policy. A policy mismatch or changed current configuration
refuses verification rather than changing the Task command's environment.
Verification binds the digest actually verified to the reloaded receipt's body
and to the report, and compares its executable digest to the selected Task
prerequisite. It cannot combine a verified receipt with another payload.

Each snapshot resolves its effective checkout root before enumerating files and
refuses redirects. Clean-commit checks follow that same snapshot policy while
still rejecting hidden index flags. Git path responses preserve path bytes and
trailing spaces; line-separated identities remain unsupported rather than being
silently normalized to another path.
