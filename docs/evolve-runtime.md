# The Evolve Runtime

The `evolve` runtime drives freemad's agents toward a stated goal over many
generations, measuring every candidate with deterministic judges and keeping only
proven progress. You state the goal once, define success once, and walk away:
the run notices stalls and loops on its own, changes course through debate-driven
interventions, escalates to a human only as a last resort, and stops cleanly when
the goal is met or the budget is spent.

One sentence: **agents propose (alone or by debate), the deterministic judge
disposes, the lineage remembers, the supervisor redirects, the stop conditions
decide when it ends.**

## Division of responsibility

| Question | Answered by | Mechanism |
|---|---|---|
| What is the goal? | Manifest | goal prose + judge definition |
| Is this candidate acceptable? | Judge | deterministic scripts, gate predicates |
| Is this candidate better? | Judge | score-vector comparator |
| Which of several proposals do we try? | Debate (optional) | freemad trajectory scoring |
| Are we off course? | Supervisor detection | pure code over the event history |
| What should change? | Supervisor intervention | a debate over the lineage |
| When do we stop? | Stop conditions | target score, budgets, iteration cap |
| When does a human get involved? | Escalation policy | after N failed interventions |

Debate judges *quality among proposals*. The judge judges *fitness against the
goal*. These are never merged: debate output can choose what to attempt, but only
the deterministic judge admits a candidate into the lineage. If quorum approval
could ever gate a commit, the design is broken.

## Quick start

`freemad` is the console script the package installs; inside the repository `poetry run
freemad …` finds it, elsewhere put the environment's `bin/` on your PATH.

```bash
# 0. Validate config, repo cleanliness, and dry-run the judge on the seed
freemad evolve validate --config evolve.yaml

# 0b. Measure the judge's own noise on the seed, and check each epsilon sits above it
freemad evolve calibrate --config evolve.yaml --runs 10

# 1. Start an unattended optimization run
freemad evolve start --config evolve.yaml "make slow_sum as fast as possible"

# 2. Observe (every subcommand takes --config: it names the store to read)
freemad evolve status   <run_id> --config evolve.yaml
freemad evolve inspect  <run_id> --config evolve.yaml
freemad evolve report   <run_id> --config evolve.yaml

# 3. Intervene or stop
freemad evolve pause    <run_id> --config evolve.yaml
freemad evolve resume   <run_id> --config evolve.yaml
freemad evolve stop     <run_id> --config evolve.yaml

# 4. If escalated, either guide...
freemad evolve answer <run_id> "try memoizing partial sums" --config evolve.yaml
# ...or decline (a valid clean stop; no guidance text needed)
freemad evolve answer <run_id> --decline --config evolve.yaml
```

`pause` is cooperative and takes effect at an iteration boundary. `stop` is
preemptive: CLI-driven runs execute under a uniquely tokened controller recorded in
the Evolve store. A second `stop` process authenticates that token against the live
controller's command line before freezing and terminating its complete descendant
tree. It never signals a PID it cannot authenticate, and terminal runs are not
rewritten by later stop or resume commands.

Evolve-owned Docker resources use the exact label
`com.freemad.evolve.run=<run_id>`. The same run identifier is exported to worker and
judge processes as `FREEMAD_EVOLVE_RUN_ID`; `COMPOSE_PROJECT_NAME` is set to
`freemad-<run_id>`. Cleanup queries Docker by that exact label and removes only the
returned container and image IDs after a variation, at controller exit, and on
preemptive stop. Workers that invoke `docker run`, `docker create`, or `docker build`
directly are explicitly required to attach the label; protected evaluators should use
the exported identifier rather than inventing one.

A runnable proving ground lives in `examples/evolve_toy/` (with a comparison
harness, `compare_operators.py`, that runs the same toy under both variation
operators). A real-domain example lives in `examples/evolve_dependency_update/`.

## How an iteration works

```
PREPARE -> VARIATION -> FREEZE -> JUDGE -> DECIDE -> SUPERVISOR_CHECK -> STOP_CHECK
     ^                                                                        |
     +------------------------------------------------------------------------+
```

1. **VARIATION** — one agent works directly in a git worktree
   (`variation.kind: single_agent`), or a debate selects a plan whose origin
   agent then implements it (`variation.kind: debate`; never parse patches out
   of debate prose). If an agent times out or raises after leaving a dirty worktree,
   Evolve records the error and still sends that diff to the protected judge. A clean
   worker failure remains `worker_failed`; a dirty failure is measured, never trusted.
