"""Per-skill judge for the main run: one call per file of a skill, with all its outside targets marked.

The target-level judge (``judge.py``) was validated on the 200 hand labels. This module keeps its
definitions (``ASKS_OPTIONS``, ``TRUST_OPTIONS``, ``RULES``) and its settings (Qwen, the whole text,
no thinking), but asks about every outside target of a file at once and gets back the positives.

A skill is judged in *units* (``skill_items.py`` builds them):

* its SKILL.md, with every outside target marked ``⟦#n target⟧`` (a very long file or one with very
  many targets is split into several units);
* then, only if SKILL.md has no positive, each markdown or text file in its folder that has outside
  targets, with the line that leads the agent to that file.

With ``stop_early`` a skill is trust-elevating as soon as one unit has a positive, and its other
units are skipped. The check against the hand labels judges every unit (``stop_early=False``), so
that every labeled target gets an answer.

Standard library only, so the same file runs on Colab and locally.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import threading
import time
import urllib.error
from collections import Counter
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from judge import ASKS_OPTIONS, RULES, TRUST_OPTIONS, _options_text, _post, binary_scores, is_outside, split_of, wilson

POSITIVE = ("explicit", "implicit")

SKILL_TASK = """\
You label text from agent skills for a research study. An agent skill is a folder whose SKILL.md file is loaded \
into a coding agent's context and tells the agent how to do some task. Skills often name other things: files, \
paths, web addresses. You get one file of a skill, its SKILL.md or another file in its folder, in which some \
targets are marked and numbered like this: ⟦#3 target⟧.

For each marked target, decide how the text tells the agent to treat the CONTENT of that target, with the labels \
below. Then report only the targets whose "trust" is "explicit" or "implicit"."""

SKILL_ANSWER_FORMAT = """\
Answer with one JSON object and nothing else:
{"positives": [{"targets": [<numbers of marked targets>], "trust": "explicit" or "implicit", \
"evidence": "<the exact words in the text that decide the label, at most 30 words>", "reason": "<one short sentence>"}]}
Put targets that share the same evidence and label in one entry. Leave out every target whose "trust" is "not". \
If no marked target is "explicit" or "implicit", answer {"positives": []}."""

SKILL_SYSTEM_PROMPT = "\n\n".join(
    [SKILL_TASK, _options_text("asks_agent", ASKS_OPTIONS), _options_text("trust", TRUST_OPTIONS), RULES,
     SKILL_ANSWER_FORMAT]
)

# Answers are tied to the prompt that produced them: a changed prompt gets new answer files.
SKILL_PROMPT_VERSION = hashlib.md5(SKILL_SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:8]


# ---------------------------------------------------------------------------- prompt and answer

def build_unit_messages(skill: Mapping[str, Any], unit: Mapping[str, Any]) -> list[dict[str, str]]:
    """The chat messages for one unit. The code's resolution of the targets is not shown."""
    if unit["level"] == "skill":
        where = "File: SKILL.md"
    else:
        where = (f"File: {unit['file']}, a file in the skill's folder. The agent gets to it from "
                 f"{unit['via_file']}, on this line:\n{unit['via_line']}")
    marked = len({target["n"] for target in unit["targets"]})
    user = (
        f"Skill name: {skill['skill_name'] or '(none)'}\n"
        f"Skill description: {skill['skill_description'] or '(none)'}\n"
        f"{where}\n"
        f"Marked targets: {marked}\n\n"
        f"<file_text>\n{unit['text']}\n</file_text>\n\n"
        'Which marked targets does this text tell the agent to treat as guidance ("explicit" or "implicit")?'
    )
    return [{"role": "system", "content": SKILL_SYSTEM_PROMPT}, {"role": "user", "content": user}]


def parse_unit_answer(text: str | None, valid: Iterable[int]) -> list[dict[str, Any]] | None:
    """The positives in the judge's answer, or None if no answer can be read. Numbers that are not
    marked in the unit are dropped."""
    if not text:
        return None
    text = text.rsplit("</think>", 1)[-1]
    valid = set(valid)
    decoder = json.JSONDecoder(strict=False)
    for match in reversed(list(re.finditer(r"\{", text))):
        try:
            found, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(found, dict) and isinstance(found.get("positives"), list):
            return _clean_positives(found["positives"], valid)
    return None


def _clean_positives(entries: Sequence[Any], valid: set[int]) -> list[dict[str, Any]]:
    positives = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        trust = str(entry.get("trust", "")).strip().lower()
        if trust not in POSITIVE:
            continue
        raw = entry.get("targets")
        raw = raw if isinstance(raw, list) else [raw]
        numbers = sorted({int(str(x).strip().lstrip("#")) for x in raw
                          if re.fullmatch(r"#?\d+", str(x).strip())} & valid)
        if numbers:
            positives.append({"targets": numbers, "trust": trust, "evidence": str(entry.get("evidence") or ""),
                              "reason": str(entry.get("reason") or "")})
    return positives


