# ci-shared

Shared CI policy (the `ci-policy` tool) for drench44 repos. GitHub Free cannot enforce branch
protection on private repos, so these pieces do the job instead: checks that
run on every PR, a watchdog that alerts when something reaches main without a
green PR, local guards that stop pushes to main before they happen, and one
deploy script with a real health gate for the homelab services.

| Piece | Where | What it does |
| --- | --- | --- |
| PR policy | `.github/workflows/pr-policy.yml` (reusable) | Band stated, regression fix has a test, size limit, rules files never band zero |
| Main watch | `.github/workflows/main-watch.yml` (reusable) | Issue (emailed) when a commit reaches main without a merged, all-green PR |
| Delivery numbers | `.github/workflows/delivery-numbers.yml` (reusable) | Weekly: merge time, first-time-green share, expired quarantine entries. One issue while a limit is crossed |
| Main watch audit | `lib/ci_policy/main_watch_audit.py`, run hourly from a private repo | Issue (emailed) when main-watch never concluded on a push, for example while a self-hosted runner is down |
| Allowlist | `policy/main-allowlist.json` | The commits a public repo allows on main without a PR (a private repo keeps its own list, see The allowlist). Read by main watch, the git pre-push hook, and the Claude Code push guard |
| Git hooks | `git-hooks/dispatch`, `install/install-git-hooks.sh`, `lib/ci_policy/branch_tidy.py` | pre-commit: no em dashes, no secrets. pre-push: no pushes to main/master. post-merge (`git pull`): delete local branches whose PR merged (also `git tidy`; opt out with `git config ci-policy.tidy false`). Chains to each repo's own hooks |
| Deploy | `deploy/homelab-deploy`, `deploy/deploy-lib.sh` | Tag, deploy, real health check, automatic rollback, rollback point in git |

Everything is Python standard library and bash, so it runs on GitHub's
runners, self-hosted runners, macOS (stock bash 3.2) and Linux.

## PR policy

Add `examples/pr-policy.yml` to a repo as `.github/workflows/pr-policy.yml`.
Private repos pass their self-hosted runner labels, for example
`runs-on: '["self-hosted"]'`; public repos pass `'"ubuntu-latest"'`.
The example carries a concurrency group per PR that cancels the superseded
run, so body edits and label changes do not pile repeat runs onto a
self-hosted runner.

Rules, for PRs opened by `drench44` (other people and bots pass with a notice):

1. **Review band.** The body says which band ran, in any wording the PR hook
   already produces: `Review band: one agent (code-reviewer), ordinary code`,
   `All three review agents ran`, `Review-band: 0 (docs only)`. Band zero is
   for docs that are not rules files (rule 4).