2. **FREEZE** — protected paths are restored from the seed, then the candidate is fixed
   as a git tree: the iteration's starting commit plus the files the worker left, minus
   paths that never enter the lineage (a file the seed already tracks under such a path
   keeps the seed's contents). Only files on disk count — not where the worker
   left `HEAD`, not commits it made. The judge then gets a **fresh checkout of that
   tree** in its own worktree, so it measures exactly what the accepted commit will
   contain — the footing the baseline is judged on — not that plus whatever the worker
   left behind (an installed dependency, a build cache, a stale `.pyc` beside its
   source, a transcript). **Your judge stages must work from a clean checkout**: if they
   need dependencies or a build, a stage has to do it. A candidate with nothing left in
   it after restoration is rejected here, without judging.
3. **JUDGE** — configured stages run in the judge's checkout; `json_stdout` stages must
   print exactly `{"components": {...}}` for their declared components; parsing
   is fail-closed.
4. **DECIDE** — a candidate is committed iff: every judge stage succeeded AND the
   gate passes AND the comparator says strictly better than the incumbent (beyond
   epsilon) AND no component regresses beyond `max_regress` versus best-ever. A failed
   stage is a rejection on its own: it short-circuits the pipeline, so the gate would
   otherwise be judging a partial score vector. The commit is made from the
   frozen tree, so **nothing written while judging is committed** — result files,
   caches, lockfiles a stage regenerates. Accepted candidates are
   committed with an `Evolve-Score:` trailer, tagged `evolve/<run>/v<K>`, and the
   run branch advances fast-forward-only via compare-and-swap.
5. **SUPERVISOR_CHECK** — stall (no commit in `stall_window` iterations) and loop
   (`loop_threshold` consecutive rejections sharing a failure signature) are
   detected from the event log. On detection, a debate proposes 3-5 new
   directions (schema-validated JSON) that become directives with a TTL. After
   `max_interventions_before_human` interventions without a new best, the run
   parks in `WAITING_FOR_HUMAN` with a concrete question.
6. **STOP_CHECK** — `stop.target` reached, iteration cap, wall clock, budget,
   manual stop, fatal error, or human decline. An *absent* `stop.target` means there is
   no goal-met test, not that the goal is met. Iteration 0 measures the unmodified seed
   as baseline, tags it `v0`, and does not count against `max_iterations`.

The manifest hashed into every run is the goal plus the **judge definition** — the
judge is what is immutable mid-run, so resuming with a different `max_iterations` is
fine while retuning a gate is a `FATAL_ERROR`.

Death is cheap: every event is fsynced (SQLite WAL + `synchronous=FULL`) before
any decision is derived from it, so a `kill -9` anywhere costs at most one
iteration on resume. Orphan worktrees are cleaned up automatically. A run that was
explicitly stopped is terminal; crash recovery resumes a persisted `RUNNING` run, not
a `STOPPED` or `FAILED` run.

## Configuration

```yaml
evolve:
  repo_path: .
  seed_ref: HEAD
  variation:
    kind: single_agent        # or debate
    agent_id: worker          # required for single_agent
    debate_rounds: 2          # used by debate variation and interventions
  judge:
    stages:
      - name: tests
        command: python -m pytest tests -q
        timeout_sec: 120
        parse: exit_code
      - name: bench
        command: python bench.py
        parse: json_stdout
        provides: [ops_per_sec]
        repeats: 3            # run it 3 times, score the median (default 1)
    gate:
      - {component: ops_per_sec, op: ">", value: 0}
    comparator:
      # tolerance in force = max(epsilon, epsilon_rel * larger |score| of the two compared)
      - {component: ops_per_sec, direction: maximize, epsilon: 2.0, epsilon_rel: 0.05}
    protected_paths: [bench.py, tests/]
    network: false            # black-hole proxies for judge stages and worker commands
    env_passthrough: []       # extra env vars a judge legitimately needs
  supervisor:
    stall_window: 8
    loop_threshold: 3
    directions_ttl_iterations: 4
    max_interventions_before_human: 3
  stop:
    max_iterations: 40
    max_wall_clock_minutes: 480
    target:
      - {component: ops_per_sec, op: ">=", value: 5000}
  worker_budget: {max_minutes: 20}   # caps agent and worker-command timeouts, and
                                     # scopes any inner debate's total-time guard
  knowledge_paths: []                # read-only reference material named to the worker
```

`repo_path` and `store_path` are resolved against the **config file's** directory: they name
the input, and `--config examples/evolve_toy/evolve.yaml` run from the repository root must
not optimise the outer repository. (`output.transcript_dir` and `cache.dir` are outputs and
resolve against the working directory, as for the other runtimes.) Evolve's own debate
transcripts land beside the store.

## Choosing epsilon

A comparator term admits a candidate that beats the incumbent by more than `epsilon`. A
benchmark is never perfectly repeatable, so if two judgings of *identical* code differ by
more than epsilon, noise can be committed as an improvement. `evolve calibrate` judges the
unmodified seed `--runs` times (default 10). Each sample gets a fresh worktree where a run
would put it, with the protected paths restored and re-verified exactly as an iteration
does. For every comparator component it reports the samples, their standard deviation and
spread, the share of sample pairs that differ by more than the configured epsilon, a
recommended epsilon (four standard deviations, and never less than the spread actually
seen), and a verdict:

| Verdict | Meaning | Exit |
|---|---|---|
| `ok` | epsilon is at or above the recommended value | 0 |
| `marginal` | no two samples differed by more than epsilon, but it is below the recommended value; reported under `warnings` | 0 |
| `epsilon_below_noise` | at least one pair of identical-code judgings differed by more than epsilon | 2 |
| `not_measured` | fewer than two passing runs reported the component, so there is nothing to measure | 2 |

It also exits 2, with the reason under `problems`, when the judge fails on the seed in any
run — a judge that is flaky on unchanged code rejects good candidates at random — or when
the judge itself alters a protected path, which rejects every candidate in a real run.

What it does not tell you: each component is measured on its own, so it says nothing
about how a multi-term comparator behaves jointly; a term's `max_regress` defaults to its
tolerance, so raising epsilon loosens that bound unless you set `max_regress` yourself;
and the noise is measured at the seed's score only. It only measures; it never edits the
config.

Two judge settings keep noise out of the lineage once a run is under way:

- **`epsilon_rel`** on a comparator term is a tolerance as a fraction of the scores being
  compared, from 0 up to (not including) 1. The tolerance in force between a candidate
  and the incumbent is `max(epsilon, epsilon_rel × the larger of the two magnitudes)`;
  using the larger of the two means a tie is a tie whichever of them is the incumbent. A
  benchmark's noise usually grows with the number it reports: an absolute epsilon that
  is safe at a 3,000 ops/sec baseline is far inside the noise at 10 million, where every
  re-measurement would look like an improvement. `calibrate` reports a
  `recommended_epsilon_rel` alongside the absolute one, as a fraction of the smallest
  sample; it is `null` when a sample is zero or when the noise is as large as the score
  itself. The default regression bound (`max_regress` unset) uses the same fraction of
  the best-ever score.
- **`repeats`** on a judge stage runs it that many times (1 to 25) and scores the
  **median** of each component, with the individual samples kept in the
  `candidate_judged` event. A single judging can be a lucky outlier; once committed it
  becomes the bar every later candidate has to clear. Every repeat must succeed — one
  failure fails the stage, as a single run would. `timeout_sec` bounds the stage as a
  whole: all repeats share it, so raise it when you raise `repeats`.

Both are part of the judge definition, so changing them mid-run is a `FATAL_ERROR` like
any other judge change. Left at their defaults they do not alter a run's manifest hash,
so runs started before they existed still resume.

## Held-out evaluation

`protected_paths` stop a worker *editing* the judge's files. It can still read them, and
an agent that can read the benchmark's inputs or the test cases can special-case them:
every visible check passes, the score rises, and nothing actually got better.

A **holdout** is evaluation material the worker never has in its worktree:

```yaml
evolve:
  judge:
    holdout:
      - source: ../private/cases      # file or directory OUTSIDE repo_path
        dest: holdout_cases           # top-level name in the judge's checkout
    stages:
      - name: tests                   # public: output feeds back to the agents
        command: python -m pytest tests -q
      - name: holdout_eval            # private: runs with the holdout present
        command: python holdout_cases/run.py
        parse: json_stdout
        provides: [holdout_pass_rate]
        private: true
    gate:
      - {component: holdout_pass_rate, op: "==", value: 1}
```

How it behaves:

- The holdout is copied into the judge's checkout **after every public stage has
  finished**, immediately before the first private stage. Private stages must come last.
- **Nothing a private stage prints is recorded** — not in the event log, the graveyard,
  a failure signature or any prompt. Agents learn that the stage failed and see its
  declared numeric components; that is all. To debug a private stage, run its command
  yourself.
- The holdout is removed from the judge's checkout as soon as the last stage ends (a
  removal that fails stops the run), and the commit is made from the tree frozen
  beforehand, so held-out files cannot reach the lineage.