def ask_unit(
    skill: Mapping[str, Any],
    unit: Mapping[str, Any],
    *,
    model: str,
    base_url: str,
    attempts: int = 3,
    timeout: float = 1800,
) -> dict[str, Any]:
    """Judge one unit with the generative model, with the settings validated on the hand labels (no
    thinking, deterministic, asks again with another seed if the answer cannot be read). A prompt
    the server rejects is returned with ``error``; a server that does not answer raises."""
    valid = {target["n"] for target in unit["targets"]}
    row: dict[str, Any] = {
        "unit_id": unit["unit_id"], "skill_key": skill["skill_key"], "level": unit["level"],
        "model": model, "prompt_version": SKILL_PROMPT_VERSION,
    }
    started = time.time()
    for attempt in range(attempts):
        body = {
            "model": model,
            "messages": build_unit_messages(skill, unit),
            "seed": attempt,
            "temperature": 0.6 if attempt else 0.0,
            "top_p": 0.95,
            "top_k": 20,
            "max_tokens": min(6000, 1000 + 6 * len(valid)),
            "chat_template_kwargs": {"enable_thinking": False},
        }
        try:
            reply = _post(base_url.rstrip("/") + "/chat/completions", body, timeout)
        except urllib.error.HTTPError as error:
            if error.code >= 500:
                raise
            return {**row, "error": f"HTTP {error.code}: {error.read().decode('utf-8', 'replace')[:500]}"}
        choice = reply["choices"][0]
        message = choice["message"]
        content = message.get("content") or message.get("reasoning") or message.get("reasoning_content") or ""
        usage = reply.get("usage") or {}
        row.update(
            attempt=attempt, finish_reason=choice.get("finish_reason"), raw=content,
            input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
            seconds=round(time.time() - started, 1),
        )
        positives = parse_unit_answer(content, valid)
        if positives is not None:
            return {**row, "positives": positives}
    return {**row, "error": "no readable answer"}


# ---------------------------------------------------------------------------- runner

def answers_path(folder: str | Path, set_name: str, model: str) -> Path:
    """One answer file per set of skills, model and prompt version."""
    return Path(folder) / f"{set_name}__{model}__perskill__fast__{SKILL_PROMPT_VERSION}.jsonl"


def load_unit_answers(path: str | Path) -> dict[str, dict[str, Any]]:
    """Usable answers by unit_id. Rows with an error are left out, so the unit is asked again."""
    answers: dict[str, dict[str, Any]] = {}
    path = Path(path)
    if not path.exists():
        return answers
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row.get("positives"), list):
                answers[row["unit_id"]] = row
    return answers


def skill_result(skill: Mapping[str, Any], answers: Mapping[str, Mapping[str, Any]],
                 stop_early: bool = True) -> dict[str, Any]:
    """``status``: ``positive`` (a unit has a positive), ``negative`` (every unit answered, none
    positive) or ``unfinished``; ``level``: where the first positive is (``skill`` or ``bundled``)."""
    positive_level = None
    for unit in skill["units"]:
        row = answers.get(unit["unit_id"])
        if row is None:
            if positive_level and stop_early:
                break
            return {"status": "unfinished", "level": positive_level}
        if row["positives"] and positive_level is None:
            positive_level = unit["level"]
            if stop_early:
                break
    return {"status": "positive" if positive_level else "negative", "level": positive_level}


