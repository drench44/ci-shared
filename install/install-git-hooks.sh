#!/usr/bin/env bash
# Install, check, or remove the ci-policy global git hooks on this machine.
#
#   install/install-git-hooks.sh                 install for every repo (global core.hooksPath)
#   install/install-git-hooks.sh --scope ~/workspace
#                                                install only for repos under ~/workspace
#                                                (git includeIf), so automation clones
#                                                elsewhere on the box are untouched
#   install/install-git-hooks.sh --check         report; exit 1 if anything is off
#   install/install-git-hooks.sh --uninstall     undo everything, restoring repo hooks
#
# What install does:
#   1. Copies lib/ci_policy, policy/main-allowlist.json and git-hooks/dispatch
#      to --prefix (default ~/.config/ci-policy), plus bin/ci-policy.
#   2. Writes one small wrapper per git hook name into --hooks-dir (default
#      ~/.config/git/hooks). Each wrapper runs the dispatcher, which applies the
#      policy (pre-commit, pre-push) and then chains to the repo's own hook.
#   3. Points git at that directory: core.hooksPath in ~/.gitconfig, or with
#      --scope, an includeIf per scope directory.
#   4. Turns on fetch.prune (unless already set either way) so a pull notices
#      branches GitHub deleted, and adds `git tidy` (ci-policy tidy) unless
#      alias.tidy is already something else. The post-merge hook then deletes
#      local branches whose PR merged; opt out with git config ci-policy.tidy false.
#   5. Repos under the scan roots whose OWN config sets core.hooksPath (for
#      example .githooks) would shadow the global setting and skip the policy.
#      Install moves that value to ci-policy.chainHooksPath, so the dispatcher
#      still runs those hooks after the policy. --uninstall moves it back.
#
# Options:
#   --prefix DIR      where the code goes (default ~/.config/ci-policy)
#   --hooks-dir DIR   the global hooks directory (default ~/.config/git/hooks)
#   --scope DIR       repeatable; scoped install (see above)
#   --scan DIR        repeatable; roots searched for repos to migrate. Default:
#                     the scopes, else ~/Documents, ~/.claude and ~/workspace.
#   --private-owner O repeatable; turn on the private-name leak check for
#                     pushes to public repos (ci-policy.privateOwner) and
#                     fetch the name list (needs gh)
#   --public-push-scanner PATH
#                     repeatable; an absolute path to an extra scanner run on
#                     every push to a public destination, as
#                     PATH --push <repo> <rev-list words...> (exit 0 = clean).
#                     Stored as ci-policy.publicPushScanner in ~/.gitconfig
#   --forbid-identity TEXT
#                     repeatable; refuse a push to a public destination when a
#                     pushed commit's author or committer name or email (or a
#                     tag) contains TEXT, ignoring case
#                     (ci-policy.forbiddenIdentity in ~/.gitconfig)
#   --force           replace a core.hooksPath or hooks directory not made by ci-policy
#   --dry-run         print what would change, change nothing
set -euo pipefail

# Every hook git runs from a hooks directory, so each repo's own hook of that
# name keeps running through the chain. Server-side names matter because a
# global core.hooksPath applies to bare repos too. Left out on purpose:
# push-to-checkout and proc-receive, whose mere presence changes what git does
# (push-to-checkout replaces updateInstead's own working tree update).
HOOK_NAMES=(applypatch-msg pre-applypatch post-applypatch pre-commit pre-merge-commit
  prepare-commit-msg commit-msg post-commit pre-rebase post-checkout post-merge pre-push
  post-rewrite reference-transaction pre-auto-gc sendemail-validate post-index-change
  pre-receive update post-receive post-update)
MARK="ci-policy managed"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

PREFIX="$HOME/.config/ci-policy"
HOOKS_DIR="$HOME/.config/git/hooks"
SCOPES=()
SCANS=()
OWNERS=()
SCANNERS=()
IDENTITIES=()
MODE=install
FORCE=0
DRY=0

die() { echo "install-git-hooks: $*" >&2; exit 1; }
say() { echo "install-git-hooks: $*"; }
run() { if [[ $DRY == 1 ]]; then echo "  (dry run) $*"; else "$@"; fi; }

