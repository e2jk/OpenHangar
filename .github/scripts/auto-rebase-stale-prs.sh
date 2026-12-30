#!/usr/bin/env bash
# .github/scripts/auto-rebase-stale-prs.sh
#
# Finds open Renovate PRs against main that have fallen behind, hit a
# conflict, are sitting on a stale CI run from before the base advanced,
# or whose CI run never started at all (a GitHub-side scheduling hiccup
# on the shared bot-pipeline lane -- see the dedicated check near the top
# of the main body below), and recovers them, via Renovate's own
# API-friendly rebase path where applicable (see
# .github/workflows/auto-rebase-stale-prs.yml for the full "why" —
# the ruleset's strict required-status-checks policy means any PR merge
# makes every other open PR stale at once).
#
# Any other PR opened from a branch of this repo (`ship`, `ship-later`, a
# lane, the owner's own branch) is rebased through GitHub's update-branch
# API instead, with UPDATE_BRANCH_TOKEN (a PAT: a push made with
# GITHUB_TOKEN starts no CI run). Only when the branch really is behind
# main, counted with the compare API rather than read from
# mergeStateStatus (which says UNKNOWN or BLOCKED for a PR that is up to
# date but still running or failing CI, see below), and only without a
# conflict, which needs a person. A PR from a fork is never touched (see
# the workflow).
#
# Every PR this script looks at is logged — number, author login, and
# mergeStateStatus, plus whether it matched the Renovate bot login and
# whether it counted as stale — even the ones skipped. A previous version
# filtered non-matching/non-stale PRs out of a jq pipeline before anything
# was ever logged, so when gh CLI 2.98 started reporting the bot author as
# "app/renovate" instead of the classic "renovate[bot]", the workflow
# silently matched nothing on every run — no error, no output, just quiet
# inaction. This script exists so that failure mode is visible instead of
# silent.
#
# Treats mergeStateStatus=UNKNOWN and BLOCKED the same as BEHIND/DIRTY
# (worth a nudge), not "not stale":
#
# - UNKNOWN isn't a real merge state -- it's GitHub's "still computing, ask
#   again later" placeholder, returned while it recomputes mergeability
#   after a base-branch push. This workflow's own push:main trigger fires
#   at exactly that moment for every *other* open PR, so under a merge
#   cascade (several bot PRs landing within minutes of each other) it can
#   read UNKNOWN for everyone, every time, and skip the whole batch.
# - BLOCKED is what UNKNOWN settles into once GitHub finishes that
#   computation, for a PR whose merge-preview is already clean against the
#   current base but whose *last CI run* predates that base and never got
#   re-triggered (no new commit landed on the PR branch itself, so neither
#   Renovate's own rebaseWhen:conflicted nor this script's BEHIND/DIRTY
#   check ever fires for it). Confirmed for real on PR #302 after
#   PR #313/#315 landed: its merge-commit already carried the fixed pins,
#   but its CI run still showed the pre-fix failure from before main
#   advanced.
#
# Either way the only backstop left, without this, is the 6h cron, which
# needs to catch a lull where GitHub's computation has actually settled
# *and* nothing else is making other PRs newly stale in the meantime. A
# false-positive nudge here (asking Renovate to rebase a PR that turns out
# not to need it, or that's genuinely still failing for an unrelated
# reason) is a bounded cost, not an unbounded one -- same MAX_ATTEMPTS
# tolerance this script already relies on elsewhere: a truly broken PR
# just burns its 3 attempts and then gets left for a human, same as today.
#
# Requires GH_TOKEN and GH_REPO in the environment, same as any other gh
# CLI invocation — safe to run locally with a personal token to debug.
#
# A PR labelled `no-auto-rebase` is skipped entirely, regardless of
# mergeStateStatus or attempt count. Use this for a bot PR that's stale for
# a known, non-staleness reason -- e.g. a dependency bump that conflicts
# with another package's pin until *that* package releases a compatible
# version. Rebasing such a PR every 6h just burns its 3 attempts without
# ever fixing the actual problem, and then it goes silent (see
# MAX_ATTEMPTS below) instead of surfacing that it's blocked on something
# external. Add the label by hand once the reason is understood; remove it
# once the blocking condition is resolved so normal auto-rebase resumes.
#
# Env vars (all optional, defaults match the workflow):
#   MAX_ATTEMPTS  max rebase nudges per PR before leaving it for a human (default 3)
#   MARKER        HTML comment used to count this script's own past comments
#   UPDATE_BRANCH_TOKEN  token that rebases non-Renovate PRs (the workflow
#                 passes PAT_AUTO_PR_MERGE); without it they are skipped
#   DRY_RUN       1 = log what would be done, change nothing (local debugging)

