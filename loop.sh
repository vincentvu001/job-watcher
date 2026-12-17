#!/usr/bin/env bash
# Runs the watcher every CHECK_EVERY_SECONDS for LOOP_MINUTES, saving the list
# of seen jobs to the repo after each check. Used by the GitHub workflow.
set -u

LOOP_MINUTES="${LOOP_MINUTES:-340}"
CHECK_EVERY_SECONDS="${CHECK_EVERY_SECONDS:-600}"
PYTHON="${PYTHON:-python}"

git config user.name "job-watcher"
git config user.email "job-watcher@users.noreply.github.com"

end=$(( $(date +%s) + LOOP_MINUTES * 60 ))
round=0
while [ "$(date +%s)" -lt "$end" ]; do
  round=$((round + 1))
  started=$(date +%s)
  echo "::group::Check $round at $(date -u +%H:%M) UTC"

  # Pick up any edits to config.yaml or watch.py made since this run started.
  git pull --rebase --quiet || echo "git pull failed; using the current copy"

  "$PYTHON" watch.py || echo "watch.py failed this round; trying again next round"

  if [ -f state/seen.json ]; then
    git add state/seen.json
    if ! git diff --cached --quiet; then
      git commit --quiet -m "update seen jobs [skip ci]"
      git pull --rebase --quiet && git push --quiet || echo "could not save state this round"
    fi
  fi
  echo "::endgroup::"

  elapsed=$(( $(date +%s) - started ))
  wait_for=$(( CHECK_EVERY_SECONDS - elapsed ))
  remaining=$(( end - $(date +%s) ))
  if [ "$wait_for" -gt "$remaining" ]; then break; fi
  if [ "$wait_for" -gt 0 ]; then sleep "$wait_for"; fi
done
echo "Finished $round checks; handing off to the next run."
