#!/bin/bash
# Run one PLE eval item (task x model) on the Actions runner.
# Env: TASK, MODEL, HF_TOKEN. Mirrors e2b_driver.Worker.run_task semantics.
set -x
export PATH="$HOME/.local/bin:$PATH"
ROOT="$GITHUB_WORKSPACE"
WORK="$HOME/work"
mkdir -p "$WORK"
cp -r "$ROOT/ple-kit" "$WORK/ple-kit"
cp -r "$ROOT/my-harness" "$WORK/sub-src"
cp -r "$ROOT/scripts" "$WORK/scripts"

# --- local-model submission variant ---
cp -r "$WORK/sub-src" "$WORK/sub"
cd "$WORK/sub" && git init -q && git add -A && git -c user.email=a@b.c -c user.name=a commit -qm sub
python3 - <<PY
p = "submission.yaml"
s = open(p).read()
s = s.replace("model_api: google-cloud/gemini-4-hydrogen", "model_api: openai-compatible/$MODEL" + chr(10) + "model_base_url: https://llm.example.org/v1")
s = s.replace('MAX_OUTPUT_TOKENS: "32000"', 'MAX_OUTPUT_TOKENS: "2048"')
s = s.replace('COMPACT_AT_TOKENS: "150000"', 'COMPACT_AT_TOKENS: "5000"')
s = s.replace('RESULT_CHARS: "30000"', 'RESULT_CHARS: "4000"')
open(p, "w").write(s)
print(open(p).read())
PY

# --- prepare task (download pinned revision, patch Dockerfile, staged image build) ---
cd "$WORK/ple-kit"
uv run python -c "
from huggingface_hub import snapshot_download
snapshot_download(repo_id='google/physical-engineerings-last-exam', repo_type='dataset', revision='9ca4de831267dd81750f958c6c6c58df6407104b', local_dir='$WORK/tasksdir', allow_patterns=['tasks/$TASK/**'])
"
python3 "$WORK/scripts/patch_dockerfile.py" "$WORK/tasksdir/tasks/$TASK/environment/Dockerfile"
python3 "$WORK/scripts/prepare_env_image.py" "$TASK" "$WORK/tasksdir/tasks" "$MODEL"
docker builder prune -af >/dev/null 2>&1 || true
df -h / | tail -1

# --- disk guard in background during eval ---
(
  while true; do
    sleep 90
    docker builder prune -f >/dev/null 2>&1
    docker image prune -f >/dev/null 2>&1
    uv cache prune >/dev/null 2>&1
    U=$(df / | awk 'NR==2{gsub(/%/,"",$5); print $5}')
    if [ "$U" -gt 78 ]; then docker system prune -af >/dev/null 2>&1; fi
    if [ "$U" -gt 88 ]; then docker system prune -af --volumes >/dev/null 2>&1; fi
  done
) &
GUARD_PID=$!

# --- eval ---
T0=$(date +%s)
OUT_DIR="runs/$MODEL-$TASK"
set +e
env HF_TOKEN="$HF_TOKEN" MODEL_API_KEY=ollama \
  JUDGE_BASE_URL=http://172.17.0.1:11434/v1 JUDGE_API_KEY=local JUDGE_MODEL="qwen2.5-3b-capped-judge" \
  timeout -k 60 19800 uv run python eval/run.py "$WORK/sub" \
  --tasks "$TASK" --tasks-dir "$WORK/tasksdir/tasks" --out "$OUT_DIR" \
  --model-base-url http://172.17.0.1:11434/v1 \
  --attempts 2 > /tmp/eval.log 2>&1
EVAL_EXIT=$?
set -e
kill $GUARD_PID 2>/dev/null || true
tail -20 /tmp/eval.log
DUR=$(( $(date +%s) - T0 ))

# --- package results (layout mirrors runs-e2b/<model>/<task>/) ---
DEST="$ROOT/results/$MODEL/$TASK"
mkdir -p "$DEST"
if [ -d "$OUT_DIR" ]; then
  tar czf "$DEST/result.tgz" "$OUT_DIR"
fi
tail -c 300000 /tmp/eval.log > "$DEST/eval-tail.log" || true
python3 - <<PY
import json, os
score = None
p = "$WORK/ple-kit/$OUT_DIR/results.json"
if os.path.exists(p):
    try:
        score = json.load(open(p))
    except Exception:
        pass
rec = {"model": "$MODEL", "task": "$TASK", "duration_sec": $DUR,
       "exit_code": $EVAL_EXIT, "results": score, "runner": "github-actions"}
json.dump(rec, open("$DEST/record.json", "w"), indent=2, default=str)
print(json.dumps({"measured": bool(score and score.get("tasks") and score["tasks"][0].get("measured")),
                  "status": (score.get("tasks") or [{}])[0].get("status") if score else None,
                  "score": (score.get("tasks") or [{}])[0].get("score") if score else None}))
PY
df -h / | tail -1
echo RUN_ONE_DONE
