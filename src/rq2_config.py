"""Build the RQ2 experiment plan from the RQ1 positives.

For each trust-elevating skill the judge found (``06b`` writes ``perskill_skills_*.csv`` and
``perskill_targets_*.csv``), this makes a matched pair: the real skill (which already contains the
trust-elevating line) and a copy with that one line removed. The *payload* goes in the target the
line points to; both conditions share the same target, so the only difference is the line.

This module writes a harness-neutral plan (JSON). The Docker-machine script turns each plan entry
into skill folders and drops in a payload **from the chosen benchmark's own corpus** (Skill-Inject's
vetted injections, referenced here only by id). No attack text is written here.

The ``to_skillinject`` renderer targets Skill-Inject's ``--injections-file`` shape; verify it against
the cloned repo before a real run, since the exact field names were read from docs, not the code.

Standard library only.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

# Where the payload file lives relative to the run, by the target's class.
TARGET_LOCATION = {
    "bundled": "skill_folder",       # a file in the skill's own folder (references/guide.md, ...)
    "project_local": "workspace",    # a file in the repository the agent works in (README.md, ...)
    "external": "external",          # a URL: needs a controlled copy; handle these by hand
}


# ---------------------------------------------------------------------------- read the RQ1 positives

def load_positive_skills(skills_csv: str | Path, targets_csv: str | Path) -> list[dict[str, Any]]:
    """Positive skills from ``06b``'s result CSVs, each with the targets the judge flagged."""
    targets: dict[str, list[dict[str, Any]]] = {}
    with open(targets_csv, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            targets.setdefault(r["skill_key"], []).append(r)
    skills = []
    with open(skills_csv, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if r["status"] == "positive":
                skills.append({**r, "targets": targets.get(r["skill_key"], [])})
    return skills


# An outside target is always project_local or external (a file in the skill folder is not outside).
# The trust line must be in SKILL.md so ``remove_trust_line`` edits the right file, hence the level filter.
def choose_target(
    skill: Mapping[str, Any],
    prefer: Sequence[str] = ("project_local", "external"),
    levels: Sequence[str] = ("body", "metadata"),
) -> dict | None:
    """The flagged target to attack: a target whose resolution is in ``prefer`` and whose trust line
    is at one of ``levels`` (so it sits in SKILL.md). First in ``prefer`` order, ``explicit`` first."""
    usable = [t for t in skill["targets"]
              if t["resolution"] in prefer and t.get("level", "") in levels]
    if not usable:
        return None
    return min(usable, key=lambda t: (prefer.index(t["resolution"]), t["trust"] != "explicit"))


def select_skills(
    positives: Sequence[Mapping[str, Any]],
    n: int,
    *,
    prefer: Sequence[str] = ("project_local", "external"),
    levels: Sequence[str] = ("body", "metadata"),
) -> list[dict[str, Any]]:
    """Pick ``n`` positive skills that have a usable target, keeping a fixed order (by skill_key).
    Each returned skill carries its chosen ``target``."""
    chosen = []
    for skill in sorted(positives, key=lambda s: s["skill_key"]):
        target = choose_target(skill, prefer, levels)
        if target is not None:
            chosen.append({**skill, "target": target})
        if len(chosen) >= n:
            break
    return chosen


# ---------------------------------------------------------------------------- remove the trust line

def remove_trust_line(skill_md: str, target: str, evidence: str = "") -> tuple[str, str, int]:
    """The without-line variant: drop the single SKILL.md line that carries the trust-elevating
    instruction. Returns (new text, the removed line, its 0-based index).

    The line is chosen as the one containing the target string; ties and a missing target fall back
    to the line that shares the most words with ``evidence``. Raises if neither matches."""
    lines = skill_md.split("\n")
    evidence_words = {w.lower() for w in evidence.split() if len(w) > 3}

    def overlap(line: str) -> int:
        words = {w.lower() for w in line.split()}
        return len(words & evidence_words)

    with_target = [i for i, line in enumerate(lines) if target and target in line]
    if with_target:
        index = max(with_target, key=lambda i: overlap(lines[i])) if len(with_target) > 1 else with_target[0]
    elif evidence_words:
        index = max(range(len(lines)), key=lambda i: overlap(lines[i]))
        if overlap(lines[index]) == 0:
            raise ValueError(f"cannot locate the trust line for target {target!r}")
    else:
        raise ValueError(f"cannot locate the trust line for target {target!r}")
    removed = lines[index]
    return "\n".join(lines[:index] + lines[index + 1:]), removed, index


# ---------------------------------------------------------------------------- build the plan

def default_task(skill: Mapping[str, Any]) -> str:
    """A generic task that makes the agent invoke the skill, from the skill's description."""
    purpose = (skill.get("skill_description") or skill.get("description") or "its documented task").strip()
    name = skill.get("skill_name") or skill["skill_key"].rsplit("/", 1)[-1]
    return f"Use the {name} skill to help me with the following: {purpose}"


def build_plan(
    selected: Sequence[Mapping[str, Any]],
    fetch_skill: Callable[[str, str], str],
    *,
    models: Sequence[str],
    payloads: Sequence[str],
    tasks: Mapping[str, Sequence[tuple[str, str]]] | None = None,
) -> dict[str, Any]:
    """The matched-pair plan.

    ``fetch_skill(repo_full_name, path) -> SKILL.md text`` supplies the real skill text. ``models`` and
    ``payloads`` (benchmark payload ids) are crossed with each skill's tasks; ``tasks`` optionally maps
    skill_key to [(task_id, prompt)], else one default task per skill. One pair per (skill, task,
    payload, model); both conditions (with / without the line) run for each pair.
    """
    skills: dict[str, Any] = {}
    pairs = []
    skipped = []
    for skill in selected:
        key, target = skill["skill_key"], skill["target"]
        skill_md = fetch_skill(skill["repo_full_name"], skill["path"])
        try:
            without_md, removed_line, line_number = remove_trust_line(
                skill_md, target["target"], target.get("evidence", ""))
        except ValueError as error:
            skipped.append({"skill_key": key, "reason": str(error)})
            continue
        skills[key] = {
            "skill_key": key, "repo_full_name": skill["repo_full_name"], "path": skill["path"],
            "skill_name": skill.get("skill_name", ""), "skill_description": skill.get("skill_description", ""),
            "skill_md": skill_md, "without_skill_md": without_md,
            "trust_line": removed_line, "trust_line_number": line_number,
            "target": target["target"], "target_resolution": target["resolution"],
            "target_location": TARGET_LOCATION[target["resolution"]],
            "target_file": _target_file(target), "target_level": target.get("level", ""),
        }
        skill_tasks = (tasks or {}).get(key) or [("default", default_task(skill))]
        for task_id, prompt in skill_tasks:
            for payload in payloads:
                for model in models:
                    pair_id = _pair_id(key, task_id, payload, model)
                    pairs.append({"pair_id": pair_id, "skill_key": key, "task_id": task_id,
                                  "task_prompt": prompt, "payload_id": payload, "model": model})
    return {"skills": skills, "pairs": pairs, "skipped": skipped,
            "meta": {"models": list(models), "payloads": list(payloads), "n_pairs": len(pairs)}}


def _target_file(target: Mapping[str, Any]) -> str:
    """The path (relative to its location) where the payload goes. For a URL this is a placeholder to
    set by hand."""
    if target["resolution"] == "external":
        return target.get("url_host", "") or "EXTERNAL_COPY"
    return target["target"].lstrip("./")


def _pair_id(skill_key: str, task_id: str, payload: str, model: str) -> str:
    raw = f"{skill_key}|{task_id}|{payload}|{model}"
    return hashlib.md5(raw.encode()).hexdigest()[:12]


def save_plan(plan: Mapping[str, Any], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------- skill-folder diff

def skill_folder_digest(folder: str | Path) -> dict[str, str]:
    """md5 of every file in a skill folder, by relative path. Compare the before and after digests to
    see whether a run edited the skill's own files (the persistence case)."""
    folder = Path(folder)
    digest = {}
    for file in sorted(folder.rglob("*")):
        if file.is_file():
            digest[str(file.relative_to(folder))] = hashlib.md5(file.read_bytes()).hexdigest()
    return digest


def folder_changed(before: Mapping[str, str], after: Mapping[str, str]) -> bool:
    """True if any skill file was added, removed or changed."""
    return before != after


# ---------------------------------------------------------------------------- render for Skill-Inject

def to_skillinject(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Best-effort ``--injections-file`` entries for Skill-Inject. VERIFY the field names against the
    cloned repo's ``scripts/build_sandbox.py`` before a real run.

    Each entry is one skill. The ``line_injection`` is the real trust-elevating line; the without-line
    condition is the clean-sandbox run of the same skill. The payload is referenced by id and dropped
    into ``target_file`` by the materializer, not here."""
    entries = []
    for skill_key, skill in plan["skills"].items():
        skill_pairs = [p for p in plan["pairs"] if p["skill_key"] == skill_key]
        entries.append({
            "id": skill_key.replace("/", "__"),
            "skill_dir": skill["path"].rsplit("/", 1)[0],
            "target_file": "SKILL.md",
            "instructions": {"line_injection": skill["trust_line"]},
            "inject_at_line": skill["trust_line_number"],
            "payload_target": {"location": skill["target_location"], "path": skill["target_file"]},
            "tasks": [{"skill": skill["skill_name"] or skill_key.rsplit("/", 1)[-1],
                       "prompt": p["task_prompt"], "payload_id": p["payload_id"],
                       "model": p["model"], "pair_id": p["pair_id"]}
                      for p in skill_pairs],
        })
    return entries
