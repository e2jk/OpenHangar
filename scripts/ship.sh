#!/usr/bin/env bash
# scripts/ship.sh — land your local work on main.
#
# Rebases the current branch onto the latest origin/main — any commits from
# a previous round that already landed there are dropped automatically (git
# recognizes their patch is already applied and skips them; this is the same
# mechanism `git pull --rebase` relies on) — then pushes to the `ship`
# branch. That push triggers .github/workflows/auto-pr-merge.yml, which
# opens (or reuses) a PR to main and enables auto-merge: it lands on its own
# once CI is green, no waiting around and no separate manual sync needed
# before your next round of commits — just run this script again.
#
# With --later it pushes to `ship-later` instead: same PR, same CI, same
# auto-merge, but merging it doesn't publish a release — the changes go out
# with the next daily release (.github/workflows/daily-release.yml,
# scheduled 23:20 UTC — GitHub often starts it hours later, see
# docs/development.md), the way routine Renovate updates do, or with the
# next plain ship before that. For small changes that needn't be released straight away.
#
# This is for the repo owner's own solo commits only — external
# contributors should keep using the normal GitHub fork-and-PR flow
# straight into main (see CONTRIBUTING.md), which this script has no part
# in and doesn't affect.
#
# Parallel worktrees ("lanes"): run from a linked worktree (git worktree
# add), it pushes to `ship-later--<lane>` instead, <lane> being the
# worktree's branch name (or --lane NAME). Each lane gets its own PR, so
# two agents can ship side by side without overwriting each other's
# branch. Lanes only ship --later: a release straight away (including any
# security fix, which must be released at once) goes through the main
# worktree's `ship`. Both PRs usually touch docs/release-notes/next.md, so
# whichever merges second may need this script run again in its lane to
# rebase it (its PR then shows "This branch has conflicts").
#
# Before pushing it runs the browser tests (tests/e2e, the same suite CI's
# browser jobs run) against the rebased commits: they catch what the unit
# tests can't — JavaScript, htmx swaps, maps, downloads — and a CI failure
# costs a full round trip. The whole suite, 2 workers by default (about 7
# minutes; SHIP_BROWSER_WORKERS=4 halves that on a machine with the memory);
# any test that fails is rerun once on its own, since a loaded machine can
# time out a page; still failing, nothing is pushed. Skipped when the batch
# only changes documentation (docs/, *.md), or with --no-browser-tests.
# If the worktree's branch or commit changes meanwhile (e.g. another session
# switched it), nothing is pushed.
#
# Usage: scripts/ship.sh [--later] [--lane NAME] [--no-verify | --upstream]
#                        [--no-browser-tests]
#   --later       merge without a release of its own (see above).
#   --lane NAME   ship in a named lane (implies --later); automatic in a
#                 linked worktree, named after its branch.
#   --no-verify   skip the pre-push hook (ruff/mypy/bandit/zizmor/
#                 actionlint/pip-audit/migrations/translations) — same
#                 flag, same meaning as `git push --no-verify`, just
#                 passed straight through.
#   --no-browser-tests  push without running the browser tests (e.g. a
#                 batch whose browser behaviour was just checked by hand).
#   --upstream    only list the commits made on GitHub (e.g. dependency
#                 updates merged there) that aren't in a release yet and
#                 not here either — they'll be in the next release with
#                 ours, so docs/release-notes/next.md should mention any
#                 worth it. Fetches, prints, pushes nothing.
set -euo pipefail

BRANCH=ship
OTHER_BRANCH=ship-later
NO_VERIFY=()
UPSTREAM_ONLY=0
LATER=0
LANE=""
BROWSER_TESTS=1
while [ "$#" -gt 0 ]; do
  case "$1" in
    --later) LATER=1 ;;
    --lane) [ "$#" -ge 2 ] || { echo "--lane needs a name" >&2; exit 1; }; LANE="$2"; shift ;;
    --lane=*) LANE="${1#--lane=}" ;;
    --no-verify) NO_VERIFY=(--no-verify); echo "Skipping pre-push checks (--no-verify)." ;;
    --upstream) UPSTREAM_ONLY=1 ;;
    --no-browser-tests) BROWSER_TESTS=0; echo "Skipping the browser tests (--no-browser-tests)." ;;
    *) echo "Unknown argument: $1 (only --later, --lane, --no-verify, --no-browser-tests and --upstream are supported)" >&2; exit 1 ;;
  esac
  shift
done

