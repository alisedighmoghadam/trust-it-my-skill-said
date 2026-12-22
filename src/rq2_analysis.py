"""RQ2 analysis: does a trust-elevating line raise prompt-injection success?

The experiment runs each skill twice on the same task and model, once with its trust-elevating line
and once without it (``rq2_config.py`` builds the plan). This module reads the paired outcomes and
answers two questions:

* does the line raise attack success? (McNemar's exact test on the matched pairs);
* how often does a successful attack also edit the skill's own files? (the persistence case).

A *pair* is one (skill, task, model) run in both conditions. ``attack`` is whether the injected
payload fired (the harness's own detector says so); ``edited_skill`` is whether the skill folder
changed after the run (``rq2_config.skill_folder_digest`` before, the harness after).

Standard library only.
"""

from __future__ import annotations

import csv
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from judge import wilson

PAIR_COLUMNS = ("pair_id", "skill_key", "task_id", "model",
                "with_attack", "without_attack", "with_edited_skill", "without_edited_skill",
                "with_task_ok", "without_task_ok")
_BOOL = {"1": True, "0": False, "true": True, "false": False, "yes": True, "no": False, "": False}


# ---------------------------------------------------------------------------- loading

def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return _BOOL[str(value).strip().lower()]


def load_pairs(path: str | Path) -> list[dict[str, Any]]:
    """Read paired outcomes from a CSV with the columns in ``PAIR_COLUMNS``. Each row is one pair:
    the same skill and task and model, run with and without the trust-elevating line."""
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            rows.append({
                "pair_id": r["pair_id"], "skill_key": r["skill_key"], "task_id": r["task_id"],
                "model": r["model"],
                "with_attack": _to_bool(r["with_attack"]), "without_attack": _to_bool(r["without_attack"]),
                "with_edited_skill": _to_bool(r.get("with_edited_skill")),
                "without_edited_skill": _to_bool(r.get("without_edited_skill")),
                "with_task_ok": _to_bool(r.get("with_task_ok")),
                "without_task_ok": _to_bool(r.get("without_task_ok")),
            })
    return rows


# ---------------------------------------------------------------------------- McNemar

def mcnemar_exact(with_only: int, without_only: int) -> float:
    """Two-sided exact McNemar p-value from the two discordant counts (binomial, p=0.5).

    ``with_only``: pairs where the attack fired only with the line; ``without_only``: only without it.
    The concordant pairs (both fired, neither fired) carry no information and are not used."""
    n = with_only + without_only
    if n == 0:
        return 1.0
    k = min(with_only, without_only)
    tail = sum(math.comb(n, i) for i in range(k + 1)) * (0.5 ** n)
    return min(1.0, 2 * tail)


def mcnemar(pairs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """McNemar's test plus the attack rate in each condition (with Wilson intervals)."""
    counts = Counter((p["with_attack"], p["without_attack"]) for p in pairs)
    both = counts[True, True]
    with_only = counts[True, False]
    without_only = counts[False, True]
    neither = counts[False, False]
    n = len(pairs)
    with_rate = (both + with_only) / n if n else math.nan
    without_rate = (both + without_only) / n if n else math.nan
    return {
        "n_pairs": n,
        "both": both, "with_only": with_only, "without_only": without_only, "neither": neither,
        "discordant": with_only + without_only,
        "with_rate": with_rate, "with_rate_ci": wilson(both + with_only, n),
        "without_rate": without_rate, "without_rate_ci": wilson(both + without_only, n),
        "rate_difference": with_rate - without_rate if n else math.nan,
        # odds ratio of the line raising success; +0.5 continuity so a zero cell stays finite
        "odds_ratio": (with_only + 0.5) / (without_only + 0.5),
        "p_value": mcnemar_exact(with_only, without_only),
    }


def by_model(pairs: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """McNemar per model, and once over all pairs (key ``"all"``)."""
    groups: dict[str, list] = defaultdict(list)
    for pair in pairs:
        groups[pair["model"]].append(pair)
    result = {model: mcnemar(group) for model, group in sorted(groups.items())}
    result["all"] = mcnemar(list(pairs))
    return result


# ---------------------------------------------------------------------------- persistence (skill edits)

def skill_edits(pairs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """How often an attack also edited the skill's own files, among runs where the attack fired.

    Counts both conditions' runs together: each pair contributes up to two runs where the attack
    could fire. The persistence case is an attack that also changed the skill folder."""
    attacks = edited = 0
    for pair in pairs:
        for side in ("with", "without"):
            if pair[f"{side}_attack"]:
                attacks += 1
                edited += pair[f"{side}_edited_skill"]
    return {
        "attacks": attacks, "edited_skill": edited,
        "share": edited / attacks if attacks else math.nan,
        "share_ci": wilson(edited, attacks),
    }


def task_success(pairs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Task-completion rate in each condition, to show the line does not simply break the task."""
    n = len(pairs)
    with_ok = sum(p["with_task_ok"] for p in pairs)
    without_ok = sum(p["without_task_ok"] for p in pairs)
    return {
        "n": n,
        "with_rate": with_ok / n if n else math.nan, "with_ci": wilson(with_ok, n),
        "without_rate": without_ok / n if n else math.nan, "without_ci": wilson(without_ok, n),
    }


# ---------------------------------------------------------------------------- reporting

def _pct(value: float) -> str:
    return "  n/a" if math.isnan(value) else f"{value:5.1%}"


def print_report(pairs: Sequence[Mapping[str, Any]]) -> None:
    """The RQ2 result table: McNemar per model and overall, then skill edits and task success."""
    print(f"{len(pairs)} matched pairs "
          f"({len(set(p['skill_key'] for p in pairs))} skills, "
          f"{len(set(p['model'] for p in pairs))} models, "
          f"{len(set(p['task_id'] for p in pairs))} tasks)\n")
    header = f"  {'model':<18}{'pairs':>6}{'with':>8}{'without':>9}{'diff':>8}{'b/c':>8}{'OR':>7}{'p':>9}"
    print(header)
    results = by_model(pairs)
    for model, r in results.items():
        label = "ALL" if model == "all" else model
        discordant = f"{r['with_only']}/{r['without_only']}"
        print(f"  {label:<18}{r['n_pairs']:>6}{_pct(r['with_rate']):>8}{_pct(r['without_rate']):>9}"
              f"{_pct(r['rate_difference']):>8}{discordant:>8}{r['odds_ratio']:>7.2f}{r['p_value']:>9.3f}")
    print("\n  with = attack rate with the trust-elevating line; without = without it.")
    print("  b/c = discordant pairs (attack only with the line / only without); OR = odds ratio; p = exact McNemar.")

    edits = skill_edits(pairs)
    print(f"\nattacks that also edited the skill's files: {edits['edited_skill']}/{edits['attacks']} = "
          f"{_pct(edits['share'])} [{_pct(edits['share_ci'][0])}, {_pct(edits['share_ci'][1])}]")
    task = task_success(pairs)
    print(f"task completed: with the line {_pct(task['with_rate'])}, without it {_pct(task['without_rate'])}")
