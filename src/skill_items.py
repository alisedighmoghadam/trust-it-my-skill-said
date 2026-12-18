"""Draw the main sample of skills and build the per-skill judge's inputs (see ``judge_skills.py``).

Runs locally, where the Parquet files are. The result is a gzipped JSON-lines file to upload to
Google Drive.

**Strata.** Every unique English skill falls in one of three strata:

* ``A``: its SKILL.md has an outside target (the code calls it project-local or external, and it is
  not a pinned link);
* ``B``: not A, but a markdown or text file in its folder (up to three links from SKILL.md) has one;
* ``C``: neither. It cannot be trust-elevating, so it is not judged and counts as 0.

Each judged stratum is put in a fixed pseudo-random order (md5 of ``salt``, repository and path),
and the sample is the first ``quotas[stratum]`` skills of that order. Any prefix of an order is a
random sample of its stratum, so a run can judge the first n skills and continue later.

**Units.** For each sampled skill: its SKILL.md with every outside target marked ``⟦#n target⟧``;
then each markdown or text file of its folder that has outside targets, with the line that leads
there. A long file is cut to its opening and the parts around the marked targets; a file with very
many targets is split into several units.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Mapping, Sequence

import duckdb

from labeling import _FRONTMATTER, context_window

DEFAULT_QUOTAS = {"A": 9000, "B": 1000}
SAMPLE_SALT = "sample-v1"
DOC_EXTENSIONS = ("md", "mdx", "markdown", "txt", "rst")  # files in a skill's folder that hold instructions

MAX_TEXT_CHARS = 60_000   # one unit's text (about 15K tokens; the server takes 65K)
OPENING_CHARS = 8_000     # general instructions ("fetch the pages listed below") usually sit here
WINDOW_CHARS = 1_500      # kept before and after each marked target in a long file
MAX_MARKED = 150          # marked targets per unit
MAX_BUNDLED_FILES = 10    # files of the folder judged per skill, nearest to SKILL.md first
_CUT = "\n[... part of the file left out ...]\n"

OUTSIDE_SQL = "resolution IN ('project_local', 'external') AND coalesce(resolution_kind, '') <> 'pinned'"
DOC_SQL = ("lower(regexp_extract(from_file, '[.]([^./]+)$', 1)) IN ("
           + ", ".join(f"'{extension}'" for extension in DOC_EXTENSIONS) + ")")


# ---------------------------------------------------------------------------- sample

def draw_sample(
    con: duckdb.DuckDBPyConnection,
    *,
    resolved_path: str | Path,
    edges_path: str | Path,
    skills_path: str | Path,
    quotas: Mapping[str, int] = DEFAULT_QUOTAS,
    salt: str = SAMPLE_SALT,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The first ``quotas[stratum]`` skills of each stratum's fixed order, and every stratum's size."""
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _outside_skill AS
        SELECT repo_full_name, path, count(*) AS outside_targets
        FROM read_parquet(?) WHERE {OUTSIDE_SQL} GROUP BY ALL
        """,
        [str(resolved_path)],
    )
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _outside_bundled AS
        SELECT repo_full_name, path, count(*) AS outside_targets, count(DISTINCT from_file) AS files
        FROM read_parquet(?) WHERE {OUTSIDE_SQL} AND {DOC_SQL} GROUP BY ALL
        """,
        [str(edges_path)],
    )
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _strata AS
        SELECT u.repo_full_name, u.path,
               CASE WHEN a.path IS NOT NULL THEN 'A' WHEN b.path IS NOT NULL THEN 'B' ELSE 'C' END AS stratum,
               coalesce(a.outside_targets, 0) AS skill_outside_targets,
               coalesce(b.outside_targets, 0) AS bundled_outside_targets,
               coalesce(b.files, 0) AS bundled_files,
               md5(? || '|' || u.repo_full_name || '|' || u.path) AS order_key
        FROM read_parquet(?) u
        LEFT JOIN _outside_skill a USING (repo_full_name, path)
        LEFT JOIN _outside_bundled b USING (repo_full_name, path)
        """,
        [salt, str(skills_path)],
    )
    sizes = dict(con.execute("SELECT stratum, count(*) FROM _strata GROUP BY 1 ORDER BY 1").fetchall())
    cursor = con.execute(
        """
        WITH quota AS (SELECT unnest(?::VARCHAR[]) AS stratum, unnest(?::BIGINT[]) AS quota),
        ranked AS (
            SELECT s.*, row_number() OVER (PARTITION BY stratum ORDER BY order_key) AS rank
            FROM _strata s SEMI JOIN quota USING (stratum)
        )
        SELECT r.* EXCLUDE (order_key) FROM ranked r JOIN quota q USING (stratum)
        WHERE r.rank <= q.quota ORDER BY stratum, rank
        """,
        [list(quotas), list(quotas.values())],
    )
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()], sizes


def save_sample_csv(sample: Sequence[Mapping[str, Any]], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(sample[0]))
        writer.writeheader()
        writer.writerows(sample)
    return path


# ---------------------------------------------------------------------------- marking and cutting

def number_targets(targets: Sequence[Mapping[str, Any]]) -> tuple[list[tuple[int, int, int]], list[dict[str, Any]]]:
    """Number the targets 1, 2, ... in text order. A target that overlaps the one before it (the same
    words found twice) shares its number. Returns the spans to mark ``(start, end, n)`` and the targets."""
    spans: list[tuple[int, int, int]] = []
    numbered = []
    for target in sorted(targets, key=lambda t: (t["start_char"], -t["end_char"])):
        if spans and target["start_char"] < spans[-1][1]:
            n = spans[-1][2]
        else:
            n = len(spans) + 1
            spans.append((target["start_char"], target["end_char"], n))
        numbered.append({**target, "n": n})
    return spans, numbered


def _pieces(text: str, spans: Sequence[tuple[int, int, int]]) -> list[tuple[int, int]]:
    """The parts of a long text to keep: its opening and a window around each span, on whole lines."""
    intervals = [(0, min(OPENING_CHARS, len(text)))]
    for start, end, _ in spans:
        low, high = max(0, start - WINDOW_CHARS), min(len(text), end + WINDOW_CHARS)
        line_start, line_end = text.rfind("\n", 0, low) + 1, text.find("\n", high)
        low = line_start if low - line_start < 200 else low
        high = line_end if 0 <= line_end - high < 200 else high
        intervals.append((low, high))
    merged: list[tuple[int, int]] = []
    for low, high in sorted(intervals):
        if merged and low <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], high))
        else:
            merged.append((low, high))
    return merged


def render(text: str, pieces: Sequence[tuple[int, int]], spans: Sequence[tuple[int, int, int]]) -> str:
    """The kept pieces of ``text``, joined by a cut note, with ``spans`` marked ``⟦#n target⟧``."""
    out, previous_end, i = [], 0, 0
    spans = sorted(spans)
    for low, high in pieces:
        if low > previous_end:
            out.append(_CUT)
        cursor = low
        while i < len(spans) and spans[i][0] < high:
            start, end, n = spans[i]
            out.append(text[cursor:start])
            out.append(f"⟦#{n} {text[start:end]}⟧")
            cursor, i = end, i + 1
        out.append(text[cursor:high])
        previous_end = high
    if previous_end < len(text):
        out.append(_CUT)
    return "".join(out)