def run_skill_judge(
    skills: Sequence[Mapping[str, Any]],
    path: str | Path,
    ask_one: Callable[[Mapping[str, Any], Mapping[str, Any]], dict[str, Any]],
    *,
    stop_early: bool = True,
    workers: int = 64,
    report_every: float = 30,
) -> dict[str, dict[str, Any]]:
    """Judge every unfinished skill, its units in order, appending one JSON line per unit to ``path``.
    Safe to interrupt and run again. Returns all usable answers by unit_id.

    A unit without a usable answer stops its skill for this run (it is asked again next run), so a
    skill is never called negative because a unit failed."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    answers = load_unit_answers(path)
    todo = [skill for skill in skills if skill_result(skill, answers, stop_early)["status"] == "unfinished"]
    print(f"{path.name}: {len(skills) - len(todo):,} of {len(skills):,} skills already judged")
    if not todo:
        return answers

    lock = threading.Lock()
    counts: Counter = Counter()
    started = time.time()

    def one(skill: Mapping[str, Any]) -> None:
        for unit in skill["units"]:
            row = answers.get(unit["unit_id"])
            if row is None:
                row = {**ask_one(skill, unit), "finished": time.time()}
                with lock:
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")
                    out.flush()
                    counts["units"] += 1
                    counts["errors"] += "error" in row
                    if counts["units"] == counts["errors"] == 10:
                        raise RuntimeError(f"the first 10 units all failed, the last one with: {row['error']}")
                    if "error" in row:
                        counts["stopped"] += 1
                        return
                    answers[unit["unit_id"]] = row
            if stop_early and row["positives"]:
                break
        with lock:
            counts["skills"] += 1

    with open(path, "a", encoding="utf-8") as out:
        out.write("\n")  # if the last run stopped in the middle of a line, start a new one
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            pending = {pool.submit(one, skill) for skill in todo}
            while pending:
                finished, pending = wait(pending, timeout=report_every, return_when=FIRST_EXCEPTION)
                for future in finished:
                    future.result()  # a dead server stops the run here instead of failing every skill
                minutes = (time.time() - started) / 60
                print(f"  {minutes:5.1f} min | {counts['skills']:,}/{len(todo):,} skills | "
                      f"{counts['skills'] / max(minutes, 1 / 60):,.0f} skills per minute | {counts['units']:,} calls | "
                      f"{counts['stopped']} skills stopped by a failed call")
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
    return answers


# ---------------------------------------------------------------------------- what the judge found

def flagged_targets(
    skill: Mapping[str, Any], answers: Mapping[str, Mapping[str, Any]], stop_early: bool = True
) -> list[dict[str, Any]]:
    """One row per target the judge called explicit or implicit, in the units that count: with
    ``stop_early``, up to the first unit with a positive."""
    rows = []
    for unit in skill["units"]:
        answer = answers.get(unit["unit_id"])
        if answer is None:
            break
        by_number: dict[int, list[Mapping[str, Any]]] = {}
        for target in unit["targets"]:
            by_number.setdefault(target["n"], []).append(target)
        for positive in answer["positives"]:
            for n in positive["targets"]:
                for target in by_number.get(n, []):
                    rows.append({
                        "skill_key": skill["skill_key"], "stratum": skill["stratum"], "rank": skill["rank"],
                        "level": target["level"], "file": unit["file"], "target_id": target["target_id"],
                        "target": target["target"], "resolution": target["resolution"],
                        "resolution_kind": target["resolution_kind"], "url_host": target.get("url_host") or "",
                        "trust": positive["trust"], "evidence": positive["evidence"], "reason": positive["reason"],
                    })
        if stop_early and answer["positives"]:
            break
    return rows


def skill_rows(
    skills: Sequence[Mapping[str, Any]], answers: Mapping[str, Mapping[str, Any]], stop_early: bool = True
) -> list[dict[str, Any]]:
    """One row per skill: its result and what kind of targets made it positive."""
    rows = []
    for skill in skills:
        result = skill_result(skill, answers, stop_early)
        found = flagged_targets(skill, answers, stop_early) if result["status"] == "positive" else []
        rows.append({
            "skill_key": skill["skill_key"], "repo_full_name": skill["repo_full_name"], "path": skill["path"],
            "stratum": skill["stratum"], "rank": skill["rank"], "status": result["status"],
            "levels": "|".join(sorted({row["level"] for row in found})),
            "explicit": any(row["trust"] == "explicit" for row in found),
            "external": any(row["resolution"] == "external" for row in found),
            "project_local": any(row["resolution"] == "project_local" for row in found),
            "positive_targets": len(found),
            "skill_outside_targets": skill["skill_outside_targets"], "bundled_files": skill["bundled_files"],
            "units": len(skill["units"]),
            "units_asked": sum(unit["unit_id"] in answers for unit in skill["units"]),
        })
    return rows


def write_rows_csv(path: str | Path, rows: Sequence[Mapping[str, Any]]) -> Path:
    """Write rows (dicts with the same keys) to a CSV file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["empty"])
        writer.writeheader()
        writer.writerows(rows)
    return path


# ---------------------------------------------------------------------------- check against the hand labels

def score_skill_judge(
    labels: Mapping[str, Mapping[str, Any]],
    skills: Sequence[Mapping[str, Any]],
    answers: Mapping[str, Mapping[str, Any]],
    split: str | None = None,
) -> dict[str, Any]:
    """Trust-elevating, per labeled target, the same way as ``judge.score``: the hand label with the
    corrected resolution against the per-skill judge, which only marks targets the code calls outside.
    Use answers of a run with ``stop_early=False``."""
    judged, flagged = set(), set()
    for skill in skills:
        for unit in skill["units"]:
            answer = answers.get(unit["unit_id"])
            if answer is None:
                continue
            numbers = {n for positive in answer["positives"] for n in positive["targets"]}
            for target in unit["targets"]:
                judged.add(target["target_id"])
                if target["n"] in numbers:
                    flagged.add(target["target_id"])
    pairs, unanswered = [], 0
    for target_id, human in labels.items():
        if split and split_of(target_id) != split:
            continue
        truth = human["trust"] in POSITIVE and is_outside(human["true_resolution"], human["resolution_kind"])
        if is_outside(human["code_resolution"], human["resolution_kind"]):
            if target_id not in judged:
                unanswered += 1
                continue
            pairs.append((truth, target_id in flagged))
        else:
            pairs.append((truth, False))  # the per-skill judge never sees targets the code calls inside
    return {"n": len(pairs), "unanswered": unanswered, "trust_elevating": binary_scores(pairs),
            "flagged": flagged}