set -uo pipefail

MAX_ATTEMPTS="${MAX_ATTEMPTS:-3}"
MARKER="${MARKER:-<!-- openhangar-auto-rebase -->}"
UPDATE_BRANCH_TOKEN="${UPDATE_BRANCH_TOKEN:-}"
DRY_RUN="${DRY_RUN:-0}"

# Known bot-login spellings. gh CLI >=2.98 reports GitHub App PR authors as
# "app/<slug>" instead of the classic "<slug>[bot]" — match both so this
# keeps working regardless of which gh version the runner ships.
is_renovate() {
  [ "$1" = "renovate[bot]" ] || [ "$1" = "app/renovate" ]
}

echo "Listing open PRs against main..."
prs_json=$(gh pr list --state open --base main --limit 100 --json number,author,mergeStateStatus,labels,headRefName,headRefOid,isCrossRepository)
pr_count=$(echo "$prs_json" | jq 'length')
echo "Found $pr_count open PR(s) targeting main."
echo

# Before looking at staleness at all: recover a pull_request CI run for a
# ship/renovate branch that never actually started. Those branches are
# all forced into ci.yml's single 'bot-pipeline' concurrency lane
# (cancel-in-progress: false, so a new run queues rather than cancelling
# an older one) -- observed in practice to occasionally get stuck
# `pending` with zero jobs ever dispatched, sometimes for hours, even
# with nothing else contending for the lane. Looks like a GitHub Actions
# platform-side scheduling hiccup on this lane, not a bug in this repo's
# own YAML -- but it still means auto-merge never gets anything to act
# on, and neither Renovate's own schedule nor the mergeStateStatus checks
# below can tell "stuck" apart from "legitimately still running".
STUCK_MINUTES="${STUCK_MINUTES:-15}"

echo "Checking for a stuck pull_request CI run on a ship/renovate branch..."
lane_busy=$(gh run list --workflow=ci.yml --status in_progress --limit 20 --json headBranch |
  jq '[.[] | select(.headBranch == "ship" or (.headBranch | startswith("renovate/")))] | length')

recovered=false

if [ "$lane_busy" -gt 0 ]; then
  echo "bot-pipeline lane has $lane_busy run(s) genuinely in progress -- nothing stuck to recover."