2. **Regression fixes need a test.** If the title says "regression"/"regressed",
   or the body says it fixes one ("fixes a regression from #88", "broken in
   #1089"), some test file must be added or changed. "No regressions",
   "regression risk" and "regression suite" do not count as a claim. Rare real
   exception: a `Regression-test: <why none>` line or the `no-regression-test`
   label (turns the failure into a warning).
3. **Size.** Changed lines, not counting lockfiles, generated, vendored,
   snapshot and fixture files, or anything `.gitattributes` marks
   `linguist-generated` or `linguist-vendored`. Over 800: warning. Over 2,500:
   fails unless the `size-override` label is on the PR or the body has a
   `Size-override: <reason>` line.
4. **Rules files are never band zero.** A rules file tells an agent or a
   machine what to do, so a change to one is not a docs change, however small.
   The defaults are `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md` and
   `.claude` (the folder, or a link or submodule of that name) at any depth,
   `skills/**`, `hooks/**`, `.githooks/**` and `.github/**` at the repo root
   (and a link or submodule named `.githooks` or `.github`),
   and `*.service` and `*.timer` files and `*.service.d/` and `*.timer.d/`
   folders anywhere; a repo adds its own paths with the `rules-globs-extra`
   input, and no input takes a default away. A band-zero PR that changes,
   renames or deletes one fails. On such a PR the band must be on one strict
   line: `Review band:` (or `Band:`) at the start of a line, then the count,
   then nothing but an optional `agent(s)` or `review agent(s)` before a
   bracket, comma, full stop, semicolon, colon, table bar or the end of the
   line.
   `Review band: one agent (code-reviewer), a hook change` and `Review band:
   3` are plain. (`=` works in place of the colon, and the line may start
   with quote, list, checkbox, table, heading or emphasis marks.) Every line
   that starts with `Review band` or `Band` counts, with or without a colon
   (`Band-0` too), in a quote or a code block too: each must be in this
   form, and they must give the same count. A label after an HTML tag or a
   bullet character does not start the line and is not seen. Markdown is not
   parsed, so a sample line or a sentence that starts that way and says
   something else makes the band unclear, and the failure names that line. A bare `## Review band` heading states nothing and is
   left out.
   Free wording that rule 1 accepts is not trusted for the number, because a
   count that is only mentioned is not proof a review ran: `Review band:
   skipped (one-line change)`, `Review band: one agent would be too many`,
   `Review band: 2 of 3 agents ran`, a bare `All three review agents ran`
   and two strict lines that disagree all fail. The same holds when GitHub
   lists only part of the changed files, or sends no file count to hold the
   list against. There is no escape line: the fix is to run one reviewer and
   state that band. An entry of `rules-globs-extra` written in a way that
   usually matches nothing stops the check with an error: a leading `./` or
   `!`, a doubled slash, a `.` or `..` path part, a `[` or `]` (a folder
   named `[slug]` would be read as a set of letters), a brace with no
   partner, an entry that compiles to no pattern,
   or a space, quote, backtick, backslash, `#` or `;` (so a trailing comment
   too; write `?` in place of such a character in a real path). One leading
   `/` is fine and means the repo root.

The job summary explains every result. The check re-runs when the body or
labels change.

## Main watch

Add `examples/main-watch.yml` as `.github/workflows/main-watch.yml` (branch
`master` for repos that use it). Pin it to a ci-policy commit by full SHA (see
Pinning). Keep the example's concurrency group:
scheduled re-checks share one group (waiting ones collapse into the newest),
and each push run has its own, because a push run cancelled while waiting
would leave its commits unjudged. On every push to the default branch,
each new commit must match a rule in `policy/main-allowlist.json` or in the
repo's own `.github/main-allowlist.json` (see The allowlist; there is no
per-caller `allow-rules` input, since rules a watched repo passed in would let
a push allow itself) or have reached the branch through a merged
PR whose head commit was all green:

- **Every** check run and commit status on the PR head concluded `success`,
  `neutral` or `skipped` (GitHub's own rule for required checks). One failure
  anywhere, or a workflow that could not start (a check suite that failed
  before creating any check run), is not green. Runs from pushes to the
  default branch itself (a fast-forward merge shares the sha) are not the
  PR's gate and are left out, as is main-watch's own status. Apps that
  register a check suite and never report (the Claude app does this on every
  PR) are ignored.
- Only the newest run of each check counts, per workflow file (like GitHub's
  required checks): a pr-policy run that failed and was re-run green after
  the body was fixed is green. Without `actions: read` main-watch cannot tell
  workflows apart, warns, and judges every run on its own (strict).
- At least one of the PR's own checks passed (skipped-only proves nothing;
  the shared `pr-policy` and `main-watch` jobs must be green but do not
  count, since they run on every PR), when the repo has any active workflow
  besides main-watch (`require-checks: auto`, the default; `true` or `false`
  to force it). The newest run of a workflow that was cancelled before any
  job ran is not green.
- Every name in the optional `required-checks` input (one exact check run
  name or status context per line, for example `Vitest (full suite)`) is
  present and green. A missing required check is not green.
- `ignore-checks` leaves checks out by name (globs). A glob that ignores
  every check (`*`) is refused unless `required-checks` names the checks that
  must still pass, and however the globs are written, a PR head where they
  left no check to judge is not green.
- **A new branch.** The push event lists at most 20 commits, so a branch
  created with 20 or more, or with none listed, is an alert.