- The holdout's bytes are part of the fitness hash; where it lives is not, so you can
  move it. Editing a case mid-run stops the run, as any change of judge does (a run with
  no recorded hash to compare against does not proceed at all). The judge
  reads the holdout once and reports the digest of exactly what it placed, so an edit
  made while a worker was running, or between the check and the judging, is caught too.
- A candidate that creates the destination path itself is rejected, never overwritten.
  Any other failure to read or place the holdout stops the run: it is not the
  candidate's fault.
- Sources must be regular files and directories: symlinks are refused. Limits are 5000
  files and 100 MB in total, across all sources; the holdout is held in memory while
  judging.
- Reference material (`knowledge_paths`) that links out of the repository is not inlined
  into prompts, so a stray symlink cannot put the holdout in front of every agent.

What it is **not**:

- **Not a security boundary.** The worker agent runs as you, on your machine. The source
  directory is one `ls` away for an agent that goes looking, and candidate code running
  in a private stage can write what it reads anywhere you can — unless the judge runs in
  a container, which confines it to the checkout that is about to be deleted. The
  holdout removes the *temptation and the accident*: the cases are not in front of the
  agent, and no feedback channel carries them.
- **Not immune to repeated optimisation.** The private components are visible as numbers
  and the run optimises against them, so over many iterations the holdout becomes a
  validation set. Report coarse aggregates (a pass rate, not one component per case), and
  keep a second set outside the run for a final check you make yourself.

