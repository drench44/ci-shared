# shellcheck shell=bash
# deploy-lib.sh: shared homelab docker compose deploy with a real health gate
# and automatic rollback. Canonical source: drench44/ci-shared deploy/deploy-lib.sh
DL_LIB_VERSION="2.3.0"
#
# Most repos should not source this directly: write a small config file and
# run deploy/homelab-deploy <config> (see deploy/example.deploy.conf).
#
# Why it exists: a health endpoint that always says "ok" hides a broken
# deploy. On 2026-09-17 a deploy deleted a box's .env, the app still answered
# /health with ok, and a card silently vanished for a day. So this library
# refuses to run with a shallow health check: the config must name fields the
# health response has to carry (DL_HEALTH_REQUIRE) and/or a timestamp that
# must be recent (DL_HEALTH_FRESH), and it can require files and env values on
# the box before anything restarts (DL_REQUIRE_FILES, DL_REQUIRE_ENV).
#
# What one deploy does (dl_run):
#   1. Preflight: settings complete, tools present, git tree clean, health
#      gate not shallow.
#   2. Rollback point: tag each service's running image
#      <image>:pre-<UTC time>-<sha> (<image> = that service's own image:,
#      or <project>-<service> when it only has build:; <sha> = the commit
#      being deployed; after a healthy deploy the newest DL_SNAPSHOT_KEEP
#      such tags per image are kept), snapshot the compose directory
#      to a tarball on the box, and create + push git tag
#      rollback-point/<service>/<UTC time> on the commit that was running
#      (read from the box's state file). Git now records what to go back to.
#   3. dl_sync, if the config defines it (for example rsync the repo to the box).
#   4. Required files and env values on the box. Missing: restore the
#      snapshot and stop before anything restarts.
#   5. docker compose up -d --build.
#   6. Poll the health URL until every requirement holds (and dl_health_extra,
#      if the config defines it, passes), or time out; after DL_HEALTH_SETTLE
#      seconds check once more.
#   7. Healthy: record the new commit in the box state file, create + push
#      git tag deploy/<service>/<UTC time>-<sha>.
#      Not healthy: restore the snapshot, retag the pre- image back onto
#      the compose image name, recreate without building, judge the old
#      version again (see "Judging a rollback"), and create + push git tag
#      failed-deploy/<service>/<time>-<sha>.
#   Every outcome is also appended to deploys.log in the box state dir, so
#   the box keeps the record even where git tags stay local (DL_TAG_PUSH).
#
# Judging a rollback. Before anything changes, the version running now is
# probed with the full gate. A rollback is then judged by what THAT version
# proved, never by more:
#   - it passed the full gate: the rollback must pass the full gate again
#     (the commit check uses the box's deployed-commit record);
#   - it did not (a version from before the gate, a deploy record it never
#     had, a source already down): the rollback must answer liveness
#     (DL_LIVENESS_URL), plus dl_health_extra if that passed before too.
#   The log says which gate judged it. SERVICE IS DOWN is printed only when
#   nothing answers HTTP at all after the rollback. A process that answers
#   with a non-2xx status (a 503 while it warms up) is up: exit 5, with the
#   command to re-check it, never "down".
#   (2026-09-23: the first real family-hub deploy rolled back a hub with no
#   deploy record, judged it by the new gate it could never pass, waited
#   330 s and printed SERVICE IS DOWN while the wall was up and serving.)
#
# Warm-up. A fixed health window cannot fit a service whose first answer
# waits on an outside feed: the deploy, and the rollback judged by the same
# window, both failed while the app was alive and still starting (2026-12-01,
# 180 s, a feed waiting on its first fetch). A service can say so: when a
# probe fails but the app reports it is warming up (DL_HEALTH_WARMING true on
# the JSON, or, for a liveness probe, the process answers HTTP with a status
# the service names in DL_LIVENESS_WARMING_CODES, default 503), the deadline
# stretches to DL_HEALTH_WARMUP_TIMEOUT, and only when that is set above
# DL_HEALTH_TIMEOUT. A probe that fails any other way (connection refused,
# a timeout, a JSON gate failing while the app does not claim to be warming)
# keeps the plain DL_HEALTH_TIMEOUT. The stretch applies to the deploy and to
# the rollback.
#
# Exit codes of dl_run:
#   0  deployed, healthy, tags pushed
#   1  deploy was unhealthy (or dl_sync failed), rolled back, and the old
#      version passes what it passed before the deploy
#   2  DOWN: after the rollback (or with nothing to roll back to) liveness
#      does not answer
#   3  config or precondition problem; nothing was restarted (box files restored)
#   4  deployed and healthy, but a git tag could not be created or pushed
#   5  up but not as intended: the service answers liveness (or, after a
#      rollback, answers HTTP with a non-2xx status: up, not ready), but the rollback
#      is incomplete (a service had no rollback point, the files could not be
#      put back) or the old version fails a check it passed before the deploy
#   6  nothing restarted, but dl_sync's files could not be taken back off the
#      box: the running containers are fine, the NEXT restart is not. Put the
#      files back by hand (the message says how) before anything restarts.
#
# Settings:
#   DL_SERVICE          required. Name used in tags, state and messages.
#   DL_COMPOSE_DIR      required. Directory with the compose file (on DL_REMOTE if set).
#   DL_REMOTE           ssh host that runs docker. Empty = local docker.
#   DL_SERVICES         compose services to deploy and roll back. Empty = all.
#   DL_COMPOSE_ARGS     extra args after "docker compose", e.g. "-f prod.yml -p hub".
#   DL_UP_ARGS          default "up -d --build".
#   DL_HEALTH_URL       required. URL polled after the deploy.
#   DL_HEALTH_REQUIRE   jq paths (space or newline separated) that must be present
#                       and truthy in the JSON response, e.g.
#                       ".integrations.home_assistant.ok .laundry.washer".
#   DL_HEALTH_FRESH     "<jq path> <max age seconds>" lines: a timestamp (ISO 8601
#                       with Z or an offset, or epoch seconds/ms) that must be at
#                       most that old, e.g. ".weather.observed_at 5400".
#   DL_HEALTH_JQ        optional extra jq predicate; every value it yields must be
#                       true, and it must yield at least one.
#   DL_HEALTH_COMMIT    optional jq path to the commit the app reports it runs;
#                       it must match the deployed commit (full or short sha).
#                       The only proof the NEW version answered; set it if the
#                       app can report its commit.
#   DL_HEALTH_PROBLEMS  jq path to the app's own list of problems, added to a
#                       failed check's reason. Default .problems; absent = nothing.
#   DL_HEALTH_SETTLE    seconds to wait after the first healthy answer, then
#                       check again (catches crash loops). Default 10.
#   DL_HEALTH_SHALLOW_OK=1  allow a gate with none of the three above (not advised).
#   DL_HEALTH_FROM      "local" (curl here, default) or "remote" (curl on DL_REMOTE,
#                       for services bound to the box's loopback only).
#   DL_LIVENESS_URL     URL that answers 2xx whenever the process is up (for
#                       example /health), the least a rolled-back version must
#                       prove. Default: DL_HEALTH_URL answering 2xx at all.
#                       Fetched the same way as DL_HEALTH_URL (DL_HEALTH_FROM).
#   DL_PRE_PROBE_TRIES  tries of the full gate on the version running before the
#                       deploy (DL_HEALTH_INTERVAL apart) before a rollback to
#                       it is judged by liveness instead. Default 3.
#   DL_HEALTH_TIMEOUT   seconds to wait for healthy. Default 120.
#   DL_HEALTH_WARMING   optional jq predicate over the health JSON: true means
#                       the app says it is still starting up (for example
#                       '.feed.status == "waiting"'). Only meaningful with
#                       DL_HEALTH_WARMUP_TIMEOUT.
#   DL_HEALTH_WARMUP_TIMEOUT  seconds to wait when the last failed probe was a
#                       warm-up (see "Warm-up"). Default: DL_HEALTH_TIMEOUT,
#                       so a config that sets nothing waits exactly as before.
#   DL_LIVENESS_WARMING_CODES  HTTP statuses (space or comma separated) a
#                       liveness probe may answer while the process is starting
#                       up, which stretch the deadline like DL_HEALTH_WARMING.
#                       Default 503. A 404, 500, 502 or a squatter on the port
#                       never stretches it. Needs DL_HEALTH_WARMUP_TIMEOUT.
#                       Empty means the default; anything else must be 3-digit
#                       codes, so a trailing comma or "5xx" exits 3.
#   DL_HEALTH_INTERVAL  seconds between polls. Default 5.
#   DL_REQUIRE_FILES    files (relative to DL_COMPOSE_DIR) that must exist and be
#                       non-empty on the box before restarting, e.g. ".env config.json".
#   DL_REQUIRE_ENV      "file:VAR" items: VAR must have a non-empty value in that
#                       env file on the box, e.g. ".env:HA_TOKEN".
#   DL_SNAPSHOT         1 (default) = tar the compose dir before dl_sync and restore
#                       it on rollback. Files dl_sync ADDS are left in place.
#   DL_SNAPSHOT_EXCLUDE paths (tar --exclude patterns) left out of the snapshot,
#                       e.g. "./data ./photos". Keep big data out.
#   DL_SNAPSHOT_KEEP    snapshots kept per service, and pre-<stamp>-<sha> image
#                       tags kept per image repo (pruned after a healthy
#                       deploy). Default 5.
#   DL_STATE_DIR        state dir on the box. Default
#                       $HOME/.local/state/homelab-deploy/<service> (box's $HOME).
#   DL_GIT_DIR          repo being deployed. Default: current directory.
#   DL_SHA              optional; if set it must equal HEAD (the checkout is what ships).
#   DL_GIT_REMOTE       where tags are pushed. Default origin.
#   DL_TAG_PUSH         1 = create and push git tags (default); local = record
#                       them in DL_GIT_DIR as refs/deploy-history/<name>, not
#                       as tags (a release's --follow-tags push would publish
#                       tags), never pushed; 0 = no tags.
#                       Pushing is refused (exit 3 before anything changes)
#                       unless the remote is known to be private: a GitHub
#                       remote is asked (gh api) and must be private; a local
#                       path or file:// URL counts as private; any other host
#                       needs DL_TAG_REMOTE_PRIVATE=1. A deploy history does
#                       not belong in a public repo, so a public repo's config
#                       sets DL_TAG_PUSH=local (or, only when that is really
#                       intended, DL_TAG_PUSH_PUBLIC=1). Every push URL of the
#                       remote is checked (pushurl, pushInsteadOf), and only
#                       a deploy checks (--health makes no tags).
#   DL_TAG_PUSH_PUBLIC=1    allow pushing tags to a PUBLIC remote (not advised).
#   DL_TAG_REMOTE_PRIVATE=1 the remote is private but not on GitHub.
#   DL_ALLOW_DIRTY      1 = allow deploying with uncommitted changes. Default 0.
# Hooks:
#   dl_sync             optional shell function, run after the rollback point is
#                       recorded and before the restart. Non-zero = roll back files.
#   dl_health_extra     optional shell function, a check the JSON cannot make (a
#                       headless page load over the LAN, the ports a container
#                       publishes). Runs in a subshell on every probe, only after
#                       the JSON requirements hold, with the response body as $1
#                       and DL_FULL_SHA set to the commit being judged (empty for
#                       --health). Non-zero = unhealthy; its last output lines are
#                       the reason. It must bound its own run time (ssh
#                       ConnectTimeout, timeout -k): the poll waits for it. It
#                       adds to the gate, it never replaces it: a config with
#                       only this hook is still refused as shallow. When the
#                       version running before a deploy fails the JSON gate,
#                       the hook is run on its own (with $1 empty) to learn
#                       whether a rollback to that version must pass it.

