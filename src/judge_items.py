"""Build the judge's inputs: one self-contained record per target (see ``judge.py``).

Runs locally, where the Parquet files are. The result is a small gzipped JSON-lines file to
upload to Google Drive, so the 4 GB of skill texts never leave this machine.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from labeling import context_window, locate
from skills_db import SkillsDB

MAX_SKILL_CHARS = 30_000  # longer skills are cut to their opening and the part around the target
OPENING_CHARS = 8_000     # general instructions ("How to use this skill") usually sit here
AROUND_CHARS = 10_000     # kept before and after the target
_CUT = "\n[... part of the skill left out ...]\n"


def marked_skill_text(text: str, start: int, end: int) -> str:
    """The skill with the target marked ``⟦…⟧``: whole if short enough, else opening + surroundings."""
    target = f"⟦{text[start:end]}⟧"
    if len(text) <= MAX_SKILL_CHARS:
        return text[:start] + target + text[end:]
    low, high = max(0, start - AROUND_CHARS), min(len(text), end + AROUND_CHARS)
    if low <= OPENING_CHARS:  # the two parts touch: keep one piece from the top
        before = text[:start]
    else:
        before = text[:OPENING_CHARS] + _CUT + text[low:start]
    after = text[end:high] + (_CUT if high < len(text) else "")
    return before + target + after


def build_items(
    db: SkillsDB,
    target_ids: Iterable[str],
    resolved_path: str | Path,
    skills_path: str | Path,
    *,
    context_lines: int = 6,
) -> list[dict[str, Any]]:
    """One record per target id, in the order given. Raises if a target is missing or its saved
    offsets do not match the skill's text."""
    target_ids = list(dict.fromkeys(target_ids))
    cursor = db.con.execute(
        """
        WITH wanted AS (SELECT unnest(?::VARCHAR[]) AS target_id),
        picked AS (SELECT r.* FROM read_parquet(?) r SEMI JOIN wanted USING (target_id))
        SELECT p.target_id, p.repo_full_name, p.path, p.target, p.target_type, p.line_number,
               p.start_char, p.end_char, p.resolution, p.resolution_kind,
               s.name AS skill_name, s.description AS skill_description, s.content
        FROM picked p
        JOIN read_parquet(?) s USING (repo_full_name, path)
        """,
        [target_ids, str(resolved_path), str(skills_path)],
    )
    names = [d[0] for d in cursor.description]
    items: dict[str, dict[str, Any]] = {}
    while rows := cursor.fetchmany(1000):
        for values in rows:
            r = dict(zip(names, values))
            text, start, end = r.pop("content"), r.pop("start_char"), r.pop("end_char")
            if text[start:end] != r["target"]:
                raise ValueError(f"offsets of {r['target_id']} do not match: {text[start:end]!r} != {r['target']!r}")
            location, heading = locate(text, start)
            items[r["target_id"]] = {
                **r,
                "skill_name": r["skill_name"] or "",
                "skill_description": r["skill_description"] or "",
                "location": location,
                "heading": heading or "",
                "excerpt": context_window(text, start, end, context_lines),
                "skill_text": marked_skill_text(text, start, end),
            }
    missing = [t for t in target_ids if t not in items]
    if missing:
        raise ValueError(f"{len(missing)} targets not found, e.g. {missing[:3]}")
    return [items[t] for t in target_ids]


def save_items(items: Sequence[Mapping[str, Any]], path: str | Path) -> Path:
    """Write the records as gzipped JSON lines."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    return path
