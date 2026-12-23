#!/usr/bin/env bash
# Picks the commit the dependency-vulnerability checks (pip-audit in
# lint-and-test, osv-scan) compare against, fetches it, and writes its sha
# to $GITHUB_OUTPUT as `sha`. A vulnerability already there doesn't fail
# the check: an advisory published against a package nobody touched must
# not block unrelated changes (dependency updates included) until upstream
# ships a fix. It stays visible: a warning on the run, and an open alert in
# the Security tab from main's own rescans.
#
#   pull request  its base commit
#   otherwise     the latest release (a release build of main)
#   no release    none: every known vulnerability fails
#
# Environment: GITHUB_EVENT_NAME, PR_BASE_SHA (pull requests), GH_TOKEN and
# GH_REPO (to find the latest release).
set -euo pipefail

if [ "${GITHUB_EVENT_NAME:-}" = pull_request ]; then
  ref="${PR_BASE_SHA:?PR_BASE_SHA is not set}"
else
  tag="$(gh release view --json tagName --jq .tagName 2>/dev/null || true)"
  ref="${tag:+refs/tags/$tag}"
fi

if [ -z "$ref" ]; then
  echo "::notice::No baseline to compare against (no release yet) — every known vulnerability fails."
  exit 0
fi

git fetch --quiet --no-tags --depth=1 origin "$ref"
sha="$(git rev-parse FETCH_HEAD)"
echo "Vulnerability baseline: $ref ($sha)"
echo "sha=$sha" >> "$GITHUB_OUTPUT"
