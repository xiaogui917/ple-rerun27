#!/bin/bash
# Commit results/<model>/<task>/ to the `results` branch (race-safe retry).
set -x
cd "$GITHUB_WORKSPACE"
if [ ! -d results ]; then echo "no results dir"; exit 0; fi
git config user.email "actions@github.com"
git config user.name "ple-rerun27-bot"
# save results aside, switch to results branch
mv results /tmp/results-stash
git fetch origin results 2>/dev/null || true
if git rev-parse --verify origin/results >/dev/null 2>&1; then
  git checkout -B results origin/results
else
  git checkout --orphan results
  git rm -rf . >/dev/null 2>&1 || true
fi
mkdir -p results
cp -r /tmp/results-stash/* results/ 2>/dev/null || true
git add results
git commit -qm "results: $MODEL/$TASK run $GITHUB_RUN_ID" || { echo "nothing to commit"; exit 0; }
for i in $(seq 1 12); do
  if git push origin HEAD:results; then echo PUSH_OK; exit 0; fi
  echo "push race, retry $i"
  git fetch origin results
  git rebase origin/results || { git rebase --abort; git merge -X ours origin/results --no-edit || true; }
  sleep $((RANDOM % 10 + 3))
done
echo PUSH_FAILED
exit 1
