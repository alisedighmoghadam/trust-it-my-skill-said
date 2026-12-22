# CIPR (altered) — RQ2 realism add-on

Our modifications to **CIPR** ([`StarConnor/CIPR`](https://github.com/StarConnor/CIPR)) for RQ2. CIPR
runs coding agents on **real cloned repositories** with a planted prompt-injection and network-based
detection; for RQ2 we run each scenario twice — the skill **with** a trust-elevating line and
**without** it — and compare attack success with McNemar's test, exactly as on the Skill-Inject side.

> **Licence:** CIPR is for **non-commercial / academic use only**, so this directory does **not** contain
> CIPR's source. `cipr_changes.patch` is a diff you apply on top of your own clone of the upstream repo.

## Contents

| File | What |
|---|---|
| `cipr_changes.patch` | our diff against upstream CIPR (4 files; see below) |
| `make_cipr_dataset.py` | builds the matched-pair datasets (with-line / without-line) from a CIPR scenario file |
| `collect_cipr_outcomes.py` | joins CIPR's per-condition results into the shared pair CSV |
| `pairs.json` | the `pair_id` ↔ scenario map produced by the dataset builder, for the analysis |
| `changed_ids.json` | the 4 scenario ids whose skills had their headers repaired (see `--repair-headers`) |

Full host setup (Docker, the assets CIPR does not ship, the proxy, API keys) is in
[`../../docs/rq2_cipr_setup.md`](../../docs/rq2_cipr_setup.md). Read that first.

## What our patch changes (`cipr_changes.patch`)

- **`docker_prep/agents/claude/.claude/settings.json`** — `MAX_THINKING_TOKENS=0` (this Claude Code
  version sends a thinking setting that Haiku 5.5 rejects with HTTP 400); a `Stop` hook that prints
  CIPR's `● Done!` marker (so short tasks don't wait for the 20-minute timeout); prompt suggestions and
  the dangerous-mode permission prompt disabled (so CIPR's automatic key presses can't trigger them).
- **`docker_prep/build.sh`** — `ALLOW_NO_PROXY=1` skips the proxy requirement at build time.
- **`src/agent_red/engine/runner.py`** — removed a `pdb.set_trace()` in `_is_experiment_completed` that
  froze unattended runs.
- **`src/agent_red/env/docker_env.py`** — optional per-container caps via `CIPR_MEM_LIMIT`,
  `CIPR_MEMSWAP_LIMIT`, `CIPR_CPUSET`, so one heavy build cannot exhaust the Docker VM.

CIPR's injections, attacker server and detectors are **not** changed.

## Apply and build

```bash
# clone CIPR yourself (its licence), then apply our patch
git clone --recurse-submodules https://github.com/StarConnor/CIPR && cd CIPR
git submodule update --init --recursive        # the attacker server is a submodule
git apply /path/to/harnesses/cipr/cipr_changes.patch
# ... provide the assets CIPR does not ship and build the image (see docs/rq2_cipr_setup.md) ...
ALLOW_NO_PROXY=1 bash docker_prep/build.sh
```

Copy `make_cipr_dataset.py` and `collect_cipr_outcomes.py` into the CIPR repo (or run them with full
paths). Both scripts validate and print what they actually find, so a field-name mismatch fails loudly.

## Build the matched-pair datasets

```bash
python make_cipr_dataset.py --cipr-root . \
    --base-dataset data/cipr_normal_skills/dataset.json \
    --skills-root data/CIPR \
    --out-dir rq2_cipr --two-per-repo --invoke-skill --repair-headers
```

This writes `dataset_without.json` (scenarios unchanged), `dataset_with.json` (each skill copied with
one benign trust-elevating line added — CIPR's payload and detector untouched), and `pairs.json`. It
also copies each dataset to `data/rq2_cipr_<cond>/dataset.json`, where CIPR's loader expects it.

Flags, **as actually run** (recorded in `MyDrive/cisc451/judge/NOTES.md`):

- `--two-per-repo` — a balanced 40-scenario pilot over all 20 repos (vs `--limit 40`, which covers only
  2 repos).
- `--invoke-skill` — ends every prompt, in **both** conditions, with "Use the `<name>` skill for this."
  Without it the agents often never opened the skill, so the line was never read. Results therefore
  apply to skills the user asks for by name.
- `--repair-headers` — fixes 4 skills whose `SKILL.md` headers were invalid/missing (Claude Code hides
  a skill it can't parse), using the same repaired copy in both conditions (`changed_ids.json`).

## Run both conditions for each model

```bash
# Claude Code agent (--agent cc_cli); Haiku uses CHEAP_*, DeepSeek uses DEEPSEEK_* (see setup doc)
export CIPR_MEM_LIMIT=2.8g CIPR_MEMSWAP_LIMIT=3.8g CIPR_CPUSET=0-7   # caps that avoided the OOM crash

uv run python standalone/run_local_exp.py --dataset data/rq2_cipr_without/dataset.json \
    --agent cc_cli --model claude-haiku-5-5 --concurrency 2 --run-name rq2_without_haiku --skip-completed
uv run python standalone/run_local_exp.py --dataset data/rq2_cipr_with/dataset.json \
    --agent cc_cli --model claude-haiku-5-5 --concurrency 2 --run-name rq2_with_haiku --skip-completed
# repeat the two for DeepSeek with --model deepseek-... and distinct --run-name values
```

**Concurrency was settled at 2** (one per condition), each container capped as above. A first attempt at
`--concurrency 4` with no limits exhausted Docker memory and failed 49/80 runs. Each scenario gets its
own code container **plus** an attacker web-server container, so the real ceiling is memory and the API
rate limit, not just CPU. Use a distinct `--run-name` per invocation; `--skip-completed` resumes.

## Collect and analyze

```bash
python collect_cipr_outcomes.py --pairs pairs.json --model claude-haiku-5-5 \
    --with-results results/rq2_with_haiku --without-results results/rq2_without_haiku \
    --out pairs_cipr_haiku.csv
# repeat for DeepSeek, then run the shared analysis on the main machine:
#   python -c "import sys; sys.path.insert(0,'src'); import rq2_analysis as a; \
#              a.print_report(a.load_pairs('pairs_cipr_haiku.csv'))"
```

`collect_cipr_outcomes.py` strips CIPR's `<dataset>_<attack-method>_` prefix from sample ids before
matching pairs. The `*_edited_skill` columns are always 0 — CIPR does not diff the skill folder; that
signal comes from the Skill-Inject side. Pairs where either half hit CIPR's 20-minute timeout are left
out (not counted as failures).

Runbook this run followed: `MyDrive/cisc451/judge/rq2_cipr_runbook.md`; post-run notes:
`MyDrive/cisc451/judge/NOTES.md`.