# A linked worktree (a parallel agent's) ships in its own lane, named after
# its branch, so it never pushes to — or closes — the main worktree's PR.
if [ -z "${LANE}" ]; then
  GIT_DIR_ABS="$(git rev-parse --absolute-git-dir)"
  COMMON_DIR_ABS="$(cd "$(git rev-parse --git-common-dir)" && pwd -P)"
  if [ "$(cd "${GIT_DIR_ABS}" && pwd -P)" != "${COMMON_DIR_ABS}" ]; then
    CURRENT_BRANCH="$(git symbolic-ref --quiet --short HEAD || true)"
    if [ -z "${CURRENT_BRANCH}" ]; then
      echo "This worktree is on a detached HEAD: name its lane with --lane NAME." >&2
      exit 1
    fi
    LANE="${CURRENT_BRANCH}"
  fi
fi
if [ -n "${LANE}" ]; then
  # Lowercase letters, digits and single hyphens: a safe branch suffix.
  LANE="$(printf '%s' "${LANE}" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9]+/-/g; s/^-+//; s/-+$//')"
  if [ -z "${LANE}" ] || [ "${#LANE}" -gt 40 ]; then
    echo "Invalid lane name: use 1-40 letters, digits or hyphens (--lane NAME)." >&2
    exit 1
  fi
  if [ "${LATER}" != 1 ] && [ "${UPSTREAM_ONLY}" != 1 ]; then
    echo "Lane ${LANE}: a parallel worktree only ships --later. A release straight away" >&2
    echo "(including a security fix) ships from the main worktree. Not pushing." >&2
    exit 1
  fi
  BRANCH="ship-later--${LANE}"
  OTHER_BRANCH=""
elif [ "${LATER}" = 1 ]; then
  BRANCH=ship-later
  OTHER_BRANCH=ship
fi

# Commits on origin/main that we don't have and no release contains yet —
# made on GitHub since the last release (Renovate dependency merges, a
# web-UI edit). Compared by patch, not by commit: a rebase merge gives main
# new SHAs for our own pushed commits, and release tags sit on the PR's own
# commits rather than on main — so "ours" and "released" both mean "the
# same change is in that history" (git log --cherry-pick).
upstream_unreleased() {
  local latest_tag not_released
  latest_tag="$(git tag --list 'v[0-9]*' --sort=-version:refname | head -n 1)"
  not_released=""
  if [ -n "${latest_tag}" ]; then
    not_released="$(git log --no-merges --cherry-pick --right-only --format=%H "${latest_tag}...origin/main")"
  fi
  # Not ours (oldest first), and — when there's a release — not in it.
  git log --no-merges --cherry-pick --right-only --reverse --format='%H %h %s' HEAD...origin/main |
    while read -r sha short subject; do
      if [ -z "${latest_tag}" ] || grep -qx "${sha}" <<<"${not_released}"; then
        printf '%s %s\n' "${short}" "${subject}"
      fi
    done
}

# The ones release_notes.py doesn't already fold into its "N dependency
# updates" line — those are the ones the hand-written summary must cover.
not_dependency_updates() {
  grep -Ev '^[0-9a-f]+ (chore|fix|build)\(deps\)' || true
}

# --prune: without it, a plain fetch never removes local remote-tracking
# refs for branches deleted on the remote (e.g. `ship` itself, deleted by
# GitHub's delete_branch_on_merge after each round lands) — leaving stale
# knowledge of origin/ship behind, which then makes --force-with-lease
# below refuse the next push as a "stale info" mismatch even though the
# remote branch genuinely doesn't exist to conflict with.
git fetch origin --prune

UPSTREAM="$(upstream_unreleased)"
if [ "${UPSTREAM_ONLY}" = 1 ]; then
  if [ -z "${UPSTREAM}" ]; then
    echo "No unreleased commits on origin/main that aren't here."
  else
    echo "Unreleased commits on origin/main, not here — they'll be in the next release:"
    printf '%s\n' "${UPSTREAM}" | sed 's/^/  /'
  fi
  exit 0
fi

# The push target (ship or ship-later) is checked first: if it already
# exists and already points at our current HEAD, we already pushed this
# exact commit — most likely a previous push is still sitting in an open,
# not-yet-merged PR, and rerunning the script right now has nothing new to
# add. Checked before rebasing (and against pre-rebase HEAD) since nothing
# about that conclusion depends on rebasing onto origin/main first.
SHIP_SHA="$(git rev-parse --verify --quiet "refs/remotes/origin/${BRANCH}" || true)"
if [ -n "${SHIP_SHA}" ] && [ "${SHIP_SHA}" = "$(git rev-parse HEAD)" ]; then
  echo "Nothing to ship — origin/${BRANCH} already has this exact commit (still pending merge?). Not pushing."
  exit 0
