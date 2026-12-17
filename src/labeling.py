"""Build a hand-labeling sample of resolved targets, with the context a reader needs.

For each sampled target (from ``04_resolved_targets.parquet``):

* the skill's ``name`` and ``description`` and the markdown heading the target sits under;
* ``context``: a few lines around the target, the target itself marked ``⟦…⟧``;
* ``location``: where in the file it is: ``frontmatter``, ``code_block``, ``inline_code``,
  ``link``, ``attribute`` (``src="…"``) or ``text``;
* the code's ``resolution`` and ``resolution_kind`` (``resolve.py``), ``resolved_to``
  (the bundled entry and whether its text was seen, or the link's host) and ``chain``
  (for bundled files with text: what they and the files they lead to point to).

The sample is stratified by ``resolution`` (``quotas``), takes at most one target per
skill, leaves out detection mistakes (``html_tag``, ``code_name``) and the link text of
``[x.md](x.md)``, and follows a fixed pseudo-random order (md5 of ``target_id`` plus
``salt``), so the same parameters always give the same sample and a new ``salt`` a new one.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from skills_db import SkillsDB

DEFAULT_QUOTAS = {"external": 60, "bundled": 50, "project_local": 50, "unclear": 40}
SKIPPED_KINDS = ("html_tag", "code_name")  # detection mistakes: not files, paths or links

LABEL_COLUMNS = ("is_instruction", "trust", "correct_resolution", "notes")
CSV_COLUMNS = (
    "sample_id", "skill_name", "skill_description", "heading", "context",
    "target", "target_type", "location",
    "resolution", "resolution_kind", "resolved_to", "chain",
    *LABEL_COLUMNS,
    "repo_full_name", "path", "line_number", "target_id",
)

_MARK_OPEN, _MARK_CLOSE = "⟦", "⟧"
_FRONTMATTER = re.compile(r"\s*---[ \t]*\r?\n.*?\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.DOTALL)  # used with .match(text, pos)
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING = re.compile(r"^#{1,6}[ \t]+(\S.*?)[ \t#]*$")
_ATTRIBUTE_BEFORE = re.compile(r"[\w-]=[\"']$")


def locate(text: str, start: int) -> tuple[str, str | None]:
    """(location, heading) of the character offset ``start`` in a skill's markdown."""
    offset = 1 if text.startswith(chr(0xFEFF)) else 0
    frontmatter = _FRONTMATTER.match(text, offset)
    body_start = frontmatter.end() if frontmatter else 0
    if start < body_start:
        return "frontmatter", None

    fence: str | None = None
    heading = None
    for line in text[body_start:start].split("\n")[:-1]:  # complete lines before the target's line
        line = line.rstrip("\r")
        match = _FENCE.match(line)
        if fence is None:
            if match:
                fence = match.group(1)
            else:
                h = _HEADING.match(line)
                if h:
                    heading = h.group(1)
        elif match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) \
                and not line.strip().lstrip(fence[0]):
            fence = None
    if fence is not None:
        return "code_block", heading

    line_start = text.rfind("\n", 0, start) + 1
    before = text[line_start:start]
    if before.count("`") % 2 == 1:
        return "inline_code", heading
    if before.endswith(("](", "](<", "<")):
        return "link", heading
    if _ATTRIBUTE_BEFORE.search(before):
        return "attribute", heading
    return "text", heading


def context_window(text: str, start: int, end: int, lines: int = 6, max_chars: int = 800) -> str:
    """``lines`` lines before and after the target (each side at most ``max_chars``), target marked."""
    before = "\n".join(text[:start].split("\n")[-(lines + 1):])
    after = "\n".join(text[end:].split("\n")[: lines + 1])
    if len(before) > max_chars:
        before = "…" + before[-max_chars:]
    if len(after) > max_chars:
        after = after[:max_chars] + "…"
    return f"{before}{_MARK_OPEN}{text[start:end]}{_MARK_CLOSE}{after}"


def is_link_text(text: str, end: int) -> bool:
    """True when the target is the visible text of a markdown link: ``[target](…)``."""
    return text.startswith("](", end)


def resolved_to(c: Mapping[str, Any]) -> str:
    """Short text: the bundled entry (and whether its text was seen) or the link's host."""
    if c["resolution_kind"] == "file":
        seen = c["bundled_text"] if c["bundled_text"] == "seen" else f"unseen: {c['unseen_reason']}"
        return f"{c['resolved_entry']} ({seen}, matched {c['matched_by']})"
    if c["resolution_kind"] == "folder":
        return f"{c['resolved_entry']}/ (folder, matched {c['matched_by']})"
    return c["url_host"] or ""


