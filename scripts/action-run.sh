#!/usr/bin/env bash
# Runs `migrate-guard check` for the composite action in action.yml.
#
# Every input arrives as an environment variable, never spliced into the script, so a
# path or ref can't inject shell. The CLI's exit code becomes the step's exit code.
#
#   MG_BIN        migrate-guard executable (set by the install step)
#   MG_PATHS      whitespace-separated paths; empty uses the config's `paths`
#   MG_CONFIG     --config value; empty lets the CLI find ./.migrateguard.toml
#   MG_DIFF_BASE  --diff-base value; `auto` = origin/$GITHUB_BASE_REF on pull requests
#   MG_FAIL_ON    --fail-on value; empty uses the config
#   MG_FORMAT     --format value; empty uses the CLI default
set -euo pipefail

# How many commits each round of deepening fetches before giving up and unshallowing.
DEEPEN_STEPS=(50 200 1000)

main() {
  local bin=${MG_BIN:?MG_BIN must point at the migrate-guard executable}
  local args=(check)
  local paths=()

  if [[ -n ${MG_PATHS:-} ]]; then
    # read -a splits on any whitespace and never glob-expands.
    read -r -d '' -a paths <<<"$MG_PATHS" || true
  fi
  [[ -n ${MG_CONFIG:-} ]] && args+=(--config "$MG_CONFIG")
  [[ -n ${MG_FORMAT:-} ]] && args+=(--format "$MG_FORMAT")
  [[ -n ${MG_FAIL_ON:-} ]] && args+=(--fail-on "$MG_FAIL_ON")

  local diff_base=${MG_DIFF_BASE-auto}
  if [[ $diff_base == auto ]]; then
    diff_base=""
    if [[ -n ${GITHUB_BASE_REF:-} ]]; then
      diff_base="origin/$GITHUB_BASE_REF"
    fi
  fi
  if [[ -n $diff_base ]]; then
    prepare_diff_base "$diff_base"
    args+=(--diff-base "$diff_base")
  fi

  # `--` ends the options, so a path that starts with `-` stays a path.
  exec "$bin" "${args[@]}" -- ${paths[@]+"${paths[@]}"}
}

# actions/checkout clones one commit deep and fetches no other branch, so neither the base
# ref nor the merge base exists yet. Fetch the base branch, then deepen until the merge
# base appears, falling back to the full history. Best effort only: if anything here
# fails, the CLI still reports the git problem with its own remedy.
prepare_diff_base() {
  local ref=$1
  git rev-parse --git-dir >/dev/null 2>&1 || return 0
  [[ $ref == origin/* ]] || return 0
  local branch=${ref#origin/}
  local refspec="+refs/heads/$branch:refs/remotes/origin/$branch"

  if ! git rev-parse --verify --quiet "$ref^{commit}" >/dev/null; then
    fetch --depth="${DEEPEN_STEPS[0]}" origin "$refspec" || return 0
  fi
  # Each side is deepened by its own fetch, to an absolute depth one step past the commits
  # already here. A relative --deepen only moves the shallow boundaries the server can reach
  # from one of its refs, so a HEAD that no remote branch contains stayed one commit deep and
  # every round ended in the full-history fallback. Asking for HEAD's commit by id with
  # --depth deepens it either way. Counting every visible commit overshoots on merges, which
  # only fetches a little more; it never asks for less than is already here.
  local step head
  head=$(git rev-parse --verify --quiet HEAD) || return 0
  for step in "${DEEPEN_STEPS[@]}"; do
    has_merge_base "$ref" && return 0
    [[ $(git rev-parse --is-shallow-repository) == true ]] || return 0
    fetch --depth="$(($(commit_count "$ref") + step))" origin "$refspec" || return 0
    fetch --depth="$(($(commit_count "$head") + step))" origin "$head" || return 0
  done
  if ! has_merge_base "$ref" && [[ $(git rev-parse --is-shallow-repository) == true ]]; then
    fetch --unshallow origin "$refspec" || return 0
  fi
}

commit_count() {
  git rev-list --count "$1" 2>/dev/null || echo 0
}

has_merge_base() {
  git merge-base "$1" HEAD >/dev/null 2>&1
}

fetch() {
  if ! git -c protocol.version=2 fetch --no-tags --quiet "$@"; then
    echo "::warning title=migrate-guard::git fetch $1 failed; --diff-base may not resolve" >&2
    return 1
  fi
}

main "$@"