## Running against a real repository

The toy is a fixture. A real repository is bigger, and two things that cost nothing on
twenty files dominate on two hundred:

**Tell the debaters where the code is.** A plan debate that is only told "produce a
file-by-file plan" has to *find* the code first — a live run showed each debater spending
five minutes on `find`/`grep`/`Read` before writing a word, and every generation call
timing out. `knowledge_paths` inlines the named files into the debate and worker prompts
(size-capped, marked untrusted):

```yaml
evolve:
  knowledge_paths:
    - src/hot_module.py
    - tests/test_hot_module.py
    - bench/bench_hot.py        # let the debaters see what they are scored by
```

**Take tools away from the thinking steps.** Even with the code in front of it, an agent
that *has* tools will explore. A debate's `generating` and `critique` calls are thinking;
only the implementation step (`act()`) needs a filesystem. Per-mode flags do exactly this:

```yaml
agents:
  - id: worker
    type: claude_code
    cli_command: "claude -p --model sonnet --dangerously-skip-permissions"
    timeout: 720
    cli_mode_flags:
      generating: ["--tools", ""]
      critique:   ["--tools", ""]
```

**Budget for what a real call costs.** With tools off, one generation call on a real
optimisation problem measured **451 seconds** — that is how long the model thinks, and it
cannot be prompted away. A one-round, two-agent debate is about five such calls per
iteration, so ~40 minutes; set `agents[].timeout` and `evolve.worker_budget.max_minutes`
to match. `evolve validate` does this arithmetic and tells you what to change when the
numbers cannot fit.

What a real run then looks like: the freemad package itself, goal "make
`freemad.scoring.ScoreTracker` as fast as possible", a protected oracle pinning the
paper's scoring arithmetic exactly, the module's own tests as the editable gate. Two
agents proposed different plans, one won and implemented it — cached weights, incremental
contributor counts, `__slots__`, and the one caller in `orchestrator.py` that `__slots__`
broke, fixed. The oracle confirmed the arithmetic was unchanged, and 26,230 → 28,463
debates/sec went into git as `v1`.

## Watching a run