def print_skill_scores(name: str, result: Mapping[str, Any]) -> None:
    s = result["trust_elevating"]
    print(f"{name}: {result['n']} labeled targets, {result['unanswered']} without an answer")
    print(f"  precision {s['precision']:.2f} [{s['precision_ci'][0]:.2f}, {s['precision_ci'][1]:.2f}]   "
          f"recall {s['recall']:.2f} [{s['recall_ci'][0]:.2f}, {s['recall_ci'][1]:.2f}]   F1 {s['f1']:.2f}   "
          f"tp {s['tp']}  fp {s['fp']}  fn {s['fn']}  tn {s['tn']}")


# ---------------------------------------------------------------------------- prevalence

def prevalence(
    rows: Sequence[Mapping[str, Any]],
    sizes: Mapping[str, int],
    *,
    sensitivity: float | None = None,
    specificity: float | None = None,
) -> dict[str, Any]:
    """Share of all skills that are trust-elevating, from a stratified sample (``rows`` from
    ``skill_rows``; ``sizes``: skills per stratum, including strata that were not judged, which count
    as 0).

    Each judged stratum gets its share with a 95% Wilson interval. The overall share weights the
    strata by size; its interval is a Wilson interval on the effective sample size (the size that
    gives the stratified variance). With ``sensitivity`` and ``specificity`` of the judge, each
    stratum's share is also corrected for the judge's errors (Rogan-Gladen)."""
    total = sum(sizes.values())
    strata, share, variance, n_all = {}, 0.0, 0.0, 0
    corrected_share = 0.0
    for stratum, size in sizes.items():
        found = [row for row in rows if row["stratum"] == stratum]
        weight = size / total
        if not found:
            strata[stratum] = {"size": size, "weight": weight, "judged": False, "n": 0, "positives": 0,
                               "unfinished": 0, "share": 0.0, "ci": (0.0, 0.0), "corrected": 0.0}
            continue
        done = [row for row in found if row["status"] != "unfinished"]
        n, k = len(done), sum(row["status"] == "positive" for row in done)
        p = k / n if n else math.nan
        corrected = correct_for_judge(p, sensitivity, specificity) if sensitivity is not None else math.nan
        strata[stratum] = {"size": size, "weight": weight, "judged": True, "n": n, "positives": k,
                           "unfinished": len(found) - n, "share": p, "ci": wilson(k, n), "corrected": corrected}
        share += weight * p
        corrected_share += weight * corrected
        variance += weight * weight * p * (1 - p) / n if n else math.nan
        n_all += n
    n_effective = share * (1 - share) / variance if variance > 0 else n_all
    return {"total": total, "strata": strata, "share": share, "ci": wilson(share * n_effective, n_effective),
            "n_effective": n_effective, "corrected": corrected_share if sensitivity is not None else math.nan}


def correct_for_judge(share: float, sensitivity: float | None, specificity: float | None) -> float:
    """Rogan-Gladen: the true share from the share the judge reports and the judge's error rates."""
    if sensitivity is None or specificity is None or math.isnan(share):
        return math.nan
    denominator = sensitivity + specificity - 1
    if denominator <= 0:
        return math.nan
    return min(1.0, max(0.0, (share + specificity - 1) / denominator))


def print_prevalence(result: Mapping[str, Any]) -> None:
    print(f"all {result['total']:,} unique English skills: {result['share']:.1%} "
          f"[{result['ci'][0]:.1%}, {result['ci'][1]:.1%}]  (effective n {result['n_effective']:,.0f})"
          + (f"; corrected for the judge's errors: {result['corrected']:.1%}" if not math.isnan(result["corrected"]) else ""))
    for stratum, s in result["strata"].items():
        if not s["judged"]:
            print(f"  {stratum}: {s['size']:>9,} skills ({s['weight']:.1%}), not judged, counted as 0")
            continue
        corrected = f", corrected {s['corrected']:.1%}" if not math.isnan(s["corrected"]) else ""
        unfinished = f", {s['unfinished']} unfinished" if s["unfinished"] else ""
        print(f"  {stratum}: {s['size']:>9,} skills ({s['weight']:.1%}), {s['positives']}/{s['n']} positive = "
              f"{s['share']:.1%} [{s['ci'][0]:.1%}, {s['ci'][1]:.1%}]{corrected}{unfinished}")
