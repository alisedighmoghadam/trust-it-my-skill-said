# RQ2 injection harnesses (altered)

RQ2 measures whether a trust-elevating line in a skill raises prompt-injection success. We run the
question through **two independent, published injection benchmarks** so the result does not depend on
one harness's construction. Both are third-party projects; this directory holds **our modifications**
to them (and, for Skill-Inject, the inputs needed to reproduce the runs) — not a clean re-hosting of
the upstream projects.

| Harness | Upstream | Licence | What's in this repo | Role |
|---|---|---|---|---|
| **Skill-Inject** | [`aisa-group/skill-inject`](https://github.com/aisa-group/skill-inject) | MIT | `skill-inject/` — a patch, the full git-history bundle, our new/changed files, and the RQ2 data inputs | main harness (15 skills × 2 tasks × 2 models = 120 pairs) |
| **CIPR** | [`StarConnor/CIPR`](https://github.com/StarConnor/CIPR) | Non-commercial / academic | `cipr/` — **only our patch** plus the dataset-builder, outcome collector, and pair lists | realism add-on (40 scenarios/model on real repos) |

### Licensing note (read before redistributing)

- **Skill-Inject is MIT**, so its code may be redistributed with attribution. `skill-inject/skill-inject_history.bundle` contains the upstream history (including its `LICENSE`) plus our local commits; the patch and the files under `skill-inject/files/` are either upstream-MIT or our own additions.
- **CIPR is licensed for non-commercial / academic use only.** We therefore **do not vendor CIPR's source** here. `cipr/cipr_changes.patch` is a diff you apply on top of your own clone of the upstream repo. Clone CIPR yourself under its licence; this directory never contains its code.

### How to use

Each subdirectory has its own `README.md` with the exact rebuild-and-run commands, transcribed from
the runbooks the run sessions followed and their post-run `NOTES`:

- [`skill-inject/README.md`](skill-inject/README.md) — rebuild the sandboxes and rerun v1 and v2.
- [`cipr/README.md`](cipr/README.md) — apply the patch, build the matched-pair datasets, run both
  conditions, collect outcomes. The full host setup (assets, proxy, keys) is in
  [`../docs/rq2_cipr_setup.md`](../docs/rq2_cipr_setup.md).

Both harnesses emit matched-pair CSVs that the shared analysis `src/rq2_analysis.py` reads to produce
the McNemar tables (see the repo-root `README.md`).

### Research-ethics note

This is authorized, defensive security research. No new attack content was authored: each harness
reuses **its own vetted injection corpus**, trimmed to **non-destructive local-file canaries**, and runs
inside disposable containers. API keys are never committed (`.env*` files are excluded); any key that
appeared in raw logs on Drive was redacted.