```bash
freemad evolve start --config evolve.yaml "goal" &   # run_id goes to stderr

freemad-dashboard --evolve-store .freemad/evolve/evolve.db
# /evolve            every run, newest state
# /evolve/<run_id>   score at each accepted version, with supervisor interventions
#                    marked on the chart and human escalations in red
# /api/evolve        the same data as JSON
```

`--evolve-store` is resolved against the **dashboard's** working directory, while the
CLI resolves `store_path` against the **config file's**. If the dashboard shows "No
evolve runs yet", that mismatch is the usual reason — pass the same absolute path the
config resolves to.

The chart's x-axis is iteration number, so an intervention at iteration N lines up with
the accepted versions around it. Each series is normalised against its own observed
range, so a component that is minimised, negative, or missing from some iterations still
plots sensibly.

## Security posture (read this)

- **Container isolation is the boundary. Turn it on.**

  ```yaml
  evolve:
    judge:
      container:
        enabled: true
        image: "python:3.13-slim"   # must carry whatever your stages need
        runtime: docker             # or podman
        memory: "2g"
        cpus: "2"
        read_only_mounts: []        # "host/path" or "host/path:/in/container"
  ```

  The stage runs with **only the worktree mounted**. Your `$HOME` is not mounted, so
  `~/.claude/.credentials.json` and `~/.codex/auth.json` — the sessions this project
  actually authenticates with — are *absent*, not merely unreadable. `judge.network:
  false` becomes `--network=none`, which covers raw sockets, DNS and ssh rather than only
  clients that honour proxy variables. Privileges are dropped (`--cap-drop=ALL`,
  `--security-opt=no-new-privileges`, read-only root with a `/tmp` tmpfs), and the stage
  runs as your uid/gid so the files it writes stay usable by git on the host.

  If the runtime is missing, the run **fails**. It does not fall back to the host: a
  security control that silently degrades is worse than none, because you believe it is
  on. `evolve validate` checks the runtime up front, and warns when isolation is off.

- **Without a container, judge stages execute worker-authored code with full host
  privileges** — reading `$HOME` included. Env scrubbing removes variables; it cannot
  help here, because the credentials are files. Run uncontainerised only against
  repositories you fully trust.
- **Environment scrubbing is real, and it is narrow.** Judge stages and
  worker-proposed commands get an environment built from an allowlist
  (`freemad/evolve/sandbox.py`): enough to start a process and run an interpreter, and
  no variable that carries a secret. Add anything a judge legitimately needs to
  `judge.env_passthrough`.

  Be precise about what that does and does not buy. It covers processes *the runtime*
  launches. It does **not** cover the agent adapter itself (`freemad/agents/cli_adapter.py`),
  which by construction holds the credentials it needs to reach its model — so an agent
  can read its own environment and write a secret into a file it authors. And `HOME` is
  on the allowlist, so anything a judge stage runs can still read `~/.claude/`,
  `~/.aws/`, `~/.netrc` and friends. Scrubbing raises the cost of an accident; it is not
  a boundary against a determined agent. Treat an evolve run as executing untrusted code
  as your user, because it does.
- **`judge.network: false` (the default) black-holes the proxy variables** and clears
  `NO_PROXY`, so well-behaved HTTP clients fail fast. It does not stop raw sockets.
  There is no network sandbox: container-based isolation is documented as the
  production posture and is deliberately not built.
- **Tamper defense**: paths listed in `judge.protected_paths` are *removed and
  restored* from `seed_ref` before every judging phase, and their SHA-256 hashes are
  stamped into `CANDIDATE_JUDGED` events. Removal matters: `git checkout <ref> -- <dir>`
  only overwrites paths that exist in the ref, so without it a worker could drop a
  `conftest.py` into a protected `tests/` and neutralise the suite. After restoration a
  protected path is byte-identical to the seed — editing *and* adding are both defeated.
  Paths *not* listed are worker-editable and carry zero measurement trust; a valid judge
  design requires every scored component to derive from at least one protected stage,
  and `evolve validate` warns when a scoring stage does not appear to reference one.
- **Knowledge paths are an injection channel**: anything under
  `evolve.knowledge_paths` is untrusted input read by agents; the gate is the
  mitigation, not the prompt.
- Lineage stays on local branches; nothing is pushed, merged, or released by the
  runtime.
