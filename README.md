# ple-rerun27

Kaggle PLE (Physical Engineering's Last Exam) harness dev-set eval reruns on
GitHub Actions. 27 infrastructure-failed items from the 2026-12-05 E2B full
run (disk-overflow image builds, noresults, judge failures) re-run here with
local capped models (qwen2.5 3b/7b via Ollama). Results are committed to the
`results` branch as `results/<model>/<task>/{result.tgz,record.json}`.

- `matrix.json` controls which (task, model) items run on push to main.
- `scripts/run_one.sh` mirrors the E2B driver semantics (pinned dataset
  revision, staged env-image build, Harbor eval, attempts=2).
- Local-model dev artifacts are permitted by the competition rules; the
  formal entry declares a Google-sponsored model for Stage 2.