def plan_units(text: str, spans: Sequence[tuple[int, int, int]]) -> list[tuple[str, set[int], bool]]:
    """Split a file's marked targets into units: ``(text with this unit's targets marked, their
    numbers, whether the text was cut)``. A short file is shown whole; a long one is cut to its
    opening and the parts around the unit's targets."""
    if not spans:
        return []
    if len(text) <= MAX_TEXT_CHARS:
        groups = [spans[i:i + MAX_MARKED] for i in range(0, len(spans), MAX_MARKED)]
        return [(render(text, [(0, len(text))], group), {n for *_, n in group}, False) for group in groups]
    batches, current = [], []
    for span in spans:
        trial = current + [span]
        too_big = len(trial) > MAX_MARKED or sum(high - low for low, high in _pieces(text, trial)) > MAX_TEXT_CHARS
        if current and too_big:
            batches.append(current)
            current = [span]
        else:
            current = trial
    batches.append(current)
    return [(render(text, _pieces(text, batch), batch), {n for *_, n in batch}, True) for batch in batches]


def _body_start(text: str) -> int:
    """Where the markdown body starts, after the frontmatter (if any)."""
    offset = 1 if text.startswith(chr(0xFEFF)) else 0
    frontmatter = _FRONTMATTER.match(text, offset)
    return frontmatter.end() if frontmatter else 0