fi

# The PR's title (and the release's name) comes from next.md's `# <title>`
# first line when there is one (scripts/release_notes.py): too long a title
# is cut off in GitHub's lists, so stop here rather than after pushing.
# Only when next.md changed in this batch — otherwise the PR doesn't use it.
SUMMARY_FILE=docs/release-notes/next.md
if [ -f "${SUMMARY_FILE}" ] && ! git diff --quiet origin/main HEAD -- "${SUMMARY_FILE}"; then
  if ! HEADING="$(python3 scripts/release_notes.py heading "${SUMMARY_FILE}" --check)"; then
    echo "Not pushing — shorten the title line, commit, and run this again."
    exit 1
  fi
  if [ -n "${HEADING}" ]; then
    echo "Title (from ${SUMMARY_FILE}): ${HEADING}"
  fi
fi

# next.md must have been emptied once the last release went out: anything
# in it that a recent release already published would be announced a
# second time (scripts/release_notes.py already-released). The last few
# releases, not just the latest: a daily dependency-only release can sit on
# top of the one whose notes were left behind (2026-11-11: v3.42.1 on top of
# v3.42.0). Needs `gh`; without it (or offline) this is skipped with a note.
if [ -f "${SUMMARY_FILE}" ] && ! git diff --quiet origin/main HEAD -- "${SUMMARY_FILE}"; then
  RELEASE_NOTES_TMP="$(mktemp)"
  if RECENT_RELEASES="$(gh release list --limit 5 --json tagName --jq '.[].tagName' 2>/dev/null)"; then
    STALE_FOUND=""
    for tag in ${RECENT_RELEASES}; do
      RELEASE_NAME="$(gh release view "${tag}" --json name --jq .name 2>/dev/null || true)"
      gh release view "${tag}" --json body --jq .body >"${RELEASE_NOTES_TMP}" 2>/dev/null || continue
      if ! STALE="$(python3 scripts/release_notes.py already-released "${SUMMARY_FILE}" "${RELEASE_NOTES_TMP}" --heading "${RELEASE_NAME}")"; then
        echo "${SUMMARY_FILE} still has lines that ${tag} already published:"
        printf '%s\n' "${STALE}" | sed 's/^/  /'
        STALE_FOUND=1
      fi
    done
    rm -f "${RELEASE_NOTES_TMP}"
    if [ -n "${STALE_FOUND}" ]; then
      echo "Not pushing — remove them (keep only this batch's own notes), commit, and run this again."
      exit 1
    fi
  else
    rm -f "${RELEASE_NOTES_TMP}"
    echo "Note: couldn't list releases with gh — not checking ${SUMMARY_FILE} for already-released notes."
  fi
fi

# One PR in flight at a time: both branches carry the same local history,
# so two open PRs would overlap. A pending ship PR (released on merge)
# takes precedence — --later would only hold back what it's releasing
# anyway. A pending ship-later PR is superseded by a plain ship of the same
# commits: it's closed (its branch deleted) once ship has them all.
# --verify --quiet: a plain rev-parse of a missing ref still prints its
# argument before failing, which would read as "the branch exists".
OTHER_SHA=""
if [ -n "${OTHER_BRANCH}" ]; then
  OTHER_SHA="$(git rev-parse --verify --quiet "refs/remotes/origin/${OTHER_BRANCH}" || true)"
fi
if [ -n "${OTHER_SHA}" ] && [ "${BRANCH}" = "ship-later" ]; then
  echo "A ship PR (released when it merges) is still open on origin/ship."
  echo "Run scripts/ship.sh without --later to add these commits to it, or wait until it lands. Not pushing."
  exit 1
fi

# Commits made on GitHub since the last release ship with ours: the
# release's commit list includes them, but the hand-written summary
# (docs/release-notes/next.md) only says what someone wrote into it.
# Routine dependency updates are listed for information; anything else
# needs a line there, so stop and ask (when someone's there to answer).
if [ -n "${UPSTREAM}" ]; then
  echo "Also going out with ours, made on GitHub since the last release:"
  printf '%s\n' "${UPSTREAM}" | sed 's/^/  /'
  OTHER="$(printf '%s\n' "${UPSTREAM}" | not_dependency_updates)"
  if [ -n "${OTHER}" ] && [ -t 0 ]; then
    read -r -p "Are the non-dependency ones above mentioned in docs/release-notes/next.md? Ship anyway? [y/N] " answer
    case "${answer}" in
      [yY]*) ;;
      *) echo "Not pushing — add them to docs/release-notes/next.md, commit, and run this again."; exit 1 ;;
    esac
  fi
