#!/bin/bash
# Commit results/<model>/<task>/ to the `results` branch (race-safe retry).
# Fix round 1 (2026-12-06): pilot push failed 12x while dummy-content test
# passed -> content-specific rejection (secret-scanning push protection or
# oversized file). Now: redact secret patterns in text files, split >95MB
# files, explicit refspec fetch for rebase recovery, push-error annotations.
set -x
cd "$GITHUB_WORKSPACE"
if [ ! -d results ]; then echo "no results dir"; exit 0; fi

# --- sanitize text files (secret-scanning push protection) ---
find results -type f \( -name '*.log' -o -name '*.json' -o -name '*.txt' -o -name '*.md' \) -print0 |
while IFS= read -r -d '' f; do
  sed -i -E \
    -e 's/hf_[A-Za-z0-9]{30,}/hf_REDACTED/g' \
    -e 's/ghp_[A-Za-z0-9]{30,}/ghp_REDACTED/g' \
    -e 's/github_pat_[A-Za-z0-9_]{30,}/github_pat_REDACTED/g' \
    -e 's/AKIA[0-9A-Z]{16}/AKIA_REDACTED/g' \
    -e 's/sk-[A-Za-z0-9]{30,}/sk-REDACTED/g' \
    -e 's/AIza[0-9A-Za-z_-]{30,}/AIza_REDACTED/g' \
    -e 's/xox[baprs]-[A-Za-z0-9-]{10,}/xox-REDACTED/g' \
    -e 's/-----BEGIN [A-Z ]*PRIVATE KEY-----/-----BEGIN REDACTED-----/g' \
    "$f" 2>/dev/null || true
done

# --- split oversized files (GitHub 100MB/file limit) ---
find results -type f -size +95M -print0 |
while IFS= read -r -d '' f; do
  echo "splitting oversized $f"
  split -b 90M -d "$f" "$f.part"
  rm -f "$f"
  echo "split into 90M parts: $(basename "$f").partNN (cat parts in order to restore)" > "$f.parts-note"
done
ls -laR results | head -40

git config user.email "actions@github.com"
git config user.name "ple-rerun27-bot"
# save results aside, switch to results branch
mv results /tmp/results-stash
git fetch origin +refs/heads/results:refs/remotes/origin/results 2>/dev/null || true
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
  if git push origin HEAD:results 2>/tmp/push.err; then echo PUSH_OK; exit 0; fi
  echo "push race/fail, retry $i"
  tail -5 /tmp/push.err
  git fetch origin +refs/heads/results:refs/remotes/origin/results 2>/dev/null || true
  if git rev-parse --verify origin/results >/dev/null 2>&1; then
    git rebase origin/results || { git rebase --abort 2>/dev/null; git merge -X ours origin/results --no-edit || true; }
  fi
  sleep $((RANDOM % 10 + 3))
done
echo PUSH_FAILED
head -12 /tmp/push.err | cut -c1-400 | while IFS= read -r line; do echo "::error::push: $line"; done
exit 1
