# xiaozhi-ple-harness

A plan-work-verify-improve harness for the PLE (Physical-Engineering's Last
Exam) benchmark, running on `google-cloud/claude-opus-5-5`.

## How it works

Each task runs through five phases, each a separate model conversation on a
shared streaming engine (`serve.py`, protocol plumbing in `taskbridge.py`):

0. **Recon** — the harness itself lists the task files and probes the
   container's Python libraries before any model call, so the plan starts
   grounded.
1. **Plan** — a read-only planner writes a structured plan: deliverables
   with exact paths and formats, a numbered hard-constraint ledger, soft
   constraints, any optimization objective, method, and per-item checks.
2. **Work** — a worker with full tools (bash, read/write/edit file, plus the
   task's MCP tools) executes the plan, writing each deliverable early and
   re-opening it to check it.
3. **Verify** — a fresh read-only verifier opens every deliverable,
   recomputes key numbers independently, and marks every hard constraint
   MET / VIOLATED / UNCHECKED. Gaps go back to the worker for up to two fix
   rounds.
4. **Improve** — when verification passes, time remains, and the plan named
   an optimization objective, the worker improves the objective (deliverables
   backed up first), then a short re-verification re-checks the hard
   constraints; a failed re-verification restores the backup.
5. **Finish** — a final summary naming each deliverable, its key results,
   and the hard-constraint compliance statement.

The engine streams Chat Completions with retries, repairs rejected requests
(context overflow, unsupported parameters, output ceilings), continues
length-cut replies, and compacts long conversations. Task MCP servers are
offered directly when few, or through a catalog (`mcp_find` / `mcp_call`)
when many. Short tasks skip the plan/verify phases.

## Run locally

```bash
# from the ple-kit clone, with a model proxy or a local model configured
uv run python -m kit check ../my-harness
uv run python eval/run.py ../my-harness --env-file local.env
```

See `../DESIGN.md` for the full design and `docs/` in the kit for the
protocol, model, and scoring rules.