else
  stuck=$(gh run list --workflow=ci.yml --status pending --limit 20 \
            --json databaseId,headBranch,event,createdAt |
    jq --argjson mins "$STUCK_MINUTES" '
      [.[] | select(.event == "pull_request"
                     and (.headBranch == "ship" or (.headBranch | startswith("renovate/")))
                     and ((now - (.createdAt | fromdateiso8601)) > ($mins * 60)))] | .[0] // empty')

  if [ -n "$stuck" ]; then
    stuck_id=$(echo "$stuck" | jq -r '.databaseId')
    stuck_branch=$(echo "$stuck" | jq -r '.headBranch')
    job_count=$(gh run view "$stuck_id" --json jobs --jq '.jobs | length')

    if [ "$job_count" -eq 0 ]; then
      number=$(echo "$prs_json" | jq -r --arg b "$stuck_branch" '.[] | select(.headRefName == $b and .isCrossRepository == false) | .number')
      if [ -n "$number" ]; then
        echo "PR #$number (branch $stuck_branch): CI run $stuck_id has sat pending with 0 jobs for over ${STUCK_MINUTES}m -- recovering."
        if [ "$DRY_RUN" = "1" ]; then
          echo "DRY_RUN: would cancel run $stuck_id and close/reopen PR #$number."
          echo
          echo "Done — checked $pr_count PR(s)."
          exit 0
        fi
        gh run cancel "$stuck_id" || echo "::warning::Failed to cancel run $stuck_id"
        # Close/reopen rather than the rebase label below: this PR may
        # already be perfectly up to date, in which case asking Renovate
        # to rebase it would be a true no-op (no new commit, no fresh
        # pull_request event). Closing/reopening always produces a fresh
        # 'reopened' event regardless of git state.
        if gh pr close "$number" --comment "Closing/reopening to clear a stuck CI run -- run $stuck_id sat pending with no jobs ever dispatched, a GitHub Actions scheduling hiccup, not a real failure."; then
          sleep 2
          gh pr reopen "$number" || echo "::warning::Failed to reopen PR #$number"
          recovered=true
        else
          echo "::warning::Failed to close PR #$number"
        fi
      else
        echo "::warning::Could not map branch $stuck_branch back to an open PR -- skipping."
      fi
    else
      echo "Run $stuck_id on $stuck_branch has $job_count job(s) already -- not actually stuck, leaving it."
    fi
  else
    echo "No run has been stuck for more than ${STUCK_MINUTES}m -- nothing to recover."
  fi
fi

echo

if [ "$recovered" = "true" ]; then
  echo "Recovered a stuck run this invocation -- skipping the staleness pass below (same one-nudge-per-run discipline)."
  echo
  echo "Done — checked $pr_count PR(s)."
  exit 0
fi

# Nudges at most one PR per run, not every stale one -- labelling several
# bot PRs with `rebase` in the same breath makes Renovate force-push all
# of them within the same minute or two, and they then queue up behind
# each other in ci.yml's single 'bot-pipeline' concurrency lane with their
# merge-ref locked in at synchronize time, not refreshed while queued --
# by the time one several slots back actually runs, main has usually
# moved again, wasting that attempt. Observed for real after #313/#315
# landed: all 7 then-stale PRs got rebased together and were already
# BEHIND again minutes later. The normal push:main trigger re-invokes this
# script as soon as *that* one PR's turn resolves (merge or 3 exhausted
# attempts), pacing nudges to the actual merge cadence.
#
# `shuf` randomizes which stale PR gets that one slot, rather than always
# the first in list order -- a PR that's stale for a real, unrelated
# reason (its own bump genuinely breaks something) would otherwise
# monopolize every run until it burns all 3 attempts, leaving any PR that
# *would* merge cleanly stuck behind it. Random choice means a broken PR
# competes for a slot like everyone else instead of blocking the line.
echo "$prs_json" | jq -c '.[]' | shuf | while read -r pr; do
  number=$(echo "$pr" | jq -r '.number')
  login=$(echo "$pr" | jq -r '.author.login')
  status=$(echo "$pr" | jq -r '.mergeStateStatus')
  has_skip_label=$(echo "$pr" | jq -r '[.labels[].name] | any(. == "no-auto-rebase")')

  cross_repo=$(echo "$pr" | jq -r '.isCrossRepository')
  head_sha=$(echo "$pr" | jq -r '.headRefOid')

  if is_renovate "$login"; then
    kind="renovate"
    # Someone pushed a fix onto Renovate's branch (e.g. code changes a
    # dependency update needs): Renovate's `rebase` label would recreate
    # the branch from scratch and drop those commits (PR #700, 2026-11-30).
    # Rebase it like any branch of this repo instead, which keeps them.
    others=$(gh pr view "$number" --json commits \
      --jq '[.commits[].authors[].login] | map(select(. != "renovate[bot]" and . != "app/renovate" and . != "renovate")) | length')
    if [ "${others:-0}" -gt 0 ]; then
      echo "PR #$number: Renovate branch carries $others commit(s) by others — rebasing it as a branch, keeping them."
      kind="branch"
    fi
  elif [ "$cross_repo" = "true" ]; then
    echo "PR #$number: from a fork (author '$login') — skipping: a rebase would undo the owner's approval check (auto-pr-merge.yml)."
    continue
  else
    kind="branch"
  fi

  if [ "$has_skip_label" = "true" ]; then
    echo "PR #$number ($kind): labelled 'no-auto-rebase' — skipping."
    continue
  fi

  if [ "$kind" = "renovate" ]; then
    if [ "$status" != "BEHIND" ] && [ "$status" != "DIRTY" ] && [ "$status" != "UNKNOWN" ] && [ "$status" != "BLOCKED" ]; then
      echo "PR #$number ($kind, author '$login'): mergeStateStatus=$status — not stale, skipping."
      continue
    fi
  else
    if [ "$status" = "DIRTY" ]; then
      echo "PR #$number ($kind, author '$login'): conflicts with main — needs a person to rebase it, skipping."
      continue
    fi
    if [ -z "$UPDATE_BRANCH_TOKEN" ]; then
      echo "::warning::PR #$number ($kind): UPDATE_BRANCH_TOKEN is not set — can't rebase it so that CI runs, skipping."
      continue
    fi
    if ! behind=$(gh api "repos/$GH_REPO/compare/main...$head_sha" --jq '.behind_by'); then
      echo "::warning::PR #$number ($kind): couldn't compare it with main — skipping."
      continue
    fi
    if [ "$behind" -eq 0 ]; then
      echo "PR #$number ($kind, author '$login'): up to date with main (mergeStateStatus=$status) — skipping."
      continue
    fi
  fi

  attempts=$(gh pr view "$number" --json comments \
    --jq "[.comments[] | select(.body | contains(\"$MARKER\"))] | length")

  if [ "$attempts" -ge "$MAX_ATTEMPTS" ]; then
    echo "PR #$number ($kind): mergeStateStatus=$status, already retried $attempts/$MAX_ATTEMPTS times — leaving for a human, not retrying again."
    continue
  fi

  next_attempt=$((attempts + 1))
  note="Auto-rebase attempt $next_attempt/$MAX_ATTEMPTS -- this PR fell behind main (or hit a conflict) after another PR merged."

  if [ "$kind" = "renovate" ]; then
    echo "PR #$number ($kind): mergeStateStatus=$status, triggering rebase, attempt $next_attempt/$MAX_ATTEMPTS"
    action='Added the rebase label to ask Renovate to rebase this PR.'
  else
    echo "PR #$number ($kind): $behind commit(s) behind main, rebasing it onto main, attempt $next_attempt/$MAX_ATTEMPTS"
    action='Rebased this PR onto main.'
  fi

  if [ "$DRY_RUN" = "1" ]; then
    echo "DRY_RUN: would act on PR #$number now and comment: $action"
    echo "Nudged PR #$number this run (dry run) -- leaving any other stale PR for next time."
    break
  fi

  if [ "$kind" = "renovate" ]; then
    if ! gh pr edit "$number" --add-label rebase; then
      echo "::warning::Failed to label PR #$number"
      continue
    fi
  else
    if ! GH_TOKEN="$UPDATE_BRANCH_TOKEN" gh pr update-branch "$number" --rebase; then
      echo "::warning::Failed to rebase PR #$number"
      continue
    fi
  fi
  body=$(printf '%s\n\n%s\n%s\n' "$action" "$note" "$MARKER")
  if ! gh pr comment "$number" --body "$body"; then
    echo "::warning::Failed to comment on PR #$number"
  fi

  # One nudge per run -- see the comment above this loop for why. Any
  # other stale PR is left for this script's next invocation (the very
  # next push to main, or the 6h cron at the latest).
  echo "Nudged PR #$number this run -- leaving any other stale PR for next time."
  break
done

echo
echo "Done — checked $pr_count PR(s)."