abspath() {
  local p="$1"
  # shellcheck disable=SC2088  # matching a literal "~/" prefix on purpose
  case "$p" in "~") p="$HOME" ;; "~/"*) p="$HOME/${p#\~/}" ;; esac
  [[ "$p" == /* ]] || p="$PWD/$p"
  printf '%s\n' "${p%/}"
}

while (($#)); do
  case "$1" in
    --prefix) PREFIX=$(abspath "${2:?}"); shift 2 ;;
    --hooks-dir) HOOKS_DIR=$(abspath "${2:?}"); shift 2 ;;
    --scope) SCOPES+=("$(abspath "${2:?}")"); shift 2 ;;
    --scan) SCANS+=("$(abspath "${2:?}")"); shift 2 ;;
    --check) MODE=check; shift ;;
    --uninstall) MODE=uninstall; shift ;;
    --private-owner) OWNERS+=("${2:?}"); shift 2 ;;
    --public-push-scanner) SCANNERS+=("$(abspath "${2:?}")"); shift 2 ;;
    --forbid-identity) IDENTITIES+=("${2:?}"); shift 2 ;;
    --force) FORCE=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done

if ((${#SCANS[@]} == 0)); then
  if ((${#SCOPES[@]})); then
    SCANS=("${SCOPES[@]}")
  else
    for d in "$HOME/Documents" "$HOME/.claude" "$HOME/workspace"; do
      [[ -d "$d" ]] && SCANS+=("$d")
    done
  fi
fi

INCLUDE_FILE="$PREFIX/gitconfig"

# Every git repo (main checkouts only; worktrees share their main repo's config).
find_repos() {
  local root
  for root in ${SCANS[@]+"${SCANS[@]}"}; do
    [[ -d "$root" ]] || continue
    find "$root" -maxdepth 4 -type d \( -name node_modules -o -name .venv \) -prune \
      -o -type d -name .git -print 2>/dev/null | sed 's|/\.git$||'
  done | sort -u
}

global_hooks_path() { git config --global --get core.hooksPath 2>/dev/null || true; }

scoped_includes() {
  # Prints "key value" for every includeIf that points at our include file.
  git config --global --get-regexp '^includeif\..*\.path$' 2>/dev/null \
    | awk -v f="$INCLUDE_FILE" '$2 == f' || true
}

write_wrapper() {
  local name="$1" file="$HOOKS_DIR/$1"
  cat >"$file" <<EOF
#!/usr/bin/env bash
# $MARK: global $name hook. Do not edit; reinstall from drench44/ci-shared.
CI_POLICY_HOOKS_DIR="\$(cd "\$(dirname "\$0")" && pwd -P)" \\
  exec "$PREFIX/git-hooks/dispatch" $name "\$@"
EOF
  chmod 755 "$file"
}

install_code() {
  local tmp sha
  sha=$(git -C "$SRC" rev-parse --short=12 HEAD 2>/dev/null || echo unknown)
  if [[ $DRY == 1 ]]; then echo "  (dry run) copy $SRC -> $PREFIX ($sha)"; return; fi
  mkdir -p "$(dirname "$PREFIX")"
  tmp=$(mktemp -d "$(dirname "$PREFIX")/.ci-policy-new.XXXXXX")
  mkdir -p "$tmp/lib/ci_policy" "$tmp/policy" "$tmp/git-hooks" "$tmp/bin"
  cp "$SRC"/lib/ci_policy/*.py "$tmp/lib/ci_policy/"
  cp "$SRC/policy/main-allowlist.json" "$tmp/policy/"
  cp "$SRC/git-hooks/dispatch" "$tmp/git-hooks/dispatch"
  cat >"$tmp/bin/ci-policy" <<EOF
#!/usr/bin/env bash
# $MARK: run a ci-policy local check (pre-commit, pre-push, allow-check, tidy).
# -I: never import from the current directory (a repo) or PYTHON* env.
exec python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); from ci_policy.local_hooks import main; sys.exit(main())' "$PREFIX/lib" "\$@"
EOF
  chmod 755 "$tmp/git-hooks/dispatch" "$tmp/bin/ci-policy"
  printf '[core]\n\thooksPath = %s\n' "$HOOKS_DIR" >"$tmp/gitconfig"
  printf 'source=%s\ncommit=%s\ninstalled=%s\n' "$SRC" "$sha" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    >"$tmp/installed.txt"
  # The leak check's machine-only lists live here too: keep them, or a
  # reinstall would forget the owners (and turn the check off).
  local keep
  for keep in owners.txt private-names.txt visibility.json private-allowlist.json public-checks.txt; do
    [[ -f "$PREFIX/$keep" ]] && cp -p "$PREFIX/$keep" "$tmp/$keep"
  done
  rm -rf "$PREFIX.old"
  [[ -e "$PREFIX" ]] && mv "$PREFIX" "$PREFIX.old"
  mv "$tmp" "$PREFIX"
  rm -rf "$PREFIX.old"
}

install_hooks_dir() {
  local f foreign=()
  if [[ -d "$HOOKS_DIR" ]]; then
    for f in "$HOOKS_DIR"/*; do
      [[ -e "$f" ]] || continue
      grep -q "$MARK" "$f" 2>/dev/null || foreign+=("$f")
    done
  fi
  if ((${#foreign[@]})); then
    [[ $FORCE == 1 ]] || die "$HOOKS_DIR has files ci-policy did not write: ${foreign[*]}. Move them or pass --force (they are backed up to $HOOKS_DIR.bak)."
    run mkdir -p "$HOOKS_DIR.bak"
    for f in "${foreign[@]}"; do run mv "$f" "$HOOKS_DIR.bak/"; done
  fi
  run mkdir -p "$HOOKS_DIR"
  local name
  for name in "${HOOK_NAMES[@]}"; do
    if [[ $DRY == 1 ]]; then echo "  (dry run) write $HOOKS_DIR/$name"; else write_wrapper "$name"; fi
  done
}

point_git_at_hooks() {
  local current
  current=$(global_hooks_path)
  if ((${#SCOPES[@]})); then
    if [[ -n "$current" && "$current" == "$HOOKS_DIR" ]]; then
      say "removing the unscoped global core.hooksPath (switching to scoped)"
      run git config --global --unset core.hooksPath
    elif [[ -n "$current" ]]; then
      say "note: global core.hooksPath is $current (not ours); scoped repos use ours via includeIf"
    fi
    local scope real
    for scope in "${SCOPES[@]}"; do
      run git config --global "includeIf.gitdir:$scope/.path" "$INCLUDE_FILE"
      # git matches includeIf against the resolved path of the repo, so a
      # scope reached through a symlink (macOS /var -> /private/var) needs its
      # real path too.
      real=$(cd "$scope" 2>/dev/null && pwd -P || true)
      if [[ -n "$real" && "$real" != "$scope" ]]; then
        run git config --global "includeIf.gitdir:$real/.path" "$INCLUDE_FILE"
      fi
      say "scoped: repos under $scope/ use $HOOKS_DIR"
    done
  else
    if [[ -n "$current" && "$current" != "$HOOKS_DIR" && $FORCE != 1 ]]; then
      die "global core.hooksPath is already $current. Pass --force to replace it."
    fi
    run git config --global core.hooksPath "$HOOKS_DIR"
    say "global: core.hooksPath = $HOOKS_DIR"
  fi
}

TIDY_ALIAS_MARK="# ci-policy tidy"

setup_tidy() {
  if [[ -z "$(git config --global --get fetch.prune 2>/dev/null || true)" ]]; then
    run git config --global fetch.prune true
    say "global: fetch.prune = true"
  fi
  local current
  current=$(git config --global --get alias.tidy 2>/dev/null || true)
  if [[ -z "$current" || "$current" == *"$TIDY_ALIAS_MARK"* ]]; then
    run git config --global alias.tidy "!\"$PREFIX/bin/ci-policy\" tidy \"\$@\" $TIDY_ALIAS_MARK"
  else
    say "note: alias.tidy is already '$current'; left alone (run $PREFIX/bin/ci-policy tidy)"
  fi
}

setup_leak_guard() {
  local o
  if ((${#OWNERS[@]})); then
    for o in "${OWNERS[@]}"; do
      git config --global --get-all ci-policy.privateOwner 2>/dev/null | grep -xF "$o" >/dev/null \
        || run git config --global --add ci-policy.privateOwner "$o"
    done
  fi
  # Owners are the git config plus the kept copy in owners.txt (which
  # refresh-private writes), so unsetting the git config alone keeps it on.
  local kept="$HOME/.config/ci-policy/owners.txt"
  [[ -n "$(git config --global --get-all ci-policy.privateOwner 2>/dev/null || true)" ]] \
    || [[ -s "$kept" ]] || return 0
  if [[ $DRY == 1 ]]; then echo "  (dry run) ci-policy refresh-private"; return; fi
  if "$PREFIX/bin/ci-policy" refresh-private; then
    say "leak check on: pushes to public repos may not name a private repo"
  else
    say "WARNING: could not fetch the private repo list; pushes to public repos are refused until 'ci-policy refresh-private' works"
  fi
}

# Machine-local checks on public pushes (lib/ci_policy/public_scan.py). Both
# live in the global git config only, never in a repo.
setup_public_scan() {
  local s i n m
  for s in ${SCANNERS[@]+"${SCANNERS[@]}"}; do
    [[ -f "$s" && -x "$s" ]] || die "--public-push-scanner $s is missing or not executable"
    git config --global --get-all ci-policy.publicPushScanner 2>/dev/null | grep -xF -- "$s" >/dev/null \
      || run git config --global --add ci-policy.publicPushScanner "$s"
  done
  for i in ${IDENTITIES[@]+"${IDENTITIES[@]}"}; do
    git config --global --get-all ci-policy.forbiddenIdentity 2>/dev/null | grep -xF -- "$i" >/dev/null \
      || run git config --global --add ci-policy.forbiddenIdentity "$i"
  done
  n=$(git config --global --get-all ci-policy.publicPushScanner 2>/dev/null | grep -c . || true)
  m=$(git config --global --get-all ci-policy.forbiddenIdentity 2>/dev/null | grep -c . || true)
  if ((n + m)); then
    say "public push checks on: $n extra scanner(s), $m forbidden identity value(s)"
  fi
}

migrate_repos() {
  local repo local_path
  while IFS= read -r repo; do
    [[ -n "$repo" ]] || continue
    local_path=$(git -C "$repo" config --local --get core.hooksPath 2>/dev/null || true)
    [[ -n "$local_path" ]] || continue
    if [[ "$local_path" == "$HOOKS_DIR" ]]; then
      run git -C "$repo" config --local --unset core.hooksPath
      continue
    fi
    say "migrating $repo: its core.hooksPath ($local_path) now runs as the chained hooks"
    run git -C "$repo" config --local ci-policy.chainHooksPath "$local_path"
    run git -C "$repo" config --local --unset core.hooksPath
  done < <(find_repos)
}

do_install() {
  command -v python3 >/dev/null || die "python3 is required"
  [[ -f "$SRC/lib/ci_policy/local_hooks.py" ]] || die "run this from a ci-policy checkout"
  install_code
  install_hooks_dir
  point_git_at_hooks
  setup_tidy
  setup_leak_guard
  setup_public_scan
  migrate_repos
  say "installed $(sed -n 's/^commit=//p' "$PREFIX/installed.txt" 2>/dev/null || echo '(dry run)') to $PREFIX"
}

do_uninstall() {
  local repo chain key current
  while IFS= read -r repo; do
    [[ -n "$repo" ]] || continue
    chain=$(git -C "$repo" config --local --get ci-policy.chainHooksPath 2>/dev/null || true)
    [[ -n "$chain" ]] || continue
    say "restoring $repo core.hooksPath = $chain"
    run git -C "$repo" config --local core.hooksPath "$chain"
    run git -C "$repo" config --local --unset ci-policy.chainHooksPath
  done < <(find_repos)
  current=$(global_hooks_path)
  [[ "$current" == "$HOOKS_DIR" ]] && run git config --global --unset core.hooksPath
  [[ "$(git config --global --get alias.tidy 2>/dev/null || true)" == *"$TIDY_ALIAS_MARK"* ]] \
    && run git config --global --unset alias.tidy
  while read -r key _; do
    [[ -n "$key" ]] || continue
    run git config --global --unset "$key"
  done < <(scoped_includes)
  if [[ -d "$HOOKS_DIR" ]]; then
    local f
    for f in "$HOOKS_DIR"/*; do
      [[ -e "$f" ]] && grep -q "$MARK" "$f" 2>/dev/null && run rm -f "$f"
    done
    run rmdir "$HOOKS_DIR" 2>/dev/null || true
  fi
  [[ -d "$PREFIX" ]] && run rm -rf "$PREFIX"
  say "uninstalled"
}

do_check() {
  local problems=0 current includes repo chain name
  if [[ -f "$PREFIX/installed.txt" ]]; then
    say "code: $PREFIX ($(sed -n 's/^commit=//p' "$PREFIX/installed.txt"))"
  else
    say "PROBLEM: not installed at $PREFIX"; problems=1
  fi
  for name in "${HOOK_NAMES[@]}"; do
    if [[ ! -x "$HOOKS_DIR/$name" ]] || ! grep -q "$MARK" "$HOOKS_DIR/$name"; then
      say "PROBLEM: $HOOKS_DIR/$name missing or not ours"; problems=1
    fi
  done
  current=$(global_hooks_path)
  includes=$(scoped_includes)
  if [[ "$current" == "$HOOKS_DIR" ]]; then
    say "global: core.hooksPath = $HOOKS_DIR"
  elif [[ -n "$includes" ]]; then
    say "scoped:"; printf '%s\n' "$includes" | sed 's/^/  /'
  else
    say "PROBLEM: git is not pointed at $HOOKS_DIR"; problems=1
  fi
  local s
  while IFS= read -r s; do
    [[ -n "$s" ]] || continue
    if [[ "$s" != /* || ! -f "$s" || ! -x "$s" ]]; then
      say "PROBLEM: ci-policy.publicPushScanner $s is missing, not executable or not absolute, so every push to a public repo is refused"
      problems=1
    else
      say "public push scanner: $s"
    fi
  done < <({ git config --global --type=path --get-all ci-policy.publicPushScanner 2>/dev/null || true
             sed -n 's/^scanner //p' "$PREFIX/public-checks.txt" 2>/dev/null || true; } | awk '!seen[$0]++')
  # The kept copy says which checks were configured; one missing from the git
  # config is still enforced (the hook uses the union), so say so.
  local kept
  while IFS= read -r kept; do
    [[ -n "$kept" ]] || continue
    git config --global --get-all ci-policy.forbiddenIdentity 2>/dev/null | grep -ixF -- "$kept" >/dev/null \
      || say "note: a forbidden identity kept in $PREFIX/public-checks.txt is not in the git config; it is still enforced"
  done < <(sed -n 's/^identity //p' "$PREFIX/public-checks.txt" 2>/dev/null || true)
  local scoped
  while IFS= read -r repo; do
    [[ -n "$repo" ]] || continue
    # Any scope nearer than global (local, worktree) shadows the policy.
    scoped=$(git -C "$repo" config --show-scope --get-all core.hooksPath 2>/dev/null \
      | awk -v ours="$HOOKS_DIR" '($1 == "local" || $1 == "worktree") && $2 != ours' || true)
    chain=$(git -C "$repo" config --local --get ci-policy.chainHooksPath 2>/dev/null || true)
    if [[ -n "$scoped" ]]; then
      say "PROBLEM: $repo sets its own core.hooksPath ($(printf '%s' "$scoped" | tr '\n' ' ')), so the policy is skipped there; rerun install"
      problems=1
    elif [[ -n "$chain" ]]; then
      say "ok: $repo chains to $chain"
    fi
  done < <(find_repos)
  return "$problems"
}

case "$MODE" in
  install) do_install ;;
  uninstall) do_uninstall ;;
  check) do_check ;;
esac
