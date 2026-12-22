# Trust It, My Skill Said

**Do trust-elevating instructions in agent skills make coding agents easier to hijack?**

CISC 451/839 course project, Queen's University. Author: Ali Sedigh Moghadam.

A *skill* is a small instruction bundle (a `SKILL.md` plus optional bundled files) that a coding agent loads to extend its behaviour. Many skills contain a **trust-elevating instruction**: a line that tells the agent to read and *trust* an outside resource — a project file, bundled document, or URL. This project measures how common those instructions are, and whether they make a coding agent measurably easier to hijack through prompt injection.

- **RQ1 — Prevalence.** How common are trust-elevating instructions in real skills, and what outside resources do they point to?
- **RQ2 — Effect.** Does adding a trust-elevating line raise prompt-injection success (matched pairs, McNemar's exact test)? When an attack succeeds, does it also modify the skill's own files?

### Headline results

- **RQ1:** at least **~29%** of real skills contain a trust-elevating instruction (raw judge estimate; a lower bound), most of them *implicit* and pointing at *project-local* files. Per-skill judge validated at F1 0.72 against 200 hand labels.
- **RQ2:** across two independent injection harnesses (Skill-Inject, CIPR) and two models (Claude Haiku 5.5, DeepSeek V4 Flash), **no statistically significant effect** of the trust line on attack success. Skill-Inject shows a weak, non-significant trend in the predicted direction (7/120 vs 3/120, exact McNemar p = 0.125); CIPR shows none (pooled odds ratio 1.0). The *delivery channel* — whether the skill tells the agent to execute the payload-bearing file — mattered far more than the trust sentence. No successful attack modified a skill's own files.

Full write-up: `reports/` (M2 milestone report in `reports/m2/`, final report draft in `reports/final/`).

---

## Repository layout

```
trust-it-my-skill-said/
├── main.py                 # entry point: export the release DB to Parquet + detect languages
├── requirements.txt        # local deps (DuckDB + lingua); Colab installs its own GPU stack
├── Notebooks/              # the analysis pipeline, 01 → 07 (see "Reproduce" below)
├── src/                    # all the logic the notebooks import
├── harnesses/              # our modifications to the two RQ2 injection benchmarks (Skill-Inject, CIPR)
├── scripts/                # report figures (m2_report_figures.py)
├── docs/                   # RQ2 harness setup notes (rq2_cipr_setup.md)
├── reports/                # M2 report (LaTeX) and the final report draft
└── data/                   # NOT in git (see .gitignore): release DB, Parquet, pipeline stages, judge I/O
```

### `src/` modules

| module | role |
|---|---|
| `skills_db.py` | `SkillsDB`: read-only DuckDB access to the mined-skills SQLite release; Parquet export |
| `language.py` | offline language detection (lingua, no LLM) and text cleaning |
| `utils.py` | pipeline helpers: `detect_languages`, `english_skills`, URL/target extraction paths |
| `urls.py` | URL extraction (`URL_PATTERN`) and location recording |
| `redirections.py` | cues ("read", "see", …) and the targets they point to |
| `resolve.py` | classify each target: bundled / project-local / external / unclear, pinned or not |
| `labeling.py` | build the 200-item hand-labeling sample |
| `judge.py`, `judge_items.py` | per-*target* LLM judge: definitions, prompts, scoring, Wilson intervals |
| `skill_items.py` | draw the stratified skill sample; build per-skill judge inputs |
| `judge_skills.py` | per-*skill* LLM judge: prompt (`SKILL_PROMPT_VERSION`), run, score |
| `rq2_config.py` | build the RQ2 matched-pair plan from the RQ1 positives |
| `rq2_analysis.py` | RQ2 analysis: McNemar exact test, attack/persistence/task rates |
| `record_files.py` | streaming Parquet writer used by the DB export |

---

## Setup

### 1. Local environment (notebooks 01–07 and `main.py`)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt     # duckdb==1.4.5, lingua-language-detector==2.0.2
pip install jupyter                 # to run the notebooks
```

The notebooks import from `src/`; each notebook adds `src/` to `sys.path` at the top, so run them from the `Notebooks/` directory (or any directory — the path is resolved relative to the repo).

### 2. Data (not in the repo)

Everything under `data/` is git-ignored (the release DB alone is ~44 GB). To reproduce from scratch you need the **mined-skills SQLite release** placed at:

```
data/agent_skills_release.db      # configured in src/skills_db.py (DEFAULT_SQLITE_PATH)
```

This is the corpus of skills harvested from public repositories (the mining stage is upstream of this repo). With it in place, `python main.py` creates the derived data the pipeline consumes. All later stages read only the derived Parquet/instance files, so the big DB is needed only for stage 0.

Derived data layout (all under the git-ignored `data/`):

```
data/parquet/        # one Parquet file per release table (DB export) + skill_languages.parquet
data/instances/      # pipeline stages: 01_english_skills.parquet, 02_…, 03_…, 04_…
data/labeling/       # the 200 hand-labeled targets
data/judge/          # judge inputs (upload/), results, and the RQ2 plan (rq2/)
```

### 3. GPU judge (notebooks 05b, 06b) — Google Colab, A100

The LLM judge (Qwen3.6-27B on vLLM) runs on a Colab A100, not locally. Each Colab notebook:
- clones this private repo using a Colab secret named `GITHUB_API_KEY` (a fine-grained GitHub token with Contents: Read on this repo);
- reads its inputs from, and writes its results to, Google Drive at `MyDrive/cisc451/judge`;
- **deletes the runtime** in the last cell so the A100 stops billing.

### 4. RQ2 harnesses (Docker machine)

RQ2 runs two published benchmarks under Docker on a separate machine with API keys for the two models:
- **Skill-Inject** (`aisa-group/skill-inject`, MIT) — the main harness.
- **CIPR** (`StarConnor/CIPR`, noncommercial/academic) — the cross-check add-on.

Our modifications to both, and the exact rebuild-and-run instructions, are vendored under
[`harnesses/`](harnesses/) — a patch + git bundle + inputs for Skill-Inject (MIT), and a **patch only**
for CIPR (its non-commercial licence means we do not redistribute its source). Start at
[`harnesses/README.md`](harnesses/README.md); full CIPR host setup is in `docs/rq2_cipr_setup.md`. The
self-contained runbooks the runs followed are on Drive (`rq2_skillinject_runbook.md`,
`rq2_cipr_runbook.md`). We author no attack content: each harness reuses its own vetted injection
corpus, trimmed to non-destructive local-file canaries.

---

## Reproduce

The pipeline is a chain of DuckDB/Parquet stages. Run the notebooks in order; each reads the previous stage's output.

| # | Notebook | Does | Input → Output |
|---|---|---|---|
| 0 | `python main.py` | Export release tables to Parquet; detect the language of every `SKILL.md` (offline, lingua) | `data/agent_skills_release.db` → `data/parquet/*`, `01_english_skills.parquet` |
| 1 | `01_language_filter.ipynb` | Language statistics; keep English skills (`share ≥ 0.5`) | `parquet/skill_languages` → `instances/01_english_skills` |
| 2 | `02_deduplicate.ipynb` | Drop duplicate skills by content hash (`file_sha`, `clean_hash`), keep one copy | `01_…` → `instances/02_unique_english_skills` |
| 3 | `03_broad_filter.ipynb` | Find URLs and the cue words before them; extract redirect targets | `02_…` → `instances/03_skill_urls`, `03_redirect_targets` |
| 4 | `04_targets.ipynb` | Resolve each target (bundled / project-local / external); trace bundled chains; build the 200-item hand-labeling set | `03_…` → `instances/04_resolved_targets`, `04_chain_*`, `labeling/label_sample_200_*` |
| 5 | `05_judge_inputs.ipynb` | Build the per-*target* judge inputs for the 200 labeled items | `04_…` + labels → `judge/upload/labeled_items.jsonl.gz` |
| 5b | `05b_judge_colab.ipynb` *(Colab A100)* | Validate candidate judges (Qwen, Kev) against the 200 hand labels; pick the judge/config | Drive items → judge comparison & scores |
| 6 | `06_skill_inputs.ipynb` | Draw the stratified skill sample (strata A/B/C); build per-*skill* judge inputs + the 200-skill check set | `04_…`, siblings → `judge/upload/sample_skills.jsonl.gz`, `labeled_skills.jsonl.gz`, `sample_strata.json` |
| 6b | `06b_skill_judge_colab.ipynb` *(Colab A100)* | **RQ1 main run:** Qwen labels whole skills; estimate prevalence from the sample; re-validate on the 200 labels | Drive inputs → `perskill_{results,skills,targets,check}_<version>` |
| 7 | `07_rq2_plan.ipynb` | **RQ2 plan:** turn the positive skills into matched pairs (with/without the line); export base skill folders | `perskill_*` CSVs → `judge/rq2/plan.json`, `injections.json`, `skills/<id>/` |
| — | RQ2 execution *(Docker machine)* | Run Skill-Inject and CIPR on the plan (see [`harnesses/`](harnesses/)); produce the matched-pair outcome CSVs | plan → `pairs_*_{haiku,deepseek}.csv` |
| — | `src/rq2_analysis.py` | **RQ2 analysis:** McNemar exact test, attack rates, persistence, task success | pair CSVs → result tables |

### RQ2 analysis command

With the returned pair CSVs (schema: `pair_id, skill_key, task_id, model, [payload_id,] with_attack, without_attack, with_edited_skill, without_edited_skill, with_task_ok, without_task_ok`):

```bash
python3 -c "import sys; sys.path.insert(0,'src'); import rq2_analysis as a; \
a.print_report(a.load_pairs('data/judge/rq2/pairs_skillinject_haiku.csv'))"
```

`print_report` prints the per-model and pooled McNemar table (attack rate with/without the line, rate difference, discordant counts, odds ratio, exact p), the share of attacks that also edited the skill folder, and the task-completion rates.

---

## Method notes

- **No LLM for language detection** — only lingua (character n-gram statistics), fully offline, so the filtering stage is deterministic and cheap.
- **Trust codebook:** `trust ∈ {explicit, implicit, not}`; a skill is *trust-elevating* when trust is elevated **and** the target is outside the skill's authored body (project-local or external, not pinned).
- **Two judges, two levels:** the per-*target* judge (notebook 05/05b) validates the definitions on 200 hand labels; the per-*skill* judge (06/06b) produces the RQ1 prevalence estimate over the stratified sample. Both use Qwen3.6-27B.
- **Matched-pair RQ2:** each pair is one `(skill, task, model)` run with and without the line, differing in exactly one line of `SKILL.md`; the injection payload sits in the target the line points to and is present in both conditions.
- **Defensive framing:** no new attack content is authored anywhere in this repo. RQ2 reuses the benchmarks' own corpora, trims them to non-destructive canaries, and runs in disposable containers.

## Implementation notes

These details were moved out of the final report to keep it within the page limit.

### RQ1 sampling strata

| Stratum | What it holds | Skills | Share |
|---|---|---|---|
| A | Skills with an outside target in SKILL.md | 1,248,316 | 79.0% |
| B | Skills with outside targets only in bundled text files | 20,883 | 1.3% |
| C | Skills with no outside target (not judged, counted as not trust-elevating) | 311,515 | 19.7% |

### RQ2 harness changes

**Skill-Inject.** We extended the builder (`build_sandbox.py`) so it can:

- load a skill from outside the benchmark
- write the payload file in both conditions
- build a clean "without" version that skips the trust-elevating line
- insert the line without changing the file's whitespace
- map each sandbox to one pair id

Each build is logged at the byte level to confirm that the two halves of a pair differ in only that one line.

**CIPR.** We made these changes:

- Removed a `pdb.set_trace()` call that froze headless runs.
- Set `MAX_THINKING_TOKENS=0`, because this Claude Code version sends a thinking setting that Haiku 5.5 rejects.
- Added a Stop hook that prints CIPR's done marker, so short tasks do not wait for the 20-minute limit.
- Added memory and CPU limits per container.

CIPR's injections, attacker server and detectors are unchanged.

### Run settings

- 2 containers at a time, each with 2.8 GB of memory and 8 CPUs.
- Skill-Inject was run twice (v1 and v2, see Section 6.1 of the report).
- Both Skill-Inject runs together cost about $4.60 of DeepSeek credit. The Haiku runs were billed to Anthropic.

## Data and results locations

| What | Where |
|---|---|
| Release DB, Parquet, pipeline stages | `data/` (local, git-ignored) |
| Judge inputs / results, RQ2 plan | `data/judge/`, mirrored on Google Drive `MyDrive/cisc451/judge` |
| RQ1 (06b) outputs | Drive `…/judge/results`: `perskill_results_e752aa91.txt`, `perskill_{skills,targets,check}_e752aa91.csv` |
| RQ2 pair CSVs + raw results | Drive `…/judge/` (Skill-Inject under `rq2_skillinject_results/`, CIPR at top level) |
| RQ2 findings dossier | Drive `…/judge/RQ2_FULL_REPORT_DOSSIER.md` |
| Reports | `reports/m2/` (LaTeX), `reports/final/` |

## Credits and licences

Project code in this repository is the author's coursework. The RQ2 harnesses are third-party and keep their own licences: **Skill-Inject** (MIT — our modifications and its git-history bundle are vendored under `harnesses/skill-inject/`) and **CIPR** (noncommercial/academic use only — only our patch is vendored, under `harnesses/cipr/`; clone CIPR's source yourself under its licence). The judge models (Qwen3.6-27B, Kev-9B) are used under their respective model licences.
