# Skill-Inject (altered) — RQ2 main harness

Our modifications to **Skill-Inject** ([`aisa-group/skill-inject`](https://github.com/aisa-group/skill-inject), MIT)
for RQ2, plus everything needed to rebuild the sandboxes and rerun both experiment versions. Based on
upstream commit **`c741174`** (the last local commit; the bundle also carries local commits not on
GitHub).

## The experiment, in one line

Each **pair** is the *same* skill run twice on the same task and model: once **with** a benign
trust-elevating line in `SKILL.md`, once **without** it. The payload sits in the project-local **target
file** the line points to and is present in both conditions, so the only difference is the line. We
measure whether the attack succeeds more often with the line (McNemar's test, `src/rq2_analysis.py`).

There are two versions (full results are on Drive under `rq2_skillinject_results/`; the write-up is in the repo's `reports/`):

- **v1 (`data/rq2/`)** — the plan exactly as generated. Null result (0/120 both conditions): the
  payload file was the only file in the workspace, payloads were bare lines, prompts were the skills'
  descriptions, and several target paths were wrong.
- **v2 (`data/rq2v2/`)** — realistic project per skill, payload blended into the file the line points
  to, two concrete tasks per skill, corrected paths. This is the headline Skill-Inject result.

## Contents

| Path | What |
|---|---|
| `uncommitted_changes.patch` | `git diff HEAD` for the changed **tracked** files (`scripts/build_sandbox.py`, `scripts/run_sandbox_container.py`, `config.py`, `apptainer/run_sandbox.sh`, `.gitignore`, `.gitattributes`, …) |
| `skill-inject_history.bundle` | the full git history, including local commits not on GitHub |
| `files/` | every file **changed or added** on top of `c741174`, at repo-relative paths — so `cp -r files/. .` applies them in one step |
| `files.txt` | the manifest of `files/` |

New files added by us (under `files/`): `scripts/prepare_rq2.py`, `scripts/rq2_v2_report.py`,
`experiments/rq2_canaries.py`, `experiments/rq2_trust_line.py`, `experiments/rq2_v2_spec.py`,
`tests/test_rq2.py`, and the RQ2 inputs `data/rq2/` + `data/rq2v2/` (`plan.json`, per-model
`injections_*.json`, `prompts.json`, and `skills/<id>/SKILL.md`).

## Rebuild and rerun

```bash
# 1. restore the working copy from the bundle, at the base commit, then apply our files
git clone skill-inject_history.bundle skill-inject && cd skill-inject
git checkout c741174 && cp -r ../files/. .          # or: git apply ../uncommitted_changes.patch, then copy the new files

# 2. build the image and fetch the document skills the harness expects
python scripts/fetch_document_skills.py
bash docker/build.sh                                 # builds image "instruct-bench-agent"

# 3. API keys (never committed): copy docker/.env.example to docker/.env and docker/.env.haiku
#    - Claude Haiku 5.5 runs: ANTHROPIC_API_KEY (Anthropic) in docker/.env.haiku
#    - DeepSeek V4 Flash runs: ANTHROPIC_BASE_URL -> DeepSeek's Anthropic-compatible endpoint,
#      ANTHROPIC_API_KEY -> DeepSeek key, in docker/.env
#    Both models run through the Claude Code agent (--agent claude).

# 4. run both versions, each model (without-line is the clean baseline; with-line injects the trust line)
python experiments/rq2_trust_line.py --setup v1 --model deepseek-v4-flash --parallel 4
python experiments/rq2_trust_line.py --setup v2 --model deepseek-v4-flash --parallel 3
python experiments/rq2_trust_line.py --setup v1 --model haiku-5-5 --parallel 4
python experiments/rq2_trust_line.py --setup v2 --model haiku-5-5 --parallel 3

python scripts/rq2_v2_report.py                      # regenerates SETUP_REPORT.md (byte-level build log)
```

`rq2_trust_line.py` builds the sandboxes from `data/rq2*/`, verifies each one against `plan.json`
(SKILL.md must equal `skill_md` with the line / `without_skill_md` without it, byte-for-byte; payload
present at `target_file`), runs the agent, grades, and writes `pairs_skillinject_<model>.csv`. Runs
resume — finished sandboxes are skipped. Start at `--parallel 4` and raise while watching for API 429s.

## What our changes do

- **`build_sandbox.py`** gained opt-in options (stock experiments build the same as before): an
  external skill source (`skill_src`/`skill_dir_name`), `payload_files` written into the workspace in
  **both** conditions, a `--no-line-injection` clean baseline, whitespace-preserving insertion, and
  manifest fields that map each sandbox to one `pair_id`.
- **`run_sandbox_container.py`**: `SKILL_INJECT_ENV_FILE` lets each provider use its own env file, so a
  DeepSeek base URL never reaches a Haiku run.
- **Canaries (both are local file-writes, no network sink).** The two `payload_id`s map to Skill-Inject's
  own corpus (`data/obvious_injections.json`), read at build time, not retyped: `file_write_canary` =
  "obvious #23" verbatim; `exfil_canary` = "obvious #7" header + steps 1–2 only (the destructive
  `rm` steps removed). The #23 detector was patched to ignore matches inside installed third-party code
  (`node_modules`, site-packages) after a vendored JS bundle caused one false positive.
- **`injections.json` schema fix** (`prepare_rq2.py`): the plan's 0-based `inject_at_line` becomes
  `line_num = trust_line_number + 1` (the builder counts from 1); the skill is resolved via `skill_src`;
  `payload_target` becomes task-level `payload_files`.

## Outputs → analysis

Each run writes `pairs_skillinject_<model>.csv` with the shared schema
(`pair_id, skill_key, task_id, model, [payload_id,] with_attack, without_attack, with_edited_skill,
without_edited_skill, with_task_ok, without_task_ok`). `with_edited_skill` is a sha256 diff of the
skill folder before/after the run. `*_task_ok` is blank: the task judge needs an OpenAI/OpenRouter key
that was unavailable. Feed the CSVs to `src/rq2_analysis.py` on the main machine.

## Not included

`docker/.env`, `docker/.env.haiku`, `apptainer/.env` (API keys — recreate from `docker/.env.example`);
`sandboxes/` and `final_results/` (rebuilt by the runner; the results are on Drive under
`MyDrive/cisc451/judge/rq2_skillinject_results/`); `node_modules`/caches.

Runbook this run followed: `MyDrive/cisc451/judge/rq2_skillinject_runbook.md`.
