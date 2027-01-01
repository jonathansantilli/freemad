# Changelog

All notable changes to this project will be documented in this file.

The format is based on Keep a Changelog, and this project aims to follow Semantic Versioning.

## [Unreleased]

## [2.2.0] - 2027-01-01

### Added
- `freemad evolve calibrate`: judges the unmodified seed several times and reports each
  comparator component's noise against its `epsilon`, with a recommended value, so a
  threshold inside the judge's own noise is caught before a run commits noise as progress
- Evolve comparator `epsilon_rel`: a tolerance relative to the score being compared
  against, so the bar for "better" keeps pace when the score grows by orders of magnitude
- Evolve judge stage `repeats`: run a stage several times and score the median, so one
  lucky measurement cannot become the incumbent
- Evolve held-out evaluation: `judge.holdout` names evaluation material kept outside the
  repository, copied into the judge's checkout only for stages marked `private`, whose
  output is recorded nowhere. A candidate that special-cases the inputs it can see no
  longer passes. A control against leakage, not a security boundary; see
  `docs/evolve-runtime.md`

### Changed
- Evolve commits exactly the tree that was judged. The candidate is frozen as a git tree
  before judging and the judge runs in a fresh checkout of it, so it no longer sees
  ignored or lineage-excluded files the worker left behind (ordinary new files are part
  of the candidate, as before), and files written
  while judging are no longer swept into the accepted commit. The commit's parent is
  pinned to the commit the iteration started from, whatever the worker did to `HEAD`.
  Judge stages must work from a clean checkout, as they already had to for the baseline.
  A candidate whose whole diff was in protected paths is rejected before judging
- `evolve validate` restores and verifies protected paths as a run does, and reports a
  judge that rewrites its own protected files
- Dashboard UI moved to React 19, Tailwind CSS 4, lucide-react 1 and js-yaml 5. No
  intended change in appearance beyond Tailwind 4's slightly more saturated palette

### Fixed
- Dashboard: a past run chosen from the Runs list now opens; it did nothing unless a
  debate had already finished in the same page session. A run with no winning answer
  says so instead of failing silently
- Evolve reference material (`knowledge_paths`) no longer inlines files that link out of
  the repository into agent prompts
- An evolve worker that commits its own changes is now judged; it was dismissed as having
  produced no changes because its worktree was clean
- The diff stat recorded for an accepted evolve candidate is that of the commit, not the
  worker's raw diff, which also counted restored protected edits and excluded files
- Resuming an evolve run whose branch is ahead of anything the event store recorded (a
  crash between advancing the branch and recording the commit) rolls the branch back and
  redoes the iteration, instead of building on the unrecorded commit under a stale score
- An evolve judge that rewrites one of its own protected paths now stops the run at the
  baseline with that reason, instead of rejecting every candidate for tampering
- A comparator `epsilon` or `max_regress` of NaN or infinity is rejected at load. NaN made
  every comparison false, so any positive difference at all counted as an improvement

## [2.1.0] - 2026-12-30

The `evolve` and `autonomous` runtimes ship in a release for the first time and are
experimental: their configuration and CLI may still change. `debate` is unchanged.

### Security
- Dashboard: a write or WebSocket connection from another website's page is refused with
  `403`. Before, any page open in the same browser could start runs, and so run the
  configured agent commands, on a dashboard listening on this machine
- Dashboard: the `Host` header is checked, which stops DNS rebinding. A loopback bind
  answers only to loopback names; a network bind answers to IP addresses, loopback names
  and the machine's own hostname. `--allowed-host NAME` adds a name, `*` turns the check off
- Dashboard: `config_path` and transcript file names taken from requests are confined to
  the working directory
- The release build installs its build tools from a hash-pinned list

### Added
- `autonomous` runtime, first milestone (experimental): persisted, resumable `plan` and
  `code` tasks with proposer, reviewer and arbiter stages, human answers and approvals,
  and dashboard task pages
