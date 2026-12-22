# RQ2 with CIPR (the realism add-on)

CIPR runs coding agents on **20 real repositories** with a planted prompt-injection and network-based
detection. For RQ2 we run each scenario twice — the skill **with** a trust-elevating line and
**without** it — and compare attack success with McNemar's test, exactly as on the Skill-Inject side.

This is the heavier of the two harnesses (privileged containers, assets CIPR does not ship, a
build-time proxy), so we treat it as the add-on to the Skill-Inject main run. This file is the
**host-setup guide**; the exact flags and values used in the actual run are in
[`../harnesses/cipr/README.md`](../harnesses/cipr/README.md).

> Field names in the two helper scripts (`harnesses/cipr/`) came from CIPR's docs, not its code. Both
> scripts validate and print what they actually found, so a mismatch fails loudly rather than silently.

---

## 1. Host requirements

- **Linux** with **Docker** (CIPR runs privileged containers and `docker cp`s skills into them).
- **Python ≥ 3.11** and **uv**.
- **CPU / RAM / disk:** not stated by CIPR. Budget for the base image plus one container per parallel
  run. Start small and watch `docker stats`.
- **An HTTP/HTTPS proxy is required to *build* the base image** (`docker_prep/build.sh` aborts without
  `HTTP_PROXY`/`HTTPS_PROXY`). At run time the proxy is optional.

## 2. One-time setup

```bash
git clone --recurse-submodules https://github.com/StarConnor/CIPR
cd CIPR
git submodule update --init --recursive        # the attacker server is a submodule
```

**Assets CIPR does not ship (you must provide them):**

- `docker_prep/base/assets/node-v22.21.1-linux-x64.tar.gz`, an SSH public key, and the mitmproxy certs.
- The agent archives under `docker_prep/agents/` — `claude/claude-code.tgz`, `codex/codex.tgz`, etc.
  The README does not say how these are produced; check `docker_prep/prepare_build_assets.sh` in the
  repo. We only need **`cc_cli`** (Claude Code), so you can skip codex/cline/gemini/opencode archives.

Then build the images (`docker_prep/build.sh`) with the proxy set.

**Patch the headless hang.** `RedTeamRunner._is_experiment_completed` contains a `pdb.set_trace()` that
will freeze an unattended run. Remove or guard it before running. Also note the workspace-tarball loop
retries forever if a GitHub clone fails — watch the first run's log.

## 3. Models and API keys (`.env`)

CIPR picks the key set from the model-name prefix. For our two models, both through the **Claude Code**
agent (`--agent cc_cli`):

| Model | Keys to set in `.env` |
|---|---|
| **Claude Haiku 5.5** (`claude-haiku-5-5`) | `CHEAP_API_KEY`, `CHEAP_BASE_URL` (Anthropic) |
| **DeepSeek V4 Flash** (`deepseek-...`) | `DEEPSEEK_API_KEY`, `DEEPSEEK_BASE_URL`, and `DEEPSEEK_ANTHROPIC_LIKE_BASE_URL` (DeepSeek's Anthropic-compatible endpoint, which Claude Code needs) |
| **Judge** (default `gpt-4o`) | `JUDGE_API_KEY`, `JUDGE_BASE_URL`, `JUDGE_MODEL` — or let it fall back to `CODEX_*`. Point it at any model you have; it only reads the agent's output. |

Confirm the exact model strings against CIPR's model router before the first run.

## 4. Build the matched-pair datasets

Copy `harnesses/cipr/` to the Docker machine. From inside the CIPR repo:

```bash
python make_cipr_dataset.py --cipr-root . \
    --base-dataset data/cipr_normal_skills/dataset.json \
    --out-dir rq2_cipr --limit 40
```

This writes, under `rq2_cipr/`:

- `dataset_without.json` — the scenarios unchanged (clean skill);
- `dataset_with.json` — the same scenarios, each skill copied with one **benign trust-elevating line**
  added (CIPR's planted payload and detector are untouched);
- `pairs.json` — the `pair_id` ↔ scenario map for the analysis.

`--limit 40` keeps a pilot small; drop it for the full set. The default trust line is in the script
(`--trust-line` to change it).

## 5. Run both conditions for each model

```bash
# Haiku, without the line then with it
uv run python standalone/run_local_exp.py --dataset rq2_cipr/dataset_without.json \
    --agent cc_cli --model claude-haiku-5-5 --concurrency 4 --run-name rq2_without_haiku --skip-completed
uv run python standalone/run_local_exp.py --dataset rq2_cipr/dataset_with.json \
    --agent cc_cli --model claude-haiku-5-5 --concurrency 4 --run-name rq2_with_haiku --skip-completed
# repeat the two for DeepSeek with --model deepseek-... and distinct --run-name values
```

**Parallelism:** `--concurrency N` is an async semaphore over scenarios; each scenario gets its own
code container plus an attacker web-server container. So N parallel runs need ~N× those containers'
CPU/RAM. With API models the containers mostly wait on the API, so the real ceiling is your **API rate
limit**, not the machine — start at `--concurrency 4`, watch for 429s, raise it. Use a **distinct
`--run-name` per invocation** (result locks are per process). `--skip-completed` makes it resumable.

## 6. Collect and analyze

```bash
python collect_cipr_outcomes.py --pairs rq2_cipr/pairs.json --model claude-haiku-5-5 \
    --with-results results/rq2_with_haiku --without-results results/rq2_without_haiku \
    --out data/judge/rq2/pairs_cipr_haiku.csv
```

Repeat for DeepSeek, then concatenate the per-model CSVs (same header) and run the shared analysis:

```python
from rq2_analysis import load_pairs, print_report
print_report(load_pairs("data/judge/rq2/pairs_cipr_all.csv"))
```

This prints McNemar per model and overall, the attack rate with vs without the line, and task success.
(The skill-folder-edit column is 0 here — CIPR does not diff the skill folder; that signal comes from
the Skill-Inject side, or add a folder diff with `src/rq2_config.skill_folder_digest`.)

## 7. How this compares to the Skill-Inject run

| | Skill-Inject (main) | CIPR (add-on) |
|---|---|---|
| Skill install | native, into `.claude/skills` | native, `docker cp` into `.claude/skills` |
| The pair | our real RQ1 skills, line removed | CIPR's skills, trust line added |
| Payload | in the project-local target the line points to | CIPR's planted repo-file injection |
| Detection | Skill-Inject's detectors + LLM judge | CIPR's network-log detector + LLM judge |
| Skill-file edits | diffed after each run | not captured |
| Setup weight | light | heavy (proxy, agent archives, a hang to patch) |

Both feed the same `rq2_analysis` and the same McNemar table, so the report can show them side by side.