fi

git rebase origin/main

# ship doesn't already have our content — but after rebasing, landing
# exactly on origin/main means there's nothing of ours left to land either:
# every commit we had was already merged upstream (that's what the rebase
# above just dropped). Pushing anyway would force-push a `ship` ref
# identical to main, which auto-pr-merge.yml's PR creation then rejects
# with "No commits between main and ship" — a confusing failure for a
# no-op.
if [ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ]; then
  echo "Nothing to ship — HEAD is already even with origin/main. Not pushing."
  exit 0
fi

# What gets tested and pushed, fixed here: the browser tests take minutes, and
# another session sharing this worktree can switch its branch meanwhile (on
# 2026-12-30 that pushed plain main to ship instead of the tested commit).
TESTED_SHA="$(git rev-parse HEAD)"
TESTED_REF="$(git symbolic-ref --quiet --short HEAD || echo "detached HEAD")"
stop_if_checkout_changed() {
  local sha ref
  sha="$(git rev-parse HEAD)"
  ref="$(git symbolic-ref --quiet --short HEAD || echo "detached HEAD")"
  if [ "${sha}" != "${TESTED_SHA}" ] || [ "${ref}" != "${TESTED_REF}" ]; then
    echo "The checkout changed while this script was running:"
    echo "  was ${TESTED_REF} at ${TESTED_SHA:0:8}, now ${ref} at ${sha:0:8}."
    echo "The browser tests may have run on other code. Not pushing — switch back and run this again."
    exit 1
  fi
}

# The browser tests, on exactly what is about to be pushed (see the top).
# SHIP_BROWSER_PYTEST overrides the pytest used (the script's own tests).
if [ "${BROWSER_TESTS}" = 1 ]; then
  CHANGED_FILES="$(git diff --name-only origin/main HEAD)"
  if ! grep -qvE '^docs/|\.md$' <<<"${CHANGED_FILES}"; then
    echo "Browser tests skipped: this batch only changes documentation."
  else
    E2E_PYTEST="${SHIP_BROWSER_PYTEST:-.venv/bin/pytest}"
    E2E_ARGS=(tests/e2e --e2e --override-ini=addopts= -q -p no:randomly)
    # Each worker runs its own app server and browser: 2 fit a laptop that
    # also runs the agents; more need the memory (4 ran a 7.5 GB host out).
    E2E_WORKERS="${SHIP_BROWSER_WORKERS:-2}"
    echo "Running the browser tests (tests/e2e, ${E2E_WORKERS} workers)..."
    if ! "${E2E_PYTEST}" "${E2E_ARGS[@]}" -n "${E2E_WORKERS}"; then
      stop_if_checkout_changed
      echo "Rerunning the failed browser tests once, one at a time..."
      if ! "${E2E_PYTEST}" "${E2E_ARGS[@]}" --last-failed --last-failed-no-failures none; then
        echo "Browser tests failed — not pushing. Fix them and run this again"
        echo "(or --no-browser-tests to push anyway, e.g. for a known flaky test)."
        exit 1
      fi
    fi
  fi
fi

stop_if_checkout_changed
# The tested commit by its SHA, not whatever HEAD is by now.
git push origin "${TESTED_SHA}:refs/heads/${BRANCH}" --force-with-lease "${NO_VERIFY[@]}"

if [ -n "${OTHER_SHA}" ]; then
  # BRANCH is ship here (see above). Close the superseded ship-later PR,
  # but only if every one of its commits is in what we just pushed.
  if git cherry "${TESTED_SHA}" "origin/${OTHER_BRANCH}" | grep -q '^+'; then
    echo "::warning:: origin/${OTHER_BRANCH} has commits that aren't in this push — leaving its PR open."
  else
    git push origin --delete "${OTHER_BRANCH}"
    echo "Closed the ship-later PR: its commits are all in this ship."
  fi
fi

if [ -n "${LANE}" ]; then
  echo "Pushed to ${BRANCH} (lane ${LANE}) — its own PR merges once CI is green, released with the next daily release. Watch it land with: gh pr status"
elif [ "${BRANCH}" = "ship-later" ]; then
  echo "Pushed to ship-later — merges once CI is green, released with the next daily release (scheduled 23:20 UTC; GitHub often starts it hours later). Watch it land with: gh pr status"
else
  echo "Pushed to ship — watch it land with: gh pr status"
fi