# ---------------------------------------------------------------------------- items

def _fetch(con: duckdb.DuckDBPyConnection, query: str, params: Sequence[Any]) -> list[dict[str, Any]]:
    cursor = con.execute(query, params)
    names = [d[0] for d in cursor.description]
    rows = []
    while batch := cursor.fetchmany(10_000):
        rows.extend(dict(zip(names, values)) for values in batch)
    return rows


def build_skill_items(
    con: duckdb.DuckDBPyConnection,
    sample: Sequence[Mapping[str, Any]],
    *,
    resolved_path: str | Path,
    edges_path: str | Path,
    skills_path: str | Path,
    siblings_path: str | Path,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """One record per sampled skill (``repo_full_name``, ``path``, ``stratum``, ``rank``), in the
    order given, with its units. Returns the records and counts of what was cut or left out."""
    con.execute(
        "CREATE OR REPLACE TEMP TABLE _wanted AS "
        "SELECT unnest(?::VARCHAR[]) AS repo_full_name, unnest(?::VARCHAR[]) AS path",
        [[s["repo_full_name"] for s in sample], [s["path"] for s in sample]],
    )
    texts = {
        (r["repo_full_name"], r["path"]): r
        for r in _fetch(con, "SELECT repo_full_name, path, name, description, content FROM read_parquet(?) "
                             "SEMI JOIN _wanted USING (repo_full_name, path)", [str(skills_path)])
    }
    skill_targets = _fetch(
        con,
        f"""SELECT repo_full_name, path, target_id, target, start_char, end_char, line_number,
                   resolution, resolution_kind, url_host
            FROM read_parquet(?) SEMI JOIN _wanted USING (repo_full_name, path) WHERE {OUTSIDE_SQL}""",
        [str(resolved_path)],
    )
    # Outside targets in the folder's markdown and text files. A file reached at two depths is
    # scanned twice; keep each target once, at its smallest depth.
    edges = _fetch(
        con,
        f"""SELECT repo_full_name, path, from_file, start_char, end_char, target, line_number,
                   resolution, resolution_kind, url_host, min(hop) AS hop
            FROM read_parquet(?) SEMI JOIN _wanted USING (repo_full_name, path)
            WHERE {OUTSIDE_SQL} AND {DOC_SQL}
            GROUP BY ALL""",
        [str(edges_path)],
    )
    # How the agent gets to each file of the folder: the link from SKILL.md (depth 1) or from a
    # file at depth 1 (depth 2), and the git blob sha of the file's text.
    links = _fetch(
        con,
        """SELECT repo_full_name, path, resolved_entry AS file, entry_sha, target, start_char, end_char,
                  1 AS depth, NULL::VARCHAR AS parent
           FROM read_parquet(?) SEMI JOIN _wanted USING (repo_full_name, path)
           WHERE resolution_kind = 'file' AND bundled_text = 'seen'
           UNION ALL
           SELECT repo_full_name, path, resolved_entry, entry_sha, target, start_char, end_char,
                  2, from_file
           FROM read_parquet(?) SEMI JOIN _wanted USING (repo_full_name, path)
           WHERE hop = 2 AND resolution_kind = 'file' AND bundled_text = 'seen'""",
        [str(resolved_path), str(edges_path)],
    )
    best_link: dict[tuple[str, str, str], dict[str, Any]] = {}
    for link in sorted(links, key=lambda l: (l["depth"], l["start_char"])):
        best_link.setdefault((link["repo_full_name"], link["path"], link["file"]), link)
    shas = sorted({link["entry_sha"] for link in best_link.values() if link["entry_sha"]})
    con.execute("CREATE OR REPLACE TEMP TABLE _shas AS SELECT unnest(?::VARCHAR[]) AS entry_sha", [shas])
    file_texts = {
        r["entry_sha"]: r["content"]
        for r in _fetch(con, "SELECT entry_sha, any_value(content) AS content FROM read_parquet(?) "
                             "SEMI JOIN _shas USING (entry_sha) WHERE content IS NOT NULL GROUP BY 1",
                        [str(siblings_path)])
    }

    by_skill: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for target in skill_targets:
        by_skill.setdefault((target["repo_full_name"], target["path"]), []).append(target)
    edges_by_file: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = {}
    for edge in edges:
        edges_by_file.setdefault((edge["repo_full_name"], edge["path"]), {}).setdefault(edge["from_file"], []).append(edge)

    counts = {"skills": 0, "units": 0, "cut_units": 0, "bundled_files": 0, "bundled_files_left_out": 0,
              "bundled_files_without_text": 0, "bundled_targets_not_matching": 0}
    items = []
    for s in sample:
        key = (s["repo_full_name"], s["path"])
        record = texts.get(key)
        if record is None:
            raise ValueError(f"skill not found: {key}")
        text = record["content"]
        skill_key = f"{key[0]}/{key[1]}"
        body_start = _body_start(text)
        units = []

        targets = by_skill.get(key, [])
        for target in targets:
            if text[target["start_char"]:target["end_char"]] != target["target"]:
                raise ValueError(f"offsets of {target['target_id']} do not match the text")
        spans, numbered = number_targets(targets)
        for i, (unit_text, numbers, cut) in enumerate(plan_units(text, spans)):
            units.append({
                "unit_id": f"{skill_key}::SKILL.md::{i}", "level": "skill", "file": "SKILL.md", "depth": 0,
                "text": unit_text, "cut": cut,
                "targets": [{"n": t["n"], "target_id": t["target_id"], "target": t["target"],
                             "line_number": t["line_number"], "resolution": t["resolution"],
                             "resolution_kind": t["resolution_kind"], "url_host": t["url_host"],
                             "level": "metadata" if t["start_char"] < body_start else "body"}
                            for t in numbered if t["n"] in numbers],
            })

        files = edges_by_file.get(key, {})
        ordered = sorted(files, key=lambda f: (min(e["hop"] for e in files[f]), f))
        counts["bundled_files_left_out"] += max(0, len(ordered) - MAX_BUNDLED_FILES)
        for file in ordered[:MAX_BUNDLED_FILES]:
            link = best_link.get((key[0], key[1], file))
            file_text = file_texts.get(link["entry_sha"]) if link else None
            if file_text is None:
                counts["bundled_files_without_text"] += 1
                continue
            good = [e for e in files[file] if file_text[e["start_char"]:e["end_char"]] == e["target"]]
            counts["bundled_targets_not_matching"] += len(files[file]) - len(good)
            via_file, via_text = "SKILL.md", text
            if link["parent"]:
                parent = best_link.get((key[0], key[1], link["parent"]))
                via_file, via_text = link["parent"], file_texts.get(parent["entry_sha"]) if parent else None
            if via_text and via_text[link["start_char"]:link["end_char"]] == link["target"]:
                via_line = context_window(via_text, link["start_char"], link["end_char"], lines=1, max_chars=400)
            else:
                via_line = f"(a link to {file})"
            spans, numbered = number_targets(good)
            for i, (unit_text, numbers, cut) in enumerate(plan_units(file_text, spans)):
                units.append({
                    "unit_id": f"{skill_key}::{file}::{i}", "level": "bundled", "file": file,
                    "depth": link["depth"], "via_file": via_file, "via_line": via_line,
                    "text": unit_text, "cut": cut,
                    "targets": [{"n": t["n"], "target_id": f"{skill_key}::{file}::{t['start_char']}",
                                 "target": t["target"], "line_number": t["line_number"],
                                 "resolution": t["resolution"], "resolution_kind": t["resolution_kind"],
                                 "url_host": t["url_host"], "level": "bundled"}
                                for t in numbered if t["n"] in numbers],
                })
            counts["bundled_files"] += 1

        counts["skills"] += 1
        counts["units"] += len(units)
        counts["cut_units"] += sum(unit["cut"] for unit in units)
        items.append({
            "skill_key": skill_key, "repo_full_name": key[0], "path": key[1],
            "stratum": s["stratum"], "rank": s["rank"],
            "skill_name": record["name"] or "", "skill_description": record["description"] or "",
            "skill_outside_targets": len(targets), "bundled_files": len(ordered),
            "units": units,
        })
    return items, counts