- Dashboard `--allowed-host` option
- `evolve` runtime (experimental): goal-directed optimization over generations with a
  deterministic judge (gates + score comparator), git-worktree lineage with
  score-trailer commits and tags, stall/loop supervision with debate-driven
  interventions (directive TTL), human escalation with `answer`/`--decline`,
  durable event store (WAL + `synchronous=FULL`, read-only readers), CLI
  (`validate`/`start`/`status`/`inspect`/`report`/`pause`/`resume`/`stop`),
  protected judge paths with SHA-256 stamping, dashboard trajectory view,
  `examples/evolve_toy` proving ground with an operator comparison harness,
  and `examples/evolve_dependency_update` real-domain scaffold
  (`docs/evolve-runtime.md`)
- Evolve judge sandboxing: judge stages and worker-proposed commands run with a
  scrubbed environment built from an allowlist, so credentials are not visible to
  worker-authored code; `judge.network: false` black-holes proxy variables;
  `judge.env_passthrough` is the escape hatch for variables a judge needs
- Evolve dashboard: `/evolve` run index, a trajectory chart driven by whatever
  components the judge declares, and a `--evolve-store` flag
- Initial community health files (CoC, Contributing, Security, Governance, Support)
- Issue/PR templates, CODEOWNERS placeholder
- Dependabot, Scorecard, CodeQL workflows
- Pre-commit configuration (Black, Ruff, Bandit, hygiene)
- Editorconfig and gitattributes

### Fixed
- Evolve admission is fail-closed on judge stage failures. A stage that fails
  short-circuits the pipeline, so the gate could pass on a partial score vector and
  admit a candidate that broke the test suite
- Evolve comparator regression bounds are measured against the best-ever score rather
  than the baseline, closing the ratchet where a candidate improved the deciding term
  while destroying a lower-priority one
- Evolve protected paths are removed before being restored from `seed_ref`: files
  *added* inside a protected directory (a `conftest.py`, say) no longer survive
- Evolve runs resume after a crash between tagging and advancing the run branch;
  the iteration worktree is always cleaned up
- An absent `stop.target` no longer reads as "target already met", which ended every
  such run at the baseline with zero iterations
- Edits that only add files are no longer reported as "no changes produced"
- Escalation counters reset on a new best when rebuilt from events, and after human
  guidance, so a resumed run does not escalate immediately
- A worker's malformed write path or timed-out command fails the iteration instead of
  the whole run
- `evolve status`/`inspect` read the store named by `--config` instead of the default
  config's; `evolve answer --decline` no longer requires guidance text
- `evolve.repo_path` and `store_path` resolve against the config file's directory, as
  every other config-managed path does
- Judge stage commands are split with `shlex`, so quoted arguments survive

### Changed
- `freemad --version` reports the installed package version. It was a hard-coded `0.1.0`,
  and the package carried a second, different `__version__`; both now come from the
  distribution metadata
- `output.transcript_dir` and `cache.dir` are created and confined relative to the working
  directory — where they are written — instead of beside the config file, which created a
  phantom directory next to the config and rejected overrides the write path accepted
- `bin/structured_human_task_mock.py` and `config_examples/autonomous_ui_smoke.yaml` speak
  the autonomous runtime's actual human-in-the-loop protocol (reviewer findings, arbiter,
  `HUMAN_INPUT` feedback on resume); the README's autonomous quick start runs to completion
  with no credentials and is covered by a `SMOKE=1` test
- Repository links use the canonical `jonathansantilli/freemad` name. GitHub Discussions are
  not enabled, so questions go through a new *Question* issue template
- The whole repository is formatted with ruff-format and passes `pre-commit run --all-files`;
  build output and vendored assets are excluded from the hooks

### Removed
- `security.api_key_source` and `security.api_key_name`: parsed into the config and read
  by nothing — FREE-MAD never handles API keys; the agent CLIs authenticate themselves.
  Configs that still set them load unchanged; the keys are ignored

### Fixed
- A completed or resumed autonomous task no longer reports the question it was waiting on
  as its `error`; the field is cleared when the task runs again and when it completes
- README audited against the code: dead design-doc links removed, the evolve runtime
  documented (quick start, CLI, configuration, dashboard, citation), the agent CLI contract
  corrected (the mode argument is opt-in via `cli_mode_arg`; critique replies start with
  `DECISION:`), and the dashboard described as shipped rather than as a roadmap