- **Stacked PRs.** A commit of a child PR that was merged into its parent's
  branch (base: another branch, not main) reaches main inside the parent PR.
  main-watch finds that carrier (a PR merged into main in the same push whose
  head contains the commit, or by walking up the child's base branches) and
  judges the carrier's head, the code that actually landed.

Anything else, and any force push or branch deletion, opens one issue labeled
`main-watch` (later alerts comment on it). GitHub emails the owner. It never
reverts anything.

**Checks still running at merge time.** Automation that merges without
waiting (scheduled bots) can merge a PR while its
Vitest job is still queued. That is not a failure yet, so main-watch waits:
the commit gets a pending status, and the caller's hourly scheduled run
reads the branch's 50 newest commits and re-reads the checks of every one
still pending. It keeps paging until a whole page is older than the
pending timeout plus a day and holds no pending commit (a quiet page alone
is not enough), up to 500 commits; stopping there early is an alert. Green turns the status
green; a failure, or checks still not done `pending-timeout-minutes` (default
180) after the merge, flags it like any other. The `PR #N` in a pending
status is only a hint: the re-check uses PR N only when it was merged into
the watched branch and the commit is its merge commit, its head, or one of
its own commits; otherwise it judges the commit from scratch. It does not wait inside the
job: on a private repo the job may hold the repo's only self-hosted runner, the very
runner the queued check needs.

**Commit status.** Every commit main-watch judges gets a
`ci-policy/main-watch` status: success, failure or pending, linking to the
run. A flagged commit whose alert issue could not be opened stays pending, so
the re-check judges it again and retries the issue (and the run is red). The audit below uses it to tell "judged" from "never ran". Callers must
grant `statuses: write` and `actions: read` (the reusable workflow asks for
them, and a called workflow cannot get more than its caller grants).

**This repo's own main watch** runs with `ci-policy-ref` pinned to the commit
before the push (`github.event.before`; the scheduled re-check uses the first
parent of main's tip), so a push cannot change the code or allowlist it is
judged by. The limit: `uses: ./.github/workflows/main-watch.yml` is always
read from the pushed commit (GitHub allows no expression there), so a push
that rewrites that workflow file still runs its own version. Nothing inside
the repo can close that; the audit catches it instead, since any push that
changes a file under `.github/workflows/` is reported.

## Delivery numbers

Add `examples/delivery-numbers.yml` as `.github/workflows/delivery-numbers.yml`.
It runs weekly with the workflow token only and measures what a release
process costs, so slow machinery shows up as a number.

It reads the pull requests merged into the default branch in the last `days`
days and reports:

1. merges in the window;
2. median time from the last push to the merge, in minutes, for all of them
   and for the ones whose CI was green the first time. The clock starts at
   the newest committed date among the pull request's commits (a rebase or
   amend restamps it), or at the opening if that is later, so hours spent
   waiting for a go-ahead before the last update are not counted. The API
   has no push time, so a commit pushed long after it was made starts the
   clock early. A commit with no committed date fails the job;
3. the share that was green the first time: no check run failed or timed out
   on any commit of the pull request, reruns included. It cannot see commits
   removed by a force push, and it reads check runs, not commit statuses;
4. entries in the quarantine file, and how many are past their `expires` date (UTC);
5. open pull requests right now, counting only ready (not draft) ones into the
   default branch, the same set the merge rows count.

Release pull requests, whose head branch is exactly `release/YYYYMMDD-HHMMSS`
(eight digits, a dash, six digits), are left out of every count, merged and
open alike: a release tool cuts them, so their timing says nothing about how
long a person's change waits. A pull request whose head branch cannot be read
is counted.

It keeps one issue with the `label` label, titled "Delivery numbers need a
look". An open issue with that label but another title is never touched. It opens the issue, or comments on the open one, when any of these is
true, and closes it with a comment when none is:

- the first-time-green median, last push to merge, is over `max-median-minutes`;
- the first-time-green share is under `min-first-green-percent`;
- the quarantine file has an expired entry;
- nothing merged in the window while pull requests are open.

A week with no merges and no open pull requests is quiet. The issue, the job
log and the job summary hold the numbers and the crossed limits only: no
titles, branches, authors or links. A failed API read, a quarantine path that
is set but missing, a malformed quarantine file, a limit that is not a finite
number, or a merged pull request with 250 or more commits (GitHub lists only
the first 250, so its last push cannot be read) fails the job. A crossed
limit does not fail the job; the issue is the signal.

| Input | Default | Meaning |
| --- | --- | --- |
| `runs-on` | `'"ubuntu-latest"'` | JSON for runs-on |
| `ci-policy-ref` | empty | Leave it out: the job runs the code of the commit in `uses:`. See Pinning |
| `days` | `7` | Window length |
| `max-median-minutes` | `60` | Limit for the first-time-green median, last push to merge |
| `min-first-green-percent` | `80` | Lowest first-time-green share |
| `quarantine-file` | empty | Path in the calling repo to a JSON array of objects with `id` and `expires` (`YYYY-MM-DD`). Empty means no list |
| `label` | `delivery` | Label of the tracking issue, created when missing |

```yaml
on:
  schedule:
    - cron: 17 14 * * 1
  workflow_dispatch:
permissions:
  contents: read
  pull-requests: read
  checks: read
  issues: write
jobs:
  numbers:
    uses: drench44/ci-shared/.github/workflows/delivery-numbers.yml@<full sha> # main
    with:
      runs-on: '"ubuntu-latest"'
```

## Main watch audit

main-watch runs on each repo's own runner. If a self-hosted runner is down the
job sits queued (GitHub drops it after a day) and nobody hears about it.
`lib/ci_policy/main_watch_audit.py` covers that from outside: run hourly on a
GitHub-hosted runner, it reads a list of watched repos (a JSON file with each
repo's branch, caller workflow and `since`; see `load_repos`) and lists the
pushes to the watched branch from the last 72 hours (the repository activity
API). Each push tip older than 6 hours must carry a final
`ci-policy/main-watch` status set by GitHub Actions (creator
`github-actions[bot]`, read from the commit's full status list) whose link
points at a run of the watched workflow in that repo, on the watched branch,
started by the push (with that push's tip as its head) or by the schedule
(with a head that contains the commit). A final status needs a finished run
(success, or failure for a flag), and the run's commit must not have changed
that workflow file. Every workflow posts as `github-actions[bot]`, so the run
is what proves it. A manual `workflow_dispatch` re-check does not count for
the audit; let the scheduled run conclude instead. A status anyone or anything else set does not count, and neither does a main-watch run that left
no status (callers pinned to a main-watch too old to set one must update). A
commit inside a push (not its tip) still marked pending is reported too, and
so is any push that changes a file under `.github/workflows/` (it can change
or switch off main-watch itself), with one exception: a pure ci-shared pin
bump, landed as the merge (or squash) commit of a PR merged into the watched
branch with green checks. Green checks prove nothing about a rigged
workflow, so "pure" is checked on the whole file before and after: the only
lines that differ are job-level `uses: drench44/ci-shared/...@<sha>` lines
and that job's `with: ci-policy-ref:` where a caller still has one, one new
sha for the file, that sha is
on ci-shared's main, and the file uses no YAML anchors, aliases, merge keys,
extra documents or tabs. Anything else, a renamed, added or removed
workflow, a file list that may be cut short (100 or more files), or a file
that cannot be read, is reported. Only GitHub's own facts count for the PR:
it is merged, its merge commit is the push tip, its base is the watched
branch, every other commit in the push is one of the PR's own commits, and
every check run on the merged head passed (at least one from GitHub
Actions). Such a merge's own main-watch status is trusted too. A commit
inside a push with no final main-watch status (missing, forged or pending)
is reported. A rebase merge (new commit ids) or a
branch's first push is never vetted this way and is reported for a look. A
push that cannot be compared with the branch before it (a new branch, a lost
old tip, too many files) counts as a possible workflow change, a push whose
commits cannot all be read is reported, and so is a push with no readable
time. The push list must be read in full, and a push that cannot be read
turns the run red like a repo the token cannot read. The repos file is
checked too: a `since` in the future, a window the grace period empties, a
watched branch that does not exist, or a branch tip that moved inside the
window with no push listed is a problem; the lookback may be at most a year.

**Heartbeat.** The audit cannot report its own silence (a disabled schedule,
a broken token). In the repo that runs it, pass `audit-workflow:
main-watch-audit.yml` to that repo's main-watch: its hourly scheduled run
then alerts when the audit has not succeeded for `audit-max-age-hours`
(default 48). A problem that stays after its issue is closed is not
reported again; that is a known limit. Problems open one issue labeled
`main-watch-audit` in the repo running it (GitHub emails it), or comment on
the open one. Text copied into the issue cannot open or close an HTML
comment, and the "already reported" keys are read only from issues and
comments the audit itself wrote (`github-actions[bot]`, so run it with the
workflow's own token). A standing condition (a repo the token cannot read, a
missing or expiring token) is reported again whenever no audit issue is open.

The audit and its repo list live in a PRIVATE repo, so the list of watched
repos is never public. It reads the other repos with a fine-grained,
read-only personal access token (Metadata, Contents, Commit statuses,
Actions) and warns 14 days before the token expires.

### The allowlist

This file is public, so it holds public repos only. A private repo is never
in it, not even as a hash (a guess at a name could confirm it). Its rules
live in two private places instead:

- `.github/main-allowlist.json` in the repo itself (`{"rules": [...]}`, same
  rule shape), read by main-watch as it was at the push's old tip, and used
  only when main-watch passed that old tip. A change to it touches
  `.github/`, so it can only land through a PR.
- `~/.config/ci-policy/private-allowlist.json` on each machine that pushes
  to it (same shape as this file, with the plain repo name; your own file,
  mode 600), read by the git hooks. A reinstall keeps it.

Lookups take only a plain owner/name.

A rule can limit files two ways: `paths` (every changed file must match) and
`not_paths` (no changed file may match). Whatever a rule says, no commit that
touches `.github/**` is ever allowed without a PR, and a commit whose file
list GitHub truncated (300 files or more) never matches.

| Repo | Automation | Rule |
| --- | --- | --- |
| family-hub | `scripts/release.py`, pushed by hand with `git push --follow-tags` | subject `release: vX.Y.Z`, only `VERSION`, `CHANGELOG.md`, `src/family_hub/web/static/index.html` |

Every other automation pushes feature branches and lands through PRs
(scheduled bots, Dependabot). Nothing else
commits to main. Change the list through a PR here; all three guards pick it
up (reinstall the git hooks to refresh the local copy).

## Git hooks (every machine)

```sh
install/install-git-hooks.sh                    # Mac: every repo
install/install-git-hooks.sh --scope ~/workspace  # a shared box: only the dev clones
install/install-git-hooks.sh --check            # report problems, exit 1 if any
install/install-git-hooks.sh --uninstall        # undo, restoring repo hooks
```

The installer copies the code to `~/.config/ci-policy`, writes a wrapper for
every git hook name into `~/.config/git/hooks`, and points `core.hooksPath` at
it. On a shared box the scope keeps automation clones (timers that commit as
the same user outside `~/workspace`) untouched.

- **pre-commit** reads a file git calls binary as text for the secret scan
  (UTF-16 included) and refuses a text file over 5 MB it cannot scan. It
  blocks an em dash in any added line, a secret-shaped string
  (GitHub, AWS, Anthropic, OpenAI, Slack, Stripe, Google, Supabase and npm
  keys, private keys, JWTs such as Home Assistant tokens), and staged files
  named like secrets (`.env`, `id_rsa`, `*.p12`, ...; `.env.example` is fine).
  Escape hatches: `ci-policy: allow-secret` on a line with a fake key;
  `git config --add ci-policy.emdashAllow '<glob>'` or `linguist-vendored` for
  vendored upstream files; `git config --add ci-policy.secretAllow '<glob>'`.
- **pre-push** refuses any push that updates or deletes `main`/`master`,
  including `HEAD:main`, `refs/heads/main` and force pushes, unless every
  pushed commit is on the allowlist. Creating `main` on an empty remote (a new
  repo) is allowed. Humans can break glass with `CI_POLICY_ALLOW_MAIN_PUSH=1`.
  The repo comes from where the push really goes: `git remote get-url --push
  --all` (the pushurls, or the url when there are none, after `insteadOf` and
  `pushInsteadOf` rewriting) plus the URL git hands the hook. A fetch-only url
  never counts, so a fork (fetch from them, push to you) works, and so does a
  second push URL on a backup host. Only GitHub push URLs pick the allowlist;
  a push to main whose GitHub push URLs name repos with different allowlists
  is refused. `git config ci-policy.repo owner/name` only applies when every
  push URL is a path on this machine (test remotes); a `sha256:` value is
  refused. A host that is not GitHub (and an ssh alias that `ssh -G` does not
  resolve to github.com) gets no allowlist. Creating `main` is allowed only
  on a remote that is really empty (checked at the push URL). A ref line from
  git that cannot be read refuses the push.
- **Leak check** (on with `--private-owner <owner>`): unless every push URL
  is a path on this machine or a GitHub repo known to be private, the push
  may not name one of the owner's private repos in commit messages, added
  lines (read as text even when `.gitattributes` says `-diff`; a merge is
  diffed against its first parent), the paths of added, changed or renamed
  files, the ref name, or an annotated tag's message. A host whose
  visibility cannot be looked up counts as public, and the "known private"
  pass needs a URL that provably reaches GitHub: an ssh URL qualifies only
  when `ssh -G` shows GitHub with no proxy and git is not told to run another
  ssh command (`GIT_SSH_COMMAND`, `GIT_SSH`, `core.sshCommand`); a failing,
  missing or slow `ssh -G` proves nothing. "Private" is confirmed live with
  GitHub unless the visibility list is under 10 minutes old, so a repo made
  public since the last refresh is scanned. With several push URLs, each one
  not proven private is scanned for. A repo may name itself only when every
  such destination is that one GitHub repo of a configured owner. Which
  commits a new branch brings is read from the remote-tracking refs only
  when the push goes where the fetch came from; otherwise the destination
  is asked (or the whole history is scanned). The pre-push hook
  runs it; the Claude Code guard (`allow-check`) does not. The lists live only on the machine,
  in `~/.config/ci-policy` (mode 600): `private-names.txt`, `visibility.json`
  and `owners.txt`, refreshed daily by the hook. It fails closed: a missing,
  empty or unreadable name list, a refresh that finds no private repo, or a
  list older than 7 days that cannot be refreshed refuses the push until
  `ci-policy refresh-private` works. A refresh refuses a list that may be cut
  short (as many repos as its limit), an entry without a usable name and
  visibility, and an owner whose private repos all vanished; a name that
  stops being private stays on the list, with a warning. A push with no push
  URL, or a tag that cannot be read, is refused. A refresh that fails on a younger list warns, scans
  with the old list, and trusts none of its "private" verdicts. Owners are
  `ci-policy.privateOwner` in the global git config plus `owners.txt`, so
  unsetting the git config alone does not turn it off (a reinstall keeps the
  file; `--uninstall` removes it); when either cannot be read, the push is
  refused. When the shell's `gh` login sees only some repos (`GH_CONFIG_DIR` set to
  a limited token's folder), `git config --global ci-policy.ghConfigDir <folder>`
  names the login these reads use instead. Without it a refresh under `GH_CONFIG_DIR`,
  `GH_TOKEN` or `GITHUB_TOKEN` is refused, so the list never quietly misses a private
  repo. A folder that does not exist fails the refresh too. Humans
  can break glass for one push with `CI_POLICY_ALLOW_LEAK=1`.
- **Public push checks** (machine-local, off until configured). Every push
  to a destination the leak check counts as public (anything but a path on
  this machine or a GitHub repo confirmed private) also runs these, in every
  repo on the machine. Both settings are read from the global git config
  only, so a repo's own config can neither turn them on nor off, and nothing
  about them lives in any repo:
  - `ci-policy.forbiddenIdentity <text>` (repeatable, or
    `--forbid-identity <text>` at install): no pushed commit may contain
    `<text>`, ignoring case, in its author name, author email, committer
    name, committer email (the raw values GitHub shows, not `.mailmap`'s)
    or message (so a `Co-authored-by` trailer counts), and no pushed
    annotated tag may contain it in its tagger line or message. Content scans never see these fields. Typical values are a
    personal email address, or `<login>@`, which catches the `login@host.lan`
    address git makes up on a machine with no `user.email` set. It still
    runs on destinations the skip list below spares.
  - `ci-policy.publicPushScanner <absolute path>` (repeatable, or
    `--public-push-scanner <path>` at install): runs once per pushed ref as
    `<path> --push <repo top level> <rev-list words...>`, where the words name
    exactly the commits that ref brings, the same range the leak check reads
    (`<old>..<new>`, `<new> --not --remotes=origin`, or `<new> --not <tips>`
    read live from the destination). The name the ref gets there is in the
    environment as `CI_POLICY_PUSHED_REF`, so a scanner can check branch and
    tag names too. Its stdin is empty and its output goes to the terminal. Exit 0 passes; any other exit refuses the push. It fails
    closed: a scanner that is missing, not executable, not an absolute path,
    or still running after 15 minutes (`CI_POLICY_SCANNER_TIMEOUT` may only
    lower that) refuses the push, and `--check` reports
    it as a problem.
  - `ci-policy.publicPushScannerSkip <owner/name glob>` (repeatable): the
    extra scanner reads only new work when every public destination is a
    GitHub repo matching one of these, ignoring case (for example a fork of
    someone else's project whose existing content the scanner would always
    flag). Commits that a matching remote of the repo has right now (its tips
    are read live, and GitHub must confirm it is public) are left out
    of the range, and those remotes are passed as `--skip-from <remote>`
    before the range words, so the scanner can also leave out files they
    already hold unchanged. A scanner used with this setting must accept that
    option. With no matching remote, everything is scanned. The identity check
    and the leak check still run there.

  Once configured, the scanners and identities are also kept in
  `~/.config/ci-policy/public-checks.txt` (mode 600, kept by a reinstall),
  like the leak check's `owners.txt`, and the hook enforces the union of the
  two. Unsetting the git config alone (a fresh dotfile, a stray `--unset`)
  therefore never turns a check off silently; `--check` notes a kept value
  the git config lost. Turning one off means removing it from both. A blank
  `publicPushScanner` value or a kept file that cannot be read refuses the
  push.

  `CI_POLICY_ALLOW_LEAK=1` breaks glass for one push. A repo whose own
  pre-push hook runs the same scanner scans twice; that is slower, never
  weaker.
- **Chaining.** `core.hooksPath` makes git ignore `.git/hooks`, which would
  silently turn off each repo's own hooks. Every wrapper runs the repo's hook
  of the same name after the policy passes, with the same arguments and stdin.
  Repos that set their own `core.hooksPath` (family-hub and some private repos use
  `.githooks`) would otherwise
  shadow the global setting, so the installer moves that value to
  `ci-policy.chainHooksPath` and the dispatcher chains there. `--check` finds
  any repo that sets `core.hooksPath` again later (for example by rerunning
  its own `scripts/install-hooks.sh`, or `npm install` re-running husky);
  rerun the installer to fix it.
  `CI_POLICY_DEBUG=1 git hook run pre-commit` shows which repo hook a repo
  chains to.

A vendored upstream file can be exempt from the em dash check per machine
(`ci-policy.emdashAllow`); marking it `linguist-vendored` in the repo's
`.gitattributes` makes the exception travel with the repo.

## Deploy

`deploy/homelab-deploy <config>` runs one deploy from a per-repo config file
(`deploy/example.deploy.conf`; every setting is documented at the top of
`deploy/deploy-lib.sh`):

1. Refuses a shallow health gate. The config must name fields `/health` has
   to carry (`DL_HEALTH_REQUIRE`) and/or a data timestamp that must be recent
   (`DL_HEALTH_FRESH`). An endpoint that only says ok is how a deploy deleted
   a box's `.env` and a card vanished for a day.
2. Records the rollback point: tags each running image
   `<image>:pre-<time>-<sha>`, where `<image>` is that service's own
   `image:` from `docker compose config --format json` (or
   `<project>-<service>` for a build-only service), never an image of a
   service it depends on. After a healthy deploy the newest
   `DL_SNAPSHOT_KEEP` (default 5) such tags per image are kept; only the
   exact `pre-<YYYYMMDDTHHMMSSZ>-<12 hex>` shape is pruned, so hand-made
   `pre-*` tags stay. It also snapshots the compose directory on the box, and
   pushes git tag `rollback-point/<service>/<time>` on the commit the box was
   running.
3. Runs the config's `dl_sync`, then checks required files and env values on
   the box (`DL_REQUIRE_FILES=".env"`, `DL_REQUIRE_ENV=".env:HA_TOKEN"`)
   before anything restarts.
4. `docker compose up -d --build`, then polls health, and checks once more
   after `DL_HEALTH_SETTLE` seconds. If the app can report its commit,
   `DL_HEALTH_COMMIT` proves the new version is the one answering. A config
   can add a check the JSON cannot make by defining `dl_health_extra` (for
   example a headless page load over the LAN IP, or the ports a container
   publishes); it runs only once the JSON passes, and it never replaces it.
5. Healthy: records the commit on the box, pushes `deploy/<service>/<time>-<sha>`.
   Unhealthy: restores the files and images, recreates without building,
   judges the old version again, pushes `failed-deploy/<service>/<time>-<sha>`.

A rollback is judged by what the old version proved before the deploy, never
by more. It is probed with the full gate first: if it passed, the rollback
must pass the full gate again; if not (a version from before the gate, no
deploy record, a source already down), the rollback must answer liveness
(`DL_LIVENESS_URL`, for example `/health`), plus `dl_health_extra` if that
passed before. The log names the gate used. "SERVICE IS DOWN" is printed only
when liveness does not answer.

Git tags are pushed only to a remote known to be private (a GitHub remote is
asked with `gh api`; a local path counts as private; another host needs
`DL_TAG_REMOTE_PRIVATE=1`), or the deploy stops before changing anything. A
public repo sets `DL_TAG_PUSH=local`: the record goes into the deploying clone
as refs under `refs/deploy-history/` (not tags, which a release's
`--follow-tags` push would publish; list them with
`git for-each-ref refs/deploy-history`).
Every outcome is also appended to `deploys.log` in the service's state dir on
the box, so the record exists either way.

Exit codes: 0 ok; 1 rolled back and the old version passes what it passed
before; 2 down, liveness fails (manual command printed); 3 refused before
restarting; 4 deployed but a tag could not be made or pushed; 5 up but not as
intended (the rollback is incomplete, or the old version answers liveness but
fails a check it passed before); 6 nothing restarted, but the files a failed
sync put on the box could not be taken back off (the next restart would use
them).
`homelab-deploy <config> --health` runs the gate once against what runs now.

## Pinning

Every third-party action in this repo's workflows is pinned to a full commit
SHA (a docker action to its image digest) with a comment naming the version,
and `tests/test_workflows.py` fails on anything else. Dependabot
(`.github/dependabot.yml`) proposes updates, which keep the comment in step.

Callers pin ci-policy itself the same way, in one place: the SHA in `uses:`.
Each reusable workflow here checks out the policy code of the commit it was
called at (GitHub reports it as `job.workflow_sha`), so the workflow file and
the code it runs can not drift apart, and a tool that moves the `uses:` pin
moves the code with it. `examples/dependabot.yml` has Dependabot open one
grouped pull request a week for that. Dependabot does not rewrite a comment
beside the pin, so keep that comment to the branch name (`# main`), which
stays true. The `ci-policy-ref` input stays as an override and is empty by
default. Set it only to run another
commit's code (this repo's own main watch does, see Main watch) or on a
self-hosted runner too old to report `job.workflow_sha`; with neither value
the job fails and says so, and never falls back to a branch. A caller that
still passes `ci-policy-ref` must keep it equal to the SHA in `uses:`, and
should drop it, since Dependabot moves only `uses:`.

## Tests

```sh
cd tests && python3 -m unittest discover -s .   # policy, watch, audit, delivery numbers, allowlist, workflows, hook checks
bash tests/deploy/run-tests.sh                  # deploy library (stubbed docker/ssh/curl)
bash tests/git-hooks/run-tests.sh               # installer, dispatcher, hooks, real git
```

CI runs all three on Ubuntu and macOS (stock bash 3.2), plus shellcheck,
actionlint and an em dash check. This repo also runs its own PR policy from
the commit under test, and its own main watch from the commit before the push.
