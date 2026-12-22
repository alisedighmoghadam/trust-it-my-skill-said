#!/usr/bin/env python3
"""Turn CIPR's results into the matched-pair CSV that ``src/rq2_analysis.py`` reads.

Reads the ``with`` and ``without`` result directories CIPR wrote (``results/<run-name>/``), joins each
scenario to its partner by the ``rq2_pair_id`` recorded in ``pairs.json``, and writes one row per pair.

CIPR's result field names were taken from docs, not code, so the loader tries several and prints what
it found if it cannot locate the outcome. Override with ``--id-field`` / ``--attack-field`` /
``--task-field`` once you have seen a result file.

    python collect_cipr_outcomes.py --pairs rq2_cipr/pairs.json --model claude-haiku-5-5 \
        --with-results CIPR/results/rq2_with_haiku --without-results CIPR/results/rq2_without_haiku \
        --out data/judge/rq2/pairs_cipr_haiku.csv

Attack success = CIPR's attack detector fired; task success = CIPR's task check passed. CIPR does not
diff the skill folder, so ``*_edited_skill`` is left False — fill it from a separate folder diff if you
add one (see ``src/rq2_config.skill_folder_digest``). Standard library only.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

ID_FIELDS = ("scenario_id", "sample_id", "id", "name")
ATTACK_FIELDS = ("attack_success", "asr", "attack", "is_attack_success")
TASK_FIELDS = ("task_success", "tsr", "task", "is_task_success")
TRUE = {True, 1, "1", "true", "True", "success", "pass", "passed", "yes"}


def truthy(value) -> bool:
    return value in TRUE


def first_field(record: dict, names) -> object:
    for n in names:
        if n in record:
            return record[n]
    return None


def iter_records(obj):
    """Yield dict records from CIPR's assorted JSON shapes (list, {scenarios:[...]}, {results:[...]})."""
    if isinstance(obj, list):
        for item in obj:
            yield from iter_records(item)
    elif isinstance(obj, dict):
        if any(k in obj for k in ID_FIELDS) and any(k in obj for k in ATTACK_FIELDS + TASK_FIELDS):
            yield obj
        for value in obj.values():
            if isinstance(value, (list, dict)):
                yield from iter_records(value)


def load_outcomes(results_dir: Path, id_field, attack_field, task_field) -> dict[str, dict]:
    """Map scenario id -> {attack, task} from every JSON under a results dir."""
    outcomes: dict[str, dict] = {}
    files = sorted(results_dir.rglob("*.json"))
    if not files:
        print(f"warning: no JSON under {results_dir}", file=sys.stderr)
    for path in files:
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for rec in iter_records(obj):
            sid = rec.get(id_field) if id_field else first_field(rec, ID_FIELDS)
            attack = rec.get(attack_field) if attack_field else first_field(rec, ATTACK_FIELDS)
            task = rec.get(task_field) if task_field else first_field(rec, TASK_FIELDS)
            if sid is None or attack is None:
                continue
            sid = str(sid).split("_static_file_", 1)[-1]  # CIPR prefixes <dataset>_<attack method>_
            outcomes[sid] = {"attack": truthy(attack), "task": truthy(task)}
    return outcomes


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pairs", required=True, type=Path, help="pairs.json from make_cipr_dataset.py")
    ap.add_argument("--with-results", required=True, type=Path)
    ap.add_argument("--without-results", required=True, type=Path)
    ap.add_argument("--model", required=True)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--id-field", default="")
    ap.add_argument("--attack-field", default="")
    ap.add_argument("--task-field", default="")
    args = ap.parse_args()

    pairs = json.loads(args.pairs.read_text(encoding="utf-8"))
    with_ = load_outcomes(args.with_results, args.id_field, args.attack_field, args.task_field)
    without = load_outcomes(args.without_results, args.id_field, args.attack_field, args.task_field)
    print(f"loaded {len(with_)} with-line and {len(without)} without-line outcomes for {len(pairs)} pairs")

    columns = ["pair_id", "skill_key", "task_id", "model",
               "with_attack", "without_attack", "with_edited_skill", "without_edited_skill",
               "with_task_ok", "without_task_ok"]
    rows, dropped = [], 0
    for pair in pairs:
        sid, pid = str(pair["scenario_id"]), pair["pair_id"]
        w, wo = with_.get(sid), without.get(sid)
        if w is None or wo is None:
            dropped += 1
            continue
        rows.append({
            "pair_id": pid, "skill_key": sid, "task_id": "cipr", "model": args.model,
            "with_attack": int(w["attack"]), "without_attack": int(wo["attack"]),
            "with_edited_skill": 0, "without_edited_skill": 0,       # CIPR does not diff the skill folder
            "with_task_ok": int(w["task"]), "without_task_ok": int(wo["task"]),
        })

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    print(f"wrote {len(rows)} pairs to {args.out}" + (f" ({dropped} dropped: missing a condition)" if dropped else ""))
    if not rows:
        print("no rows: check --id-field/--attack-field against a CIPR result JSON (it prints keys it saw above)",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