dl_log()  { printf '[deploy %s] %s\n' "${DL_SERVICE:-?}" "$*" >&2; }
dl_warn() { printf '[deploy %s] WARNING: %s\n' "${DL_SERVICE:-?}" "$*" >&2; }
dl_err()  { printf '[deploy %s] ERROR: %s\n' "${DL_SERVICE:-?}" "$*" >&2; }

# Quote a directory for a remote shell, keeping a leading ~ expandable.
# shellcheck disable=SC2088  # the ~ is printed for the remote shell to expand
_dl_remote_dir() {
  local dir="$1"
  if [[ "$dir" == "~" ]]; then
    printf '~'
  elif [[ "$dir" == "~/"* ]]; then
    printf '~/%q' "${dir#\~/}"
  else
    printf '%q' "$dir"
  fi
}

# Every ssh here runs with -n (stdin from /dev/null). None of them needs
# input, and ssh otherwise reads stdin: called inside a `while read` loop it
# swallowed the rest of the loop's input, so a rollback of several services
# on a remote box retagged and recreated only the FIRST one and still called
# the service "rolled back" if that one answered. Found by the first real
# rollback drill, 2026-09-23 (a three-service stack came back on the bad web
# image).

# Run a bash snippet inside DL_COMPOSE_DIR, locally or over ssh. Extra
# arguments become $1.. of the snippet.
dl_sh() {
  local script="$1"; shift
  if [[ -n "${DL_REMOTE:-}" ]]; then
    local args=""
    (($#)) && args=$(printf ' %q' "$@")
    ssh -n -o BatchMode=yes "$DL_REMOTE" \
      "cd $(_dl_remote_dir "$DL_COMPOSE_DIR") && bash -c $(printf '%q' "$script") dl-sh$args"
  else
    local dir="${DL_COMPOSE_DIR/#\~/$HOME}"
    (cd "$dir" && bash -c "$script" dl-sh "$@")
  fi
}

# Run "docker <args>" in DL_COMPOSE_DIR, locally or over ssh.
dl_docker() {
  if [[ -n "${DL_REMOTE:-}" ]]; then
    local quoted
    quoted=$(printf '%q ' "$@")
    ssh -n -o BatchMode=yes "$DL_REMOTE" "cd $(_dl_remote_dir "$DL_COMPOSE_DIR") && docker $quoted"
  else
    local dir="${DL_COMPOSE_DIR/#\~/$HOME}"
    (cd "$dir" && docker "$@")
  fi
}

dl_compose() {
  # shellcheck disable=SC2086  # DL_COMPOSE_ARGS is a word list on purpose
  dl_docker compose ${DL_COMPOSE_ARGS:-} "$@"
}

# The services this deploy touches, one per line.
dl_services() {
  if [[ -n "${DL_SERVICES:-}" ]]; then
    # shellcheck disable=SC2086  # a space-separated list on purpose
    printf '%s\n' $DL_SERVICES
  else
    dl_compose config --services
  fi
}

# Split an image reference into repo and tag ("latest" when none).
# A colon only starts a tag when no slash follows it (registry:5000/x has no tag).
_dl_split_image() {
  local ref="$1" repo tag
  ref="${ref%%@*}"
  if [[ "${ref##*/}" == *:* ]]; then
    repo="${ref%:*}"
    tag="${ref##*:}"
  else
    repo="$ref"
    tag="latest"
  fi
  printf '%s %s\n' "$repo" "$tag"
}

# The image name compose runs for a service: the image: key of that service's
# own entry in the compose config, or, for a build-only service, the name
# compose gives the image it builds, <project>-<service>. Prints the reason
# and returns 1 when there is no single answer.
#
# Never `config --images <svc>`: it also lists the images of the services
# <svc> depends_on, in no set order. On 2026-09-23 it answered a project's
# web with the database image first, so the running WEB image was tagged
# timescale/timescaledb:pre-..., and a rollback would have retagged the
# database's image name onto the old web image.
# --no-env-resolution keeps env_file values (secrets) out of the output.
# (Compose v5.4 and v5.5 have it; a compose
# without it fails here, before anything restarts.)
dl_image_for() {
  local svc="$1" json out
  json=$(dl_compose config --no-env-resolution --format json "$svc") \
    || { printf 'docker compose config --format json %s failed' "$svc"; return 1; }
  # shellcheck disable=SC2016  # a jq program; $s and $c are jq variables
  if ! out=$(printf '%s' "$json" | jq -r --arg s "$svc" '
      (.services // {})[$s] as $c
      | if $c == null then "ERROR: the compose config has no service \($s)"
        elif ($c.image | type) == "string" and $c.image != "" then $c.image
        elif $c.build != null and (.name | type) == "string" and .name != "" then "\(.name)-\($s)"
        else "ERROR: service \($s) has neither an image nor a build (or the config has no project name)" end' 2>&1); then
    printf 'the compose config for %s is not the JSON expected: %s' "$svc" "${out:0:200}"
    return 1
  fi
  if [[ "$out" == ERROR:* ]]; then printf '%s' "${out#ERROR: }"; return 1; fi
  if [[ -z "$out" || "$out" == *$'\n'* || "$out" == *[[:space:]]* ]]; then
    printf 'the compose config gave %s no single image name (got "%s")' "$svc" "${out:0:200}"
    return 1
  fi
  # A digest pin (x@sha256:...) cannot be rolled back by retagging: compose
  # would still run the digest the file names, so the rollback would report
  # success and change nothing. Refuse it until the library handles digests.
  if [[ "$out" == *@* ]]; then
    printf 'service %s is pinned by digest (%s); this library can only roll back a tag' "$svc" "$out"
    return 1
  fi
  printf '%s\n' "$out"
}

# Image id of the service's running container, empty when none is running.
dl_running_image_id() {
  local svc="$1" cid
  cid=$(dl_compose ps -q "$svc" | head -n 1) || return 1
  [[ -n "$cid" ]] || return 0
  dl_docker inspect --format '{{.Image}}' "$cid"
}

_dl_trim() { local s="$1"; s="${s#"${s%%[![:space:]]*}"}"; printf '%s' "${s%"${s##*[![:space:]]}"}"; }

dl_preflight() {
  local missing=()
  [[ -n "${DL_SERVICE:-}" ]] || missing+=(DL_SERVICE)
  [[ -n "${DL_COMPOSE_DIR:-}" ]] || missing+=(DL_COMPOSE_DIR)
  [[ -n "${DL_HEALTH_URL:-}" ]] || missing+=(DL_HEALTH_URL)
  if (( ${#missing[@]} )); then
    dl_err "missing settings: ${missing[*]}"
    return 3
  fi
  if [[ ! "$DL_SERVICE" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    dl_err "DL_SERVICE '$DL_SERVICE' must be letters, digits, dot, dash or underscore"
    return 3
  fi
  case "${DL_HEALTH_FROM:-local}" in
    local|remote) ;;
    *) dl_err "DL_HEALTH_FROM must be local or remote, not '${DL_HEALTH_FROM}'"; return 3 ;;
  esac
  if [[ "${DL_HEALTH_FROM:-local}" == remote && -z "${DL_REMOTE:-}" ]]; then
    dl_err "DL_HEALTH_FROM=remote needs DL_REMOTE"; return 3
  fi
  local jq_extra
  jq_extra=$(_dl_trim "${DL_HEALTH_JQ:-}")
  if [[ -z "$(_dl_trim "${DL_HEALTH_REQUIRE:-}")" && -z "$(_dl_trim "${DL_HEALTH_FRESH:-}")" ]] \
     && [[ -z "$jq_extra" || "$jq_extra" == "." || "$jq_extra" == "true" ]] \
     && [[ "${DL_HEALTH_SHALLOW_OK:-0}" != 1 ]]; then
    dl_err "the health gate is shallow: set DL_HEALTH_REQUIRE (fields that prove the app works, such as a configured integration) and/or DL_HEALTH_FRESH (a data timestamp that must be recent). An endpoint that only says ok is how a deploy once deleted a box's .env unnoticed."
    return 3
  fi
  local line path age
  while IFS= read -r line; do
    line=$(_dl_trim "$line"); [[ -n "$line" ]] || continue
    read -r path age <<<"$line"
    if [[ -z "$path" || ! "$age" =~ ^[0-9]+$ ]]; then
      dl_err "DL_HEALTH_FRESH line '$line' must be '<jq path> <max age seconds>'"; return 3
    fi
  done <<<"${DL_HEALTH_FRESH:-}"
  local warming
  warming=$(_dl_trim "${DL_HEALTH_WARMING:-}")
  if [[ -n "$warming" ]]; then
    # Syntax only: runtime errors on the null input of this check are fine.
    if ! jq -n "try ($warming) catch null" >/dev/null 2>&1; then
      dl_err "DL_HEALTH_WARMING is not a valid jq expression: $warming"; return 3
    fi
  fi
  if [[ -n "$warming" && -z "${DL_HEALTH_WARMUP_TIMEOUT:-}" ]]; then
    dl_warn "DL_HEALTH_WARMING is set without DL_HEALTH_WARMUP_TIMEOUT, so it has no effect"
  elif [[ -z "$warming" && -n "${DL_HEALTH_WARMUP_TIMEOUT:-}" ]]; then
    dl_warn "DL_HEALTH_WARMUP_TIMEOUT is set without DL_HEALTH_WARMING; only a liveness answer with a DL_LIVENESS_WARMING_CODES status (default 503) will use it"
  fi
  if [[ ! "$(_dl_trim "${DL_LIVENESS_WARMING_CODES:-503}")" =~ ^[0-9]{3}([ ,]+[0-9]{3})*$ ]]; then
    dl_err "DL_LIVENESS_WARMING_CODES must be HTTP status codes like '503' or '503 504', not '${DL_LIVENESS_WARMING_CODES}'"; return 3
  fi
  local name val
  for name in DL_HEALTH_TIMEOUT DL_HEALTH_WARMUP_TIMEOUT DL_SNAPSHOT_KEEP; do
    val="${!name:-}"
    if [[ -n "$val" && ! "$val" =~ ^[0-9]+$ ]]; then
      dl_err "$name must be a whole number, not '$val'"; return 3
    fi
  done
  if [[ "${DL_SNAPSHOT_KEEP:-5}" -lt 1 ]]; then
    dl_err "DL_SNAPSHOT_KEEP must be at least 1 (the snapshot just taken is the rollback point)"
    return 3
  fi
  for name in DL_HEALTH_INTERVAL DL_HEALTH_SETTLE; do
    val="${!name:-}"
    if [[ -n "$val" && ! "$val" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
      dl_err "$name must be a number of seconds, not '$val'"; return 3
    fi
  done
  local tool
  for tool in curl jq git tar; do
    command -v "$tool" >/dev/null 2>&1 || { dl_err "$tool is not installed"; return 3; }
  done
  [[ -n "${DL_REMOTE:-}" ]] || command -v docker >/dev/null 2>&1 \
    || { dl_err "docker is not installed (set DL_REMOTE to deploy over ssh)"; return 3; }
  local gitdir="${DL_GIT_DIR:-.}"
  if ! git -C "$gitdir" rev-parse --git-dir >/dev/null 2>&1; then
    dl_err "DL_GIT_DIR '$gitdir' is not a git repository"; return 3
  fi
  local porcelain
  porcelain=$(git -C "$gitdir" status --porcelain) \
    || { dl_err "git status failed in $gitdir"; return 3; }
  if [[ "${DL_ALLOW_DIRTY:-0}" != 1 && -n "$porcelain" ]]; then
    dl_err "the working tree has uncommitted changes; commit them first (or DL_ALLOW_DIRTY=1)"
    return 3
  fi
  DL_FULL_SHA=$(git -C "$gitdir" rev-parse --verify "HEAD^{commit}" 2>/dev/null) \
    || { dl_err "cannot resolve HEAD in $gitdir"; return 3; }
  if [[ -n "${DL_SHA:-}" ]]; then
    # The deploy ships the checkout (dl_sync copies files), so the commit it
    # records must be the checkout's HEAD.
    local want
    want=$(git -C "$gitdir" rev-parse --verify "${DL_SHA}^{commit}" 2>/dev/null) \
      || { dl_err "cannot resolve commit '$DL_SHA'"; return 3; }
    if [[ "$want" != "$DL_FULL_SHA" ]]; then
      dl_err "DL_SHA $DL_SHA is not HEAD ($DL_FULL_SHA); check it out first, the deploy ships the checkout"
      return 3
    fi
  fi
  DL_SHORT_SHA="${DL_FULL_SHA:0:12}"
  # A typo in a jq path must be a config error now, not an "unhealthy" deploy
  # that rolls back a working service later. jq exits 3 on a compile error.
  local compile_rc=0 compile_err
  compile_err=$(jq -n "$(_dl_health_program)" 2>&1 >/dev/null) || compile_rc=$?
  if [[ $compile_rc == 3 ]]; then
    dl_err "the health gate does not compile as jq (check DL_HEALTH_REQUIRE, DL_HEALTH_FRESH, DL_HEALTH_JQ; paths cannot contain spaces): ${compile_err:0:300}"
    return 3
  fi
  DL_STAMP=$(date -u +%Y%m%dT%H%M%SZ)
  return 0
}


# Tags pushed to DL_GIT_REMOTE must never land in a public repo by accident:
# a deploy history (every deploy, failure and rollback of a house service,
# with times) is house data. Checked in preflight, so a refused push stops
# the deploy before anything changes. (2026-09-23: the first family-hub
# deploy pushed a failed-deploy tag to the PUBLIC engine repo.)
_dl_check_tag_remote() {
  case "${DL_TAG_PUSH:-1}" in
    0|local) return 0 ;;
    1) ;;
    *) dl_err "DL_TAG_PUSH must be 1, local or 0, not '${DL_TAG_PUSH}'"; return 1 ;;
  esac
  [[ "${DL_TAG_PUSH_PUBLIC:-0}" == 1 ]] && return 0
  local gitdir="${DL_GIT_DIR:-.}" remote="${DL_GIT_REMOTE:-origin}" urls url
  # Where a push really goes: the push URL(s) (pushurl, pushInsteadOf), not
  # the fetch URL. Every one of them must be private.
  urls=$(git -C "$gitdir" remote get-url --push --all "$remote" 2>/dev/null) || urls=""
  if [[ -z "$urls" ]]; then
    dl_err "DL_GIT_REMOTE '$remote' is not a remote of $gitdir (or set DL_TAG_PUSH=local)"
    return 1
  fi
  while IFS= read -r url; do
    [[ -n "$url" ]] || continue
    _dl_url_is_private "$url" || return 1
  done <<<"$urls"
  return 0
}

# One push URL: 0 when it is known to be private, else says why and returns 1.
_dl_url_is_private() {
  local url="$1" slug vis
  case "$url" in
    /*|./*|../*|file://*) return 0 ;;
  esac
  if [[ "$url" =~ github\.com[:/]([^/]+/[^/]+)$ ]]; then
    slug="${BASH_REMATCH[1]%.git}"
    if ! command -v gh >/dev/null 2>&1; then
      dl_err "cannot tell whether $slug is private (gh is not installed), so its deploy tags will not be pushed. Install gh, or set DL_TAG_PUSH=local (the record stays in this clone)."
      return 1
    fi
    if ! vis=$(gh api "repos/$slug" --jq .private 2>&1); then
      dl_err "cannot tell whether $slug is private (gh api: ${vis:0:200}), so its deploy tags will not be pushed. Fix gh auth, or set DL_TAG_PUSH=local."
      return 1
    fi
    if [[ "$vis" == true ]]; then
      return 0
    fi
    if [[ "$vis" == false ]]; then
      dl_err "$slug is PUBLIC: deploy tags (rollback-point/, deploy/, failed-deploy/) would publish this service's deploy history. Set DL_TAG_PUSH=local in the config (the record stays in this clone; the box keeps deploys.log), or DL_TAG_PUSH_PUBLIC=1 if publishing them is intended."
      return 1
    fi
    dl_err "gh api repos/$slug answered '${vis:0:80}' for .private, not true or false; not pushing tags there. Set DL_TAG_PUSH=local."
    return 1
  fi
  if [[ "${DL_TAG_REMOTE_PRIVATE:-0}" == 1 ]]; then
    return 0
  fi
  dl_err "cannot tell whether $url is private, so deploy tags will not be pushed there. Set DL_TAG_REMOTE_PRIVATE=1 if it is, or DL_TAG_PUSH=local."
  return 1
}

# The state dir expression, expanded by the shell that runs dl_sh.
_dl_state_dir() {
  if [[ -n "${DL_STATE_DIR:-}" ]]; then
    printf '%s' "$DL_STATE_DIR"
  else
    # shellcheck disable=SC2016  # $HOME is expanded on the box, not here
    printf '%s' '$HOME/.local/state/homelab-deploy/'"$DL_SERVICE"
  fi
}

# The commit the box says is deployed now. Prints the sha, or nothing when the
# box has no record yet. Returns 1 when the record could not be read at all.
dl_read_deployed_sha() {
  local out
  out=$(dl_sh "f=\"$(_dl_state_dir)/deployed-sha\"; if [ -f \"\$f\" ]; then cat \"\$f\"; else echo NONE; fi") \
    || return 1
  out=$(printf '%s\n' "$out" | head -n 1)
  [[ "$out" == NONE ]] && return 0
  printf '%s' "$out" | tr -cd '0-9a-f'
}

dl_write_deployed_sha() {
  dl_sh "d=\"$(_dl_state_dir)\"; mkdir -p \"\$d\" && printf '%s\n' \"\$1\" >\"\$d/deployed-sha.tmp\" && mv \"\$d/deployed-sha.tmp\" \"\$d/deployed-sha\"" \
    "$DL_FULL_SHA"
}

# Append one line to deploys.log in the box state dir. Best effort: the log
# is a record, never a reason to fail a deploy, but a failure is said.
dl_log_event() {
  local line
  line="$(date -u +%Y-%m-%dT%H:%M:%SZ) $DL_SERVICE $* stamp=${DL_STAMP:-?}"
  dl_sh "d=\"$(_dl_state_dir)\"; mkdir -p \"\$d\" && printf '%s\n' \"\$1\" >>\"\$d/deploys.log\"" "$line" \
    || dl_warn "could not append to $(_dl_state_dir)/deploys.log on the box: $line"
  return 0
}

# Tag every service's running image as <repo>:pre-<stamp>-<sha>. Each run tags
# what runs NOW, so redeploying an older commit never reuses a stale tag.
# Sets DL_PRE (lines of "service repo tag pre-tag") and DL_UNRECORDED.
dl_record_pre() {
  DL_PRE=""
  DL_UNRECORDED=""
  DL_PRE_TAG="pre-$DL_STAMP-$DL_SHORT_SHA"
  local svc image id repo tag services tagged=$'\n' prev
  services=$(dl_services) || { dl_err "could not list compose services"; return 1; }
  for svc in $services; do
    image=$(dl_image_for "$svc") || { dl_err "could not read the image name for $svc: $image"; return 1; }
    read -r repo tag <<<"$(_dl_split_image "$image")"
    id=$(dl_running_image_id "$svc") || { dl_err "could not inspect $svc"; return 1; }
    if [[ -z "$id" ]]; then
      dl_warn "$svc is not running, so it has no rollback point"
      DL_UNRECORDED+="$svc "
      continue
    fi
    # Two services on one image repo share one pre- tag. That is only a
    # rollback point for both when they run the same image; otherwise the
    # second tag would replace the first and a rollback would put both
    # services on the second one's image.
    prev=$(printf '%s' "$tagged" | awk -v r="$repo" '$1==r{print $2; exit}')
    if [[ -n "$prev" && "$prev" != "$id" ]]; then
      dl_err "$svc and another service both use $repo but run different images ($prev, $id); one pre- tag cannot roll both back"
      return 1
    fi
    tagged+="$repo $id"$'\n'
    dl_docker tag "$id" "$repo:$DL_PRE_TAG" \
      || { dl_err "could not tag $svc's running image as $repo:$DL_PRE_TAG"; return 1; }
    dl_log "rollback point: $svc runs $repo:$DL_PRE_TAG"
    DL_PRE+="$svc $repo $tag"$'\n'
  done
  return 0
}

# Keep only the newest DL_SNAPSHOT_KEEP pre- tags per image repo, counting
# the one this run made. Runs only after a healthy deploy. Best effort: a
# failure is a warning, never a failed deploy.
#   - Only tags this library writes, exactly pre-<YYYYMMDDTHHMMSSZ>-<12 hex>.
#     Hand-made tags (pre-port-abc, pre-radar-v4) are never touched.
#   - Never the tag this run made (it is the rollback point just printed).
#   - Newest by the UTC stamp in the name, so the order is the deploy order.
#   - Per repo: two stacks that deploy the same image share its count.
#   - docker rmi of a tag only drops the name while another tag or a
#     container still uses the image; the image goes when nothing does.
dl_prune_pre_tags() {
  local keep="${DL_SNAPSHOT_KEEP:-5}" svc repo tag old tags seen=" " pruned
  while read -r svc repo tag; do
    [[ -n "$svc" ]] || continue
    # Two services on one image repo: prune it once.
    [[ "$seen" == *" $repo "* ]] && continue
    seen+="$repo "
    if ! tags=$(dl_docker image ls --format '{{.Tag}}' "$repo" </dev/null); then
      dl_warn "could not list the tags of $repo, so its old pre- tags were not pruned"
      continue
    fi
    pruned=$(printf '%s\n' "$tags" \
      | grep -E '^pre-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}$' | grep -vxF "$DL_PRE_TAG" \
      | LC_ALL=C sort -r | tail -n +"$keep") || true
    while IFS= read -r old; do
      [[ -n "$old" ]] || continue
      if dl_docker rmi "$repo:$old" </dev/null >/dev/null; then
        dl_log "pruned old rollback tag $repo:$old (keeping the newest $keep)"
      else
        dl_warn "could not remove old tag $repo:$old"
      fi
    done <<<"$pruned"
  done <<<"${DL_PRE:-}"
  return 0
}

# Tar the compose dir into the state dir. Sets DL_SNAPSHOT_FILE.
dl_snapshot() {
  DL_SNAPSHOT_FILE=""
  [[ "${DL_SNAPSHOT:-1}" == 1 ]] || return 0
  local excludes=() p
  # shellcheck disable=SC2086  # a word list on purpose
  for p in ${DL_SNAPSHOT_EXCLUDE:-}; do excludes+=("--exclude=$p"); done
  local name="snapshot-$DL_STAMP-$DL_SHORT_SHA.tgz"
  # $1 = file name, $2 = how many to keep, the rest = tar excludes.
  local script
  script="d=\"$(_dl_state_dir)\"; mkdir -p \"\$d\" || exit 1
f=\"\$1\" keep=\"\$2\"; shift 2
tar -czf \"\$d/\$f.tmp\" \"\$@\" --exclude=./.git . || { rm -f \"\$d/\$f.tmp\"; exit 1; }
mv \"\$d/\$f.tmp\" \"\$d/\$f\" || exit 1
ls -1t \"\$d\"/snapshot-*.tgz 2>/dev/null | tail -n +\$((keep + 1)) | while IFS= read -r old; do rm -f \"\$old\"; done
exit 0"
  if ! dl_sh "$script" "$name" "${DL_SNAPSHOT_KEEP:-5}" ${excludes[@]+"${excludes[@]}"}; then
    dl_err "could not snapshot $DL_COMPOSE_DIR"
    return 1
  fi
  DL_SNAPSHOT_FILE="$name"
  dl_log "rollback point: files snapshot $(_dl_state_dir)/$name"
  return 0
}

# Put the compose dir back from the snapshot. Returns 1 if that failed, 2 if
# there is no snapshot (DL_SNAPSHOT=0), 0 when restored.
dl_restore_snapshot() {
  if [[ -z "${DL_SNAPSHOT_FILE:-}" ]]; then
    dl_warn "no files snapshot (DL_SNAPSHOT=0), so the compose directory was NOT restored"
    return 2
  fi
  if dl_sh "tar -xzf \"$(_dl_state_dir)/\$1\" -C ." "$DL_SNAPSHOT_FILE"; then
    dl_log "restored the compose directory from $DL_SNAPSHOT_FILE"
    return 0
  fi
  dl_err "could not restore the compose directory from $DL_SNAPSHOT_FILE"
  return 1
}

# Every DL_REQUIRE_FILES file exists and is non-empty; every DL_REQUIRE_ENV
# variable has a non-empty value. Prints each problem.
dl_check_required() {
  [[ -n "$(_dl_trim "${DL_REQUIRE_FILES:-}${DL_REQUIRE_ENV:-}")" ]] || return 0
  local script
  script=$(cat <<'SCRIPT'
bad=0
for f in $1; do
  [ -s "$f" ] || { echo "missing or empty: $f"; bad=1; }
done
for item in $2; do
  f=${item%%:*}; v=${item#*:}
  if [ ! -s "$f" ]; then echo "missing or empty: $f (needed for $v)"; bad=1; continue; fi
  val=$(grep -E "^[[:space:]]*(export[[:space:]]+)?$v=" "$f" | tail -n 1 | sed -E 's/^[^=]*=//; s/[[:space:]]+#.*$//' | tr -d "\"' \t\r")
  [ -n "$val" ] || { echo "$f has no value for $v"; bad=1; }
done
exit $bad
SCRIPT
)
  local out
  if out=$(dl_sh "$script" "${DL_REQUIRE_FILES:-}" "${DL_REQUIRE_ENV:-}" 2>&1); then
    return 0
  fi
  local line
  while IFS= read -r line; do [[ -n "$line" ]] && dl_err "required on the box: $line"; done <<<"$out"
  return 1
}

# Text safe inside a jq string literal.
_dl_jq_text() { local t="${1//\\/\\\\}"; printf '%s' "${t//\"/\\\"}"; }

# jq program: true when every requirement holds; otherwise prints the first
# failure as a string and exits 1. Every check collects ALL values a path
# yields, so a path that yields nothing (an empty array, a select that drops
# everything) fails instead of silently passing.
_dl_health_program() {
  # shellcheck disable=SC2016  # a jq program; its $vars are jq variables
  local prog='def epoch:
  if type == "number" then (if . > 100000000000 then . / 1000 else . end)
  elif type == "string" then
    (sub("\\.[0-9]+"; "")) as $s
    | if ($s | test("Z$")) then ($s | fromdateiso8601)
      elif ($s | test("[+-][0-9]{2}:?[0-9]{2}$")) then
        ($s[0:19] + "Z" | fromdateiso8601)
        - (($s | capture("(?<sign>[+-])(?<h>[0-9]{2}):?(?<m>[0-9]{2})$")) as $o
           | (($o.h | tonumber) * 3600 + ($o.m | tonumber) * 60)
             * (if $o.sign == "+" then 1 else -1 end))
      else ($s[0:19] + "Z" | fromdateiso8601) end
  else null end;
def bad: . == null or . == false or . == "";
[ ' first=1 p age txt
  local path
  # shellcheck disable=SC2086  # a word list on purpose
  for path in ${DL_HEALTH_REQUIRE:-}; do
    [[ $first == 1 ]] || prog+=', '
    first=0
    txt=$(_dl_jq_text "$path")
    prog+="([ try ($path) catch null ] as \$vs | if (\$vs | length) == 0 or (\$vs | any(bad)) then \"required $txt is missing or false\" else empty end)"
  done
  local line
  while IFS= read -r line; do
    line=$(_dl_trim "$line"); [[ -n "$line" ]] || continue
    read -r p age <<<"$line"
    [[ $first == 1 ]] || prog+=', '
    first=0
    txt=$(_dl_jq_text "$p")
    prog+="([ try ($p) catch null ] as \$ts | [ \$ts[] | (try epoch catch null) ] as \$es"
    prog+=" | if (\$es | length) == 0 or (\$es | any(. == null)) then \"fresh $txt is missing or not a timestamp\""
    prog+=" elif (\$es | map(. - now) | max) > 300 then \"fresh $txt is in the future (\\(((\$es | map(. - now) | max) / 60 | floor)) min ahead); the clock or the value is wrong\""
    prog+=" elif (\$es | map(now - .) | max) > $age then \"fresh $txt is \\(((\$es | map(now - .) | max) / 60 | floor)) min old (limit $age s)\" else empty end)"
  done <<<"${DL_HEALTH_FRESH:-}"
  if [[ -n "$(_dl_trim "${DL_HEALTH_JQ:-}")" ]]; then
    [[ $first == 1 ]] || prog+=', '
    first=0
    prog+="([ try (${DL_HEALTH_JQ}) catch false ] as \$ok | if (\$ok | length) > 0 and (\$ok | all(. == true)) then empty else \"DL_HEALTH_JQ predicate is not true\" end)"
  fi
  if [[ -n "$(_dl_trim "${DL_HEALTH_COMMIT:-}")" && -n "${DL_FULL_SHA:-}" ]]; then
    [[ $first == 1 ]] || prog+=', '
    txt=$(_dl_jq_text "$DL_HEALTH_COMMIT")
    prog+="([ try (${DL_HEALTH_COMMIT}) catch null ] as \$cs | if (\$cs | length) == 1 and (\$cs[0] | type) == \"string\" and (\$cs[0] | length) >= 7 and (\"$DL_FULL_SHA\" | startswith(\$cs[0])) then empty else \"commit $txt is \\(\$cs | tostring), not the deployed $DL_SHORT_SHA\" end)"
  fi
  prog+=' ] | if length == 0 then true else (.[0] | halt_error(1)) end'
  printf '%s' "$prog"
}

# GET a URL (here, or on DL_REMOTE with DL_HEALTH_FROM=remote). Prints the
# body; on failure prints "request failed: <why>" and returns 1.
_dl_fetch() {
  # stderr is kept apart from the body: a curl or ssh warning must never be
  # read as the response.
  local url="$1" body errf ok=1
  errf=$(mktemp "${TMPDIR:-/tmp}/dl-health.XXXXXX") || { printf 'mktemp failed'; return 1; }
  if [[ "${DL_HEALTH_FROM:-local}" == remote ]]; then
    body=$(ssh -n -o BatchMode=yes -o LogLevel=ERROR "$DL_REMOTE" \
      "curl -fsS --max-time 10 $(printf '%q' "$url")" 2>"$errf") || ok=0
  else
    body=$(curl -fsS --max-time 10 "$url" 2>"$errf") || ok=0
  fi
  if [[ $ok == 0 ]]; then
    printf 'request failed: %s' "$(head -c 200 "$errf" | tr '\n' ' ')"
    rm -f "$errf"
    return 1
  fi
  rm -f "$errf"
  printf '%s' "$body"
}

# Run dl_health_extra once in a subshell with the body as $1. Prints the
# reason on failure.
_dl_extra_once() {
  local out rc=0
  # stderr is kept with stdout because that is where a failing check says why.
  out=$(dl_health_extra "${1:-}" 2>&1) || rc=$?
  (( rc == 0 )) && return 0
  out=$(printf '%s\n' "$out" | grep -v '^[[:space:]]*$' | tail -n 3 | tr '\n' ' ')
  printf 'dl_health_extra failed (exit %s): %s' "$rc" "$(_dl_trim "${out:0:400}")"
  return 1
}

# The liveness URL (see DL_LIVENESS_URL).
_dl_liveness_url() { printf '%s' "${DL_LIVENESS_URL:-$DL_HEALTH_URL}"; }

# The HTTP status a URL answers with, fetched like _dl_fetch does: 000 when
# nothing answered (refused, timed out, no route), else the status code.
_dl_http_code() {
  local url="$1" code
  if [[ "${DL_HEALTH_FROM:-local}" == remote ]]; then
    code=$(ssh -n -o BatchMode=yes -o LogLevel=ERROR "$DL_REMOTE" \
      "curl -sS -o /dev/null -w '%{http_code}' --max-time 10 $(printf '%q' "$url")" 2>/dev/null) || code=000
  else
    code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "$url" 2>/dev/null) || code=000
  fi
  [[ "$code" =~ ^[0-9]{3}$ ]] || code=000
  printf '%s' "$code"
}

# True when the last dl_live_once recorded an HTTP status: the process answers,
# with a non-2xx status (a 503 while it warms up). It reads the status that
# probe saw; it makes no request.
_dl_last_live_answered() {
  local c
  c=$(cat "${DL_LIVE_CODE_FILE:-/dev/null}" 2>/dev/null) || return 1
  [[ "$c" =~ ^[0-9]{3}$ && "$c" != 000 ]]
}

# A probe calls this when the app says it is warming up; dl_wait_healthy reads it.
# $1 says which probe saw it, for the log.
_dl_note_warming() {
  [[ -n "${DL_WARM_FILE:-}" ]] && printf '%s' "${1:-}" >"$DL_WARM_FILE"
  return 0
}

# True when a warm-up window is configured longer than the plain one.
_dl_warmup_configured() {
  local w="${DL_HEALTH_WARMUP_TIMEOUT:-}"
  [[ -n "$w" && "$w" =~ ^[0-9]+$ ]] && (( w > ${DL_HEALTH_TIMEOUT:-120} ))
}

# One liveness probe: the process answers 2xx. Prints the reason on failure.
# The status of the probe is kept in $DL_LIVE_CODE_FILE (set by dl_run for the
# rollback), so the verdict "up, not ready" vs "down" needs no second request
# later. Only a status the service names in DL_LIVENESS_WARMING_CODES
# (default 503), with a warm-up window configured, counts as warming up.
dl_live_once() {
  local url out code="000" c
  url=$(_dl_liveness_url)
  if ! out=$(_dl_fetch "$url"); then
    # The status is read only when someone uses it (the rollback verdict or
    # the warm-up stretch); a pre-deploy probe makes no second request.
    [[ -z "${DL_LIVE_CODE_FILE:-}${DL_WARM_FILE:-}" ]] || code=$(_dl_http_code "$url")
    [[ -z "${DL_LIVE_CODE_FILE:-}" ]] || printf '%s' "$code" >"$DL_LIVE_CODE_FILE"
    if [[ "$code" != 000 ]]; then
      out="$out (HTTP $code: the process answers but is not ready)"
      if [[ -n "${DL_WARM_FILE:-}" ]] && _dl_warmup_configured; then
        for c in $(_dl_trim "${DL_LIVENESS_WARMING_CODES:-503}" | tr ',' ' '); do
          [[ "$c" == "$code" ]] && _dl_note_warming "liveness probe answered HTTP $code"
        done
      fi
    fi
    printf 'liveness %s: %s' "$url" "$out"
    return 1
  fi
  [[ -z "${DL_LIVE_CODE_FILE:-}" ]] || printf '200' >"$DL_LIVE_CODE_FILE"
  return 0
}

# One probe of what a rolled-back version must prove when it did not pass
# the full gate before the deploy: liveness, plus dl_health_extra when
# DL_ROLLBACK_EXTRA=1 (it passed before). Prints the reason on failure.
dl_rollback_live_once() {
  dl_live_once || return 1
  [[ "${DL_ROLLBACK_EXTRA:-0}" == 1 ]] || return 0
  _dl_extra_once ""
}

# One health probe. Prints the reason on failure. Returns 1 when the request
# or the JSON gate fails, 2 when only dl_health_extra fails.
dl_health_once() {
  local body
  body=$(_dl_fetch "$DL_HEALTH_URL") || { printf '%s' "$body"; return 1; }
  if ! printf '%s' "$body" | jq -e . >/dev/null 2>&1; then
    printf 'response is not JSON: %s' "${body:0:200}"
    return 1
  fi
  local why said
  if ! why=$(printf '%s' "$body" | jq -e "$(_dl_health_program)" 2>&1 >/dev/null); then
    # The gate names only its first failed check; the app's own account of
    # what is wrong (DL_HEALTH_PROBLEMS, default .problems) says why.
    said=$(printf '%s' "$body" | jq -r "(${DL_HEALTH_PROBLEMS:-.problems}) // empty
      | if type == \"array\" then map(tostring) | join(\"; \") else tostring end" 2>/dev/null) || said=""
    said=$(_dl_trim "${said:0:400}")
    if [[ -n "${DL_WARM_FILE:-}" ]] && _dl_warmup_configured && [[ -n "$(_dl_trim "${DL_HEALTH_WARMING:-}")" ]] \
       && [[ "$(printf '%s' "$body" | jq -r "try (${DL_HEALTH_WARMING}) catch false" 2>/dev/null)" == true ]]; then
      _dl_note_warming "health probe: the app says it is warming up"
      said="${said:+$said; }the app says it is still warming up"
    fi
    printf '%s' "${why:-health program failed}${said:+ (the app says: $said)}"
    return 1
  fi
  declare -F dl_health_extra >/dev/null || return 0
  [[ "${DL_SKIP_EXTRA:-0}" == 1 ]] && return 0
  # A subshell, so the hook cannot change the deploy's own variables or traps.
  _dl_extra_once "$body" || return 2
  return 0
}

# Poll a probe (default dl_health_once) until it passes or DL_HEALTH_TIMEOUT
# seconds pass, then check once more after DL_HEALTH_SETTLE seconds (an app
# that answers and then crash-loops). $2 names the gate in the log.
dl_wait_healthy() {
  local probe="${1:-dl_health_once}" what="${2:-$DL_HEALTH_URL}"
  local timeout="${DL_HEALTH_TIMEOUT:-120}" interval="${DL_HEALTH_INTERVAL:-5}"
  local settle="${DL_HEALTH_SETTLE:-10}" warmup="${DL_HEALTH_WARMUP_TIMEOUT:-}"
  [[ -n "$warmup" ]] || warmup=$timeout
  local start=$SECONDS reason tries=0 limit label="" warmf rc=0 stretched="" why
  warmf=$(mktemp "${TMPDIR:-/tmp}/dl-warm.XXXXXX") || warmf=""
  if [[ -z "$warmf" ]] && (( warmup > timeout )); then
    dl_warn "could not create a temp file, so the warm-up window is disabled for this check (plain ${timeout}s)"
  fi
  rm -f "$warmf"
  while :; do
    tries=$((tries + 1))
    DL_WARM_FILE="$warmf"; export DL_WARM_FILE
    if reason=$("$probe"); then
      if [[ "$settle" != 0 && "$settle" != 0.0 ]]; then
        sleep "$settle"
        if ! reason=$("$probe"); then
          dl_err "healthy once, then not healthy ${settle}s later: $reason"
          rc=1
          break
        fi
      fi
      dl_log "healthy after $tries check(s): $what"
      break
    fi
    # The last failed probe says whether the app is warming up (a longer
    # allowance) or failing (the plain one).
    limit=$timeout label=""
    if [[ -n "$warmf" && -e "$warmf" ]] && (( warmup > timeout )); then
      limit=$warmup label=" (warm-up window)"
      if [[ -z "$stretched" ]]; then
        stretched=1; why=$(cat "$warmf" 2>/dev/null)
        dl_log "warm-up window applies (${why:-warming}): waiting up to ${warmup}s instead of ${timeout}s"
      fi
    fi
    if (( SECONDS - start >= limit )); then
      dl_err "not healthy after ${limit}s${label} ($tries checks). Last: $reason"
      rc=1
      break
    fi
    rm -f "$warmf"
    sleep "$interval"
  done
  unset DL_WARM_FILE
  [[ -z "$warmf" ]] || rm -f "$warmf"
  return "$rc"
}

# The exact commands that put the recorded files and images back.
dl_rollback_command() {
  [[ -n "${DL_PRE:-}" ]] || { echo "(no image rollback point was recorded)"; return 0; }
  local svc repo tag cmds="" svcs=""
  while read -r svc repo tag; do
    [[ -n "$svc" ]] || continue
    cmds+="docker tag $repo:$DL_PRE_TAG $repo:$tag && "
    svcs+=" $svc"
  done <<<"$DL_PRE"
  local compose_args="" restore=""
  [[ -n "${DL_COMPOSE_ARGS:-}" ]] && compose_args=" $DL_COMPOSE_ARGS"
  [[ -n "${DL_SNAPSHOT_FILE:-}" ]] && restore="tar -xzf $(_dl_state_dir)/$DL_SNAPSHOT_FILE -C . && "
  local inner="cd $DL_COMPOSE_DIR && ${restore}${cmds}docker compose${compose_args} up -d --no-build --force-recreate${svcs}"
  if [[ -n "${DL_REMOTE:-}" ]]; then
    printf "ssh %s '%s'\n" "$DL_REMOTE" "$inner"
  else
    printf '%s\n' "$inner"
  fi
}

# Put the recorded images back and recreate those services without building.
dl_rollback() {
  [[ -n "${DL_PRE:-}" ]] || { dl_err "no image rollback point was recorded"; return 1; }
  local svc repo tag svcs=()
  while read -r svc repo tag; do
    [[ -n "$svc" ]] || continue
    dl_docker tag "$repo:$DL_PRE_TAG" "$repo:$tag" </dev/null \
      || { dl_err "could not retag $repo:$DL_PRE_TAG"; return 1; }
    svcs+=("$svc")
  done <<<"$DL_PRE"
  dl_compose up -d --no-build --force-recreate "${svcs[@]}" \
    || { dl_err "docker compose up during rollback failed"; return 1; }
  return 0
}

# Create and push an annotated tag. Usage: dl_git_tag <tag> <commit> <message>
dl_git_tag() {
  [[ "${DL_TAG_PUSH:-1}" == 0 ]] && return 0
  local gitdir="${DL_GIT_DIR:-.}" tag="$1" commit="$2" msg="$3"
  if [[ "${DL_TAG_PUSH:-1}" == local ]]; then
    # NOT a tag: a release's `--follow-tags` push (how the public engines
    # release) would publish an annotated tag on a pushed commit, and
    # `--tags` any tag. A ref under refs/deploy-history/ is left alone by
    # every default push. List them: git for-each-ref refs/deploy-history
    local full obj
    full=$(git -C "$gitdir" rev-parse --verify "$commit^{commit}" 2>/dev/null) \
      && obj=$(printf 'object %s\ntype commit\ntag %s\ntagger homelab-deploy <homelab-deploy@localhost> %s +0000\n\n%s\n' \
                 "$full" "$tag" "$(date +%s)" "$msg" | git -C "$gitdir" mktag 2>/dev/null) \
      && git -C "$gitdir" update-ref "refs/deploy-history/$tag" "$obj" \
      || { dl_err "could not record refs/deploy-history/$tag in $gitdir"; return 1; }
    dl_log "recorded refs/deploy-history/$tag in $gitdir (DL_TAG_PUSH=local: a private ref, never pushed)"
    return 0
  fi
  git -C "$gitdir" tag -a "$tag" "$commit" -m "$msg" \
    || { dl_err "could not create git tag $tag"; return 1; }
  # Never a credential prompt in the middle of a deploy: fail, and say so.
  GIT_TERMINAL_PROMPT=0 git -C "$gitdir" push -q "${DL_GIT_REMOTE:-origin}" "refs/tags/$tag" </dev/null \
    || { dl_err "created $tag but could not push it; run: git push ${DL_GIT_REMOTE:-origin} refs/tags/$tag"; return 1; }
  dl_log "git tag $tag"
  return 0
}

# Tag the commit the box was running before this deploy, so git records the
# rollback point. Unknown (first deploy with this library) is a warning.
dl_tag_rollback_point() {
  [[ "${DL_TAG_PUSH:-1}" == 0 ]] && return 0
  local prev="${DL_PREV_SHA:-}" gitdir="${DL_GIT_DIR:-.}"
  if [[ "${DL_PREV_READ_FAILED:-0}" == 1 ]]; then
    dl_warn "could not read the box's deployed-commit record, so git gets no rollback-point tag this time"
    return 1
  fi
  if [[ -z "$prev" ]]; then
    dl_warn "the box does not record which commit it runs yet (first deploy with this library); only the image and file snapshot mark the rollback point"
    return 0
  fi
  if ! git -C "$gitdir" cat-file -e "$prev^{commit}" 2>/dev/null; then
    dl_warn "the box says it runs $prev, which this clone does not have; not tagging it"
    return 0
  fi
  dl_git_tag "rollback-point/$DL_SERVICE/$DL_STAMP" "$prev" \
    "Running on $DL_SERVICE before deploying $DL_SHORT_SHA at $DL_STAMP. Images: <image>:$DL_PRE_TAG. Files: ${DL_SNAPSHOT_FILE:-none}."
}

# Undo files after a failure before anything restarted. 0 when the box is
# back as it was; 6 when it could not be put back (nothing restarted, the old
# containers still run, but the files on the box are not what they run: the
# next restart would start on them).
_dl_abort_before_restart() {
  local rc=0
  dl_restore_snapshot || rc=$?
  case $rc in
    0) return 0 ;;
    2) dl_err "nothing was restarted, but dl_sync's changes are still in $DL_COMPOSE_DIR (snapshots are off)"; return 6 ;;
    *) dl_err "nothing was restarted, but the compose directory may be half-synced; restore it by hand"; return 6 ;;
  esac
}

# Put back whatever traps the caller had before dl_run set its own.
_dl_restore_traps() {
  trap - EXIT INT TERM HUP
  [[ -n "${DL_SAVED_TRAPS:-}" ]] && eval "$DL_SAVED_TRAPS"
  DL_SAVED_TRAPS=""
  [[ -z "${DL_LIVE_CODE_FILE:-}" ]] || rm -f "$DL_LIVE_CODE_FILE"
  unset DL_LIVE_CODE_FILE
  return 0
}

# If the shell dies after the restart (Ctrl-C, ssh drop, set -u), say so.
_dl_on_exit() {
  local rc=$?
  case "${DL_PHASE:-}" in
    restarting|checking|rolling-back)
      dl_err "deploy ABORTED during '$DL_PHASE'; the service state is unknown. To roll back by hand:"
      dl_rollback_command >&2
      ;;
  esac
  DL_PHASE=""
  [[ -z "${DL_LIVE_CODE_FILE:-}" ]] || rm -f "$DL_LIVE_CODE_FILE"
  trap - EXIT INT TERM HUP
  exit "$rc"
}

# Probe the version running now, before anything changes, and decide what a
# rollback to it must prove (see "Judging a rollback" at the top). Sets
# DL_ROLLBACK_GATE (full, json or live), DL_ROLLBACK_EXTRA (0/1: in live mode,
# dl_health_extra passed too) and DL_PRE_LIVE (0/1: it answered liveness).
dl_probe_running() {
  DL_ROLLBACK_GATE=full DL_ROLLBACK_EXTRA=0 DL_PRE_LIVE=1
  local reason rc try tries="${DL_PRE_PROBE_TRIES:-3}"
  # The old version reports the old commit, so the commit check uses that
  # one (none at all when the box has no deployed-commit record yet). A
  # weaker rollback gate is chosen only when every try fails: one curl
  # timeout or a fresh field between updates must not lower the bar.
  for (( try = 1; try <= tries; try++ )); do
    rc=0
    reason=$(DL_PROBE=pre DL_FULL_SHA="$DL_PREV_SHA" dl_health_once) || rc=$?
    (( rc == 0 || try == tries )) && break
    sleep "${DL_HEALTH_INTERVAL:-5}"
  done
  if (( rc == 0 )); then
    dl_log "the version running now passes the full health gate, so a rollback must pass it again"
    return 0
  fi
  dl_warn "the version running now does not pass the health gate ($tries tries): $reason"
  if (( rc == 2 )); then
    # The JSON gate passed; only dl_health_extra failed.
    DL_ROLLBACK_GATE=json
  else
    DL_ROLLBACK_GATE=live
    if ! reason=$(DL_PROBE=pre dl_live_once); then
      DL_PRE_LIVE=0
      dl_warn "it does not answer liveness either: $reason"
    elif declare -F dl_health_extra >/dev/null; then
      if reason=$(DL_PROBE=pre DL_FULL_SHA="$DL_PREV_SHA" _dl_extra_once ""); then
        DL_ROLLBACK_EXTRA=1
      else
        dl_warn "its dl_health_extra check fails too: $reason"
      fi
    fi
  fi
  dl_warn "so if this deploy fails, its rollback is judged by $(_dl_rollback_gate_name), what that version can prove, not by the full gate"
  return 0
}

# The gate a rollback is judged by, in words.
_dl_rollback_gate_name() {
  case "${DL_ROLLBACK_GATE:-full}" in
    full) printf 'the full health gate (%s)' "$DL_HEALTH_URL" ;;
    json) printf 'the health gate without dl_health_extra (%s)' "$DL_HEALTH_URL" ;;
    live) printf 'liveness (%s)' "$(_dl_liveness_url)"
          [[ "${DL_ROLLBACK_EXTRA:-0}" == 1 ]] && printf ' plus dl_health_extra'
          ;;
  esac
  return 0
}

# Wait for the rolled-back version to pass what it passed before the deploy.
_dl_judge_rollback() {
  local name
  name=$(_dl_rollback_gate_name)
  case "${DL_ROLLBACK_GATE:-full}" in
    full) DL_FULL_SHA="$DL_PREV_SHA" dl_wait_healthy dl_health_once "$name" ;;
    json) DL_FULL_SHA="$DL_PREV_SHA" DL_SKIP_EXTRA=1 dl_wait_healthy dl_health_once "$name" ;;
    live) DL_FULL_SHA="$DL_PREV_SHA" dl_wait_healthy dl_rollback_live_once "$name" ;;
  esac
}

dl_run() {
  local tag_rc=0 rc
  DL_PHASE=""
  dl_preflight || return 3
  # Only a deploy makes tags (--health does not), so only a deploy asks.
  _dl_check_tag_remote || return 3
  local services
  services=$(dl_services) || { dl_err "could not list compose services"; return 3; }
  dl_log "deploying $DL_SHORT_SHA (services: ${services//$'\n'/ }) with deploy-lib $DL_LIB_VERSION"
  # What the box runs now (for the rollback-point tag, and for the commit
  # check while probing the old version).
  DL_PREV_SHA="" DL_PREV_READ_FAILED=0
  DL_PREV_SHA=$(dl_read_deployed_sha) || { DL_PREV_SHA=""; DL_PREV_READ_FAILED=1; }
  # What the version running now proves decides how a rollback is judged.
  # A gate that cannot even read it is worth knowing about before anything
  # changes too (for example curl missing on the box).
  dl_probe_running
  dl_record_pre || { dl_err "stopping before deploy: could not record rollback points"; return 3; }
  dl_snapshot || { dl_err "stopping before deploy: could not snapshot the compose directory"; return 3; }
  dl_tag_rollback_point || tag_rc=4

  local abort_rc
  if declare -F dl_sync >/dev/null; then
    dl_log "running dl_sync"
    if ! dl_sync; then
      dl_err "dl_sync failed; putting the files back, nothing was restarted"
      abort_rc=0; _dl_abort_before_restart || abort_rc=$?
      dl_log_event "sync-failed sha=$DL_FULL_SHA prev=${DL_PREV_SHA:-none} rc=$(( abort_rc ? abort_rc : 1 ))"
      (( abort_rc == 0 )) && return 1
      return "$abort_rc"
    fi
  fi
  if ! dl_check_required; then
    dl_err "refusing to restart with required files or settings missing; putting the files back"
    abort_rc=0; _dl_abort_before_restart || abort_rc=$?
    (( abort_rc == 0 )) && return 3
    return "$abort_rc"
  fi

  DL_SAVED_TRAPS=$(trap -p EXIT INT TERM HUP)
  trap '_dl_on_exit' EXIT INT TERM HUP
  DL_PHASE=restarting
  # shellcheck disable=SC2086  # DL_UP_ARGS and DL_SERVICES are word lists on purpose
  if dl_compose ${DL_UP_ARGS:-up -d --build} ${DL_SERVICES:-}; then
    DL_PHASE=checking
    if dl_wait_healthy; then
      DL_PHASE=""
      _dl_restore_traps
      dl_write_deployed_sha || { dl_err "could not record the deployed commit on the box"; tag_rc=4; }
      dl_git_tag "deploy/$DL_SERVICE/$DL_STAMP-$DL_SHORT_SHA" "$DL_FULL_SHA" \
        "Deployed $DL_SERVICE at $DL_SHORT_SHA ($DL_STAMP), healthy." || tag_rc=4
      dl_prune_pre_tags
      dl_log_event "deployed sha=$DL_FULL_SHA prev=${DL_PREV_SHA:-none} images=$DL_PRE_TAG rc=$tag_rc"
      dl_log "deploy OK. To roll back to what ran before:"
      dl_rollback_command >&2
      return "$tag_rc"
    fi
  else
    dl_err "docker compose up failed"
  fi

  DL_PHASE=rolling-back
  DL_LIVE_CODE_FILE=$(mktemp "${TMPDIR:-/tmp}/dl-livecode.XXXXXX") || {
    DL_LIVE_CODE_FILE=""
    dl_warn "could not create a temp file, so a rollback whose process answers with a non-2xx status cannot be told from a dead one"
  }
  export DL_LIVE_CODE_FILE
  dl_git_tag "failed-deploy/$DL_SERVICE/$DL_STAMP-$DL_SHORT_SHA" "$DL_FULL_SHA" \
    "Deploy of $DL_SERVICE at $DL_SHORT_SHA ($DL_STAMP) was unhealthy and rolled back." || true
  local live_reason gate_name
  gate_name=$(_dl_rollback_gate_name)
  if [[ -z "${DL_PRE:-}" ]]; then
    dl_restore_snapshot || true
    DL_PHASE=""
    # Probe before the restore below: it unsets the file that holds the status.
    local live_ok=0
    live_reason=$(dl_live_once) || live_ok=1
    local answered=1
    _dl_last_live_answered && answered=0
    _dl_restore_traps
    if [[ $live_ok == 0 ]]; then
      dl_err "no image rollback point was recorded, so nothing was rolled back: the NEW build still runs and failed the gate. It answers liveness ($(_dl_liveness_url)), so it is up but not healthy."
      dl_log "result=up-unhealthy"
      dl_log_event "failed-deploy sha=$DL_FULL_SHA prev=${DL_PREV_SHA:-none} rollback=none result=up-unhealthy rc=5"
      return 5
    fi
    if [[ $answered == 0 ]]; then
      dl_err "no image rollback point was recorded, so nothing was rolled back: the NEW build still runs. Its process answers but is not ready or degraded ($live_reason). Run the health check again before doing anything by hand."
      dl_log "result=up-not-ready"
      dl_log_event "failed-deploy sha=$DL_FULL_SHA prev=${DL_PREV_SHA:-none} rollback=none result=up-not-ready rc=5"
      return 5
    fi
    dl_err "no image rollback point was recorded, so nothing can be rolled back, and liveness does not answer ($live_reason). SERVICE IS DOWN."
    dl_log "result=down"
    dl_log_event "failed-deploy sha=$DL_FULL_SHA prev=${DL_PREV_SHA:-none} rollback=none result=down rc=2"
    return 2
  fi
  dl_warn "rolling back to the files and images recorded before this deploy"
  local files_rc=0
  dl_restore_snapshot || files_rc=$?
  dl_log "judging the rollback by $gate_name"
  rc=2
  local result
  if ! dl_rollback; then
    if live_reason=$(dl_live_once); then
      rc=5 result=rollback-incomplete
      dl_err "the rollback did not complete (above), but something answers liveness ($(_dl_liveness_url)). Finish it by hand:"
    elif _dl_last_live_answered; then
      rc=5 result=rollback-incomplete-not-ready
      dl_err "the rollback did not complete (above), and the process answers but is not ready or degraded ($live_reason). Finish it by hand, then run the health check again:"
    else
      rc=2 result=down
      dl_err "ROLLBACK FAILED and liveness does not answer ($live_reason). SERVICE IS DOWN. Run this by hand, then check $(_dl_liveness_url):"
    fi
    dl_rollback_command >&2
  elif _dl_judge_rollback; then
    rc=1 result=rolled-back
    dl_err "deploy of $DL_SHORT_SHA failed; rolled back, and the old version passes $gate_name"
    if [[ $files_rc == 1 ]]; then
      dl_err "BUT the compose directory was not restored; the old images run with the new files. Check it by hand."
      rc=5 result=rolled-back-files-not-restored
    fi
    if [[ -n "${DL_UNRECORDED:-}" ]]; then
      dl_err "BUT these services had no rollback point and still run the new build: $DL_UNRECORDED"
      rc=5 result=rolled-back-partly
    fi
    dl_log "the rollback ran:"
    dl_rollback_command >&2
  elif live_reason=$(dl_live_once); then
    rc=5 result=rolled-back-degraded
    dl_err "ROLLED BACK and the old version is UP (liveness $(_dl_liveness_url) answers), but it does not pass $gate_name, which it passed before this deploy. It is running degraded; the reason is above. The rollback ran:"
    dl_rollback_command >&2
  elif _dl_last_live_answered; then
    # The last liveness probe got an HTTP status (not 2xx): the process
    # answers but is not ready or degraded. That is not a dead service, and
    # the status came from the probe itself, not a second request.
    rc=5 result=rolled-back-not-ready
    dl_err "ROLLED BACK; the process answers but is not ready or degraded: it did not pass $gate_name in time ($live_reason). It may still be warming up: run the health check again before doing anything by hand. The rollback ran:"
    dl_rollback_command >&2
  else
    rc=2 result=down
    dl_err "ROLLBACK FAILED. SERVICE IS DOWN: $live_reason"
    [[ "${DL_PRE_LIVE:-1}" == 0 ]] && dl_err "(it did not answer liveness before this deploy either)"
    dl_err "Run this by hand, then check $(_dl_liveness_url):"
    dl_rollback_command >&2
  fi
  dl_log "result=$result"
  dl_log_event "failed-deploy sha=$DL_FULL_SHA prev=${DL_PREV_SHA:-none} images=$DL_PRE_TAG judged-by=$DL_ROLLBACK_GATE${DL_ROLLBACK_EXTRA:+/extra=$DL_ROLLBACK_EXTRA} result=$result rc=$rc"
  DL_PHASE=""
  _dl_restore_traps
  return "$rc"
}