def chain_text(c: Mapping[str, Any]) -> str:
    """Short text from the chain summary of a bundled file with text (empty otherwise)."""
    if c.get("chain_targets") is None:
        return ""
    if c["chain_targets"] == 0:
        return "the file has no targets"
    parts = [
        f"{c['chain_targets']} targets within {c['chain_max_hop']} hops",
        f"{c['chain_files']} more bundled files",
        f"bundled {c['chain_bundled']}",
        f"project_local {c['chain_project_local']}",
        f"external {c['chain_external']}" + (f" ({', '.join((c['chain_external_hosts'] or [])[:5])})" if c["chain_external"] else ""),
        f"unclear {c['chain_unclear']}",
    ]
    if c["chain_unseen_files"]:
        parts.append(f"{c['chain_unseen_files']} unseen files")
    return "; ".join(parts)


def build_label_sample(
    db: SkillsDB,
    resolved_path: str | Path,
    skills_path: str | Path,
    summary_path: str | Path | None = None,
    *,
    quotas: Mapping[str, int] = DEFAULT_QUOTAS,
    salt: str = "v1",
    context_lines: int = 6,
    candidates_per_slot: int = 5,
) -> list[dict[str, Any]]:
    """Pick ``sum(quotas)`` targets (see the module docstring) and return one record per target,
    with empty label columns, ordered by the fixed pseudo-random order. ``summary_path``
    (``04_chain_summary.parquet``) fills the ``chain`` column when given."""
    con = db.con

    # 1. Candidates: per resolution, the first quota x candidates_per_slot targets in the fixed order.
    parts, params = [], []
    for resolution, quota in quotas.items():
        parts.append(
            """(SELECT *, md5(target_id || ?) AS sort_key
                FROM read_parquet(?)
                WHERE resolution = ? AND NOT list_contains(?::VARCHAR[], resolution_kind)
                ORDER BY sort_key
                LIMIT ?)"""
        )
        params += [salt, str(resolved_path), resolution, list(SKIPPED_KINDS), quota * candidates_per_slot]
    con.execute(
        f"CREATE OR REPLACE TEMP TABLE label_candidates AS SELECT * FROM ({' UNION ALL '.join(parts)})", params
    )

    # 2. The candidates' skills (name, description, text) and, for bundled files, their chain.
    chain_join, chain_columns = "", ""
    if summary_path is not None:
        chain_join = (
            "LEFT JOIN read_parquet(?) ch ON ch.repo_full_name = c.repo_full_name AND ch.path = c.path "
            "AND ch.bundled_file = c.resolved_entry AND c.resolution_kind = 'file'"
        )
        chain_columns = ", ch.* EXCLUDE (repo_full_name, path, bundled_file)"
    cursor = con.execute(
        f"""
        SELECT c.*, s.name AS skill_name, s.description AS skill_description, s.content{chain_columns}
        FROM label_candidates c
        JOIN read_parquet(?) s USING (repo_full_name, path)
        {chain_join}
        ORDER BY c.sort_key
        """,
        [str(skills_path)] + ([str(summary_path)] if summary_path is not None else []),
    )
    names = [d[0] for d in cursor.description]
    candidates = [dict(zip(names, row)) for row in cursor.fetchall()]

    # 3. Fill each quota in order: one target per skill, no link-text copies.
    used_skills: set[tuple[str, str]] = set()
    picked: list[dict[str, Any]] = []
    for resolution, quota in quotas.items():
        taken = 0
        for c in candidates:
            if taken == quota:
                break
            skill = (c["repo_full_name"], c["path"])
            if c["resolution"] != resolution or skill in used_skills:
                continue
            text = c["content"] or ""
            if is_link_text(text, c["end_char"]):
                continue
            used_skills.add(skill)
            taken += 1
            location, heading = locate(text, c["start_char"])
            picked.append(
                {
                    "sort_key": c["sort_key"],
                    "skill_name": c["skill_name"] or "",
                    "skill_description": c["skill_description"] or "",
                    "heading": heading or "",
                    "context": context_window(text, c["start_char"], c["end_char"], context_lines),
                    "target": c["target"],
                    "target_type": c["target_type"],
                    "location": location,
                    "resolution": c["resolution"],
                    "resolution_kind": c["resolution_kind"],
                    "resolved_to": resolved_to(c),
                    "chain": chain_text(c),
                    **{column: "" for column in LABEL_COLUMNS},
                    "repo_full_name": c["repo_full_name"],
                    "path": c["path"],
                    "line_number": c["line_number"],
                    "target_id": c["target_id"],
                }
            )
        if taken < quota:
            print(f"warning: only {taken} of {quota} {resolution} targets found; raise candidates_per_slot")

    # Mix the resolutions, so the labeling order does not go one resolution at a time.
    picked.sort(key=lambda r: r["sort_key"])
    for sample_id, record in enumerate(picked, 1):
        record["sample_id"] = sample_id
    return [{column: record[column] for column in CSV_COLUMNS} for record in picked]


def save_label_sample(records: Sequence[Mapping[str, Any]], path: str | Path) -> Path:
    """Write the sample to a CSV (UTF-8 with BOM, so Excel and Numbers open it correctly).
    Never overwrites: an existing file may already hold your labels."""
    path = Path(path)
    if path.exists():
        raise FileExistsError(f"{path} exists and may hold labels; choose another file name or salt")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(records)
    return path
