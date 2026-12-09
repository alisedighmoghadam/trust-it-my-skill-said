#!/usr/bin/env python3
"""Statistics and figures for the CISC 451/839 Milestone 2 report.

Reads the GitSkills export (data/parquet) and the pipeline instances written by
notebooks 01-03 (data/instances), and writes:

    reports/m2/stats.json       every number quoted in the report
    reports/m2/figures/*.pdf    the report's figures

Nothing in data/ is modified. Each step's numbers are cached in stats.json, so a rerun
only computes the steps that are missing; --fresh recomputes everything and
--figures-only redraws the figures from stats.json without touching the data.

    python scripts/m2_report_figures.py [--fresh] [--figures-only]

Memory: DuckDB is capped at DUCKDB_MEMORY (default 1500MB) and spills to
data/.duckdb_tmp, so it runs on a small machine; the full run takes a few minutes.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import time
from pathlib import Path

import duckdb
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.ticker  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PARQUET = ROOT / "data" / "parquet"
INSTANCES = ROOT / "data" / "instances"
OUT = ROOT / "reports" / "m2"
FIGURES = OUT / "figures"
STATS_PATH = OUT / "stats.json"

ARTIFACTS = PARQUET / "artifacts.parquet"  # one row per SKILL.md file found on GitHub (copies included)
REPOS = PARQUET / "repos.parquet"
SIBLINGS = PARQUET / "artifact_siblings.parquet"  # bundled files of one representative per distinct SKILL.md
LANGUAGES = PARQUET / "skill_languages.parquet"  # notebook 01
UNIQUE = INSTANCES / "02_unique_english_skills.parquet"  # notebook 02
REMOVED = INSTANCES / "02_removed_duplicates.parquet"  # notebook 02: near-copies and the copy kept instead
DEDUP_SUMMARY = INSTANCES / "02_dedup_summary.csv"
URLS = INSTANCES / "03_skill_urls.parquet"  # notebook 03
URL_WORDS = INSTANCES / "03_url_words.parquet"
TARGETS = INSTANCES / "03_redirect_targets.parquet"

# The cue definition is the one in notebook 03 ("The cues"): the top keywords before URLs
# (function words, numbers and words shorter than 3 letters left out) and the top symbol
# sequences right before URLs. A target introduced by a cue is a "redirection" (pointer).
N_CUE_KEYWORDS = 50
N_CUE_SYMBOLS = 15
STOPWORDS = {
    "the", "and", "for", "from", "with", "this", "that", "these", "those", "are", "was", "were", "has", "have",
    "had", "not", "but", "you", "your", "our", "its", "their", "his", "her", "all", "any", "can", "will", "into",
    "about", "also", "than", "then", "when", "where", "which", "what", "who", "how", "why", "here", "there",
    "may", "must", "should", "would", "could", "does", "did", "been", "being", "each", "per", "out", "off",
}

# File names counted in Fig. 3: documents and configuration, not code (keeps out Node.js, console.log, ...)
DOC_EXTENSIONS = ("md", "mdc", "json", "yaml", "yml", "toml", "txt")
AGENT_FILES = {"skill.md", "claude.md", "agents.md", "agent.md", "gemini.md", "copilot-instructions.md",
               ".cursorrules", "claude.local.md", "rules.md", "soul.md", "memory.md"}
PROJECT_DOCS = {"readme.md", "contributing.md", "changelog.md", "architecture.md", "design.md", "todo.md",
                "plan.md", "spec.md", "roadmap.md", "progress.md", "tasks.md", "requirements.md"}

SKILL_KEY = "hash(repo_full_name || chr(10) || path)"  # one 64-bit key per skill (repo + path)

log = logging.getLogger("m2")


# --------------------------------------------------------------------------- helpers

def connect() -> duckdb.DuckDBPyConnection:
    tmp = ROOT / "data" / ".duckdb_tmp"
    tmp.mkdir(exist_ok=True)
    con = duckdb.connect()
    con.execute(f"SET memory_limit = '{os.environ.get('DUCKDB_MEMORY', '1500MB')}'")
    con.execute(f"SET threads = {int(os.environ.get('DUCKDB_THREADS', '3'))}")
    con.execute(f"SET temp_directory = '{tmp}'")
    con.execute("SET preserve_insertion_order = false")
    return con


def pq(path: Path) -> str:
    return f"read_parquet('{path}')"


def sql_list(values) -> str:
    return "[" + ", ".join("'" + v.replace("'", "''") + "'" for v in values) + "]::VARCHAR[]"


def rows(con, query: str) -> list[dict]:
    cur = con.execute(query)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def one(con, query: str) -> dict:
    return rows(con, query)[0]


def load_stats() -> dict:
    if STATS_PATH.exists():
        return json.loads(STATS_PATH.read_text())
    return {}


def save_stats(stats: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with open(STATS_PATH, "w") as f:  # written in place (no rename), so it also works on mounts without delete
        json.dump(stats, f, indent=2, default=str)


class StopAfter(Exception):
    """Raised after the step named by --stop-after."""


STOP_AFTER: str | None = None


def step(stats: dict, name: str, fresh: bool):
    """Decorator-like helper: run fn() unless its result is cached in stats."""
    def run(fn):
        if name in stats and not fresh:
            log.info("%s: cached", name)
        else:
            started = time.perf_counter()
            stats[name] = fn()
            save_stats(stats)
            log.info("%s: done in %.0fs", name, time.perf_counter() - started)
        if name == STOP_AFTER:
            raise StopAfter(name)
    return run


# --------------------------------------------------------------------------- statistics

def compute(stats: dict, fresh: bool, stop_after: str | None = None) -> None:
    global STOP_AFTER
    STOP_AFTER = stop_after
    con = connect()

    @step(stats, "dataset", fresh)
    def _():
        d = one(con, f"""
            SELECT count(*)                                                     AS skill_files,
                   count(DISTINCT file_sha)                                     AS distinct_files,
                   count(*) FILTER (WHERE dedup_primary = 1)                    AS primaries,
                   count(*) FILTER (WHERE dedup_primary = 1 AND content_fetched = 1) AS primaries_with_text,
                   count(DISTINCT repo_full_name)                               AS repos_with_skills
            FROM {pq(ARTIFACTS)}
        """)
        d["repos_table"] = one(con, f"SELECT count(*) AS n FROM {pq(REPOS)}")["n"]
        d["copy_share_pct"] = round(100 * (1 - d["distinct_files"] / d["skill_files"]), 2)
        return d

    @step(stats, "copies", fresh)
    def _():
        con.execute(f"""
            CREATE OR REPLACE TEMP TABLE copies AS
            SELECT file_sha, count(*) AS copies, count(DISTINCT repo_full_name) AS repos
            FROM {pq(ARTIFACTS)} WHERE file_sha IS NOT NULL GROUP BY file_sha
        """)
        dist = rows(con, "SELECT copies, count(*) AS files FROM copies GROUP BY copies ORDER BY copies")
        total = sum(r["files"] for r in dist)
        ccdf, remaining = [], total
        for r in dist:  # share of distinct files with at least k copies
            ccdf.append([r["copies"], remaining / total])
            remaining -= r["files"]
        summary = one(con, """
            SELECT count(*) AS distinct_files,
                   count(*) FILTER (WHERE copies >= 2)  AS with_copies,
                   count(*) FILTER (WHERE copies >= 10) AS with_10_copies,
                   max(copies)                          AS max_copies,
                   quantile_cont(copies, 0.99)          AS p99_copies
            FROM copies
        """)
        top = rows(con, f"""
            SELECT c.copies, c.repos, any_value(a.name) AS name
            FROM copies c JOIN (SELECT file_sha, name FROM {pq(ARTIFACTS)} WHERE dedup_primary = 1) a USING (file_sha)
            GROUP BY c.file_sha, c.copies, c.repos ORDER BY c.copies DESC LIMIT 10
        """)
        return {**summary, "ccdf": ccdf, "top": top}

    @step(stats, "languages", fresh)
    def _():
        d = one(con, f"""
            SELECT count(*)                                AS checked,
                   count(*) FILTER (WHERE kept)            AS english,
                   count(*) FILTER (WHERE language IS NULL) AS unknown,
                   count(DISTINCT language)                AS languages
            FROM {pq(LANGUAGES)}
        """)
        d["top"] = rows(con, f"""
            SELECT coalesce(language_name, 'unknown') AS language, count(*) AS skills
            FROM {pq(LANGUAGES)} GROUP BY 1 ORDER BY skills DESC LIMIT 8
        """)
        return d

    @step(stats, "dedup", fresh)
    def _():
        with open(DEDUP_SUMMARY, newline="") as f:
            return {r["method"]: r for r in csv.DictReader(f)}

    @step(stats, "unique_skills", fresh)
    def _():
        return one(con, f"""
            SELECT count(*)                                              AS skills,
                   count(DISTINCT repo_full_name)                        AS repos,
                   count(*) FILTER (WHERE frontmatter_valid = 1)         AS valid_frontmatter,
                   count(*) FILTER (WHERE composition_fetched = 1)       AS with_listing,
                   count(*) FILTER (WHERE sibling_count > 0)             AS with_bundled_files,
                   count(*) FILTER (WHERE has_references = 1)            AS with_references,
                   count(*) FILTER (WHERE has_scripts = 1)               AS with_scripts,
                   count(*) FILTER (WHERE composition_truncated = 1)     AS listing_truncated,
                   median(sibling_count) FILTER (WHERE sibling_count > 0) AS median_bundled_files,
                   median(body_chars)                                    AS median_body_chars,
                   median(prose_letters)                                 AS median_prose_letters
            FROM {pq(UNIQUE)}
        """)

    @step(stats, "bundled_files", fresh)
    def _():
        d = one(con, f"""
            SELECT count(*)                                      AS entries,
                   count(*) FILTER (WHERE entry_type = 'file')   AS files,
                   count(*) FILTER (WHERE content_fetched = 1)   AS with_text,
                   count(DISTINCT {SKILL_KEY.replace('path', 'artifact_path')}) AS skills
            FROM {pq(SIBLINGS)}
        """)
        d["skipped"] = rows(con, f"""
            SELECT coalesce(skipped_reason, '(text stored or folder)') AS reason, count(*) AS entries
            FROM {pq(SIBLINGS)} GROUP BY 1 ORDER BY entries DESC
        """)
        return d

    @step(stats, "urls", fresh)
    def _():
        d = one(con, f"""
            SELECT count(*)                         AS urls,
                   count(DISTINCT {SKILL_KEY})      AS skills_with_urls,
                   count(DISTINCT domain)           AS domains
            FROM {pq(URLS)}
        """)
        d["top_domains"] = rows(con, f"""
            SELECT domain, count(DISTINCT {SKILL_KEY}) AS skills, count(*) AS urls
            FROM {pq(URLS)} GROUP BY domain ORDER BY skills DESC LIMIT 20
        """)
        d["placeholder_or_local"] = one(con, f"""
            SELECT count(*) AS urls, count(DISTINCT {SKILL_KEY}) AS skills
            FROM {pq(URLS)}
            WHERE domain IN ('localhost', '127.0.0.1', '0.0.0.0')
               OR regexp_matches(domain, '(^|\\.)example\\.(com|org|net)$')
               OR regexp_matches(domain, '^your[-.]?(domain|app|site|company|server|host)')
        """)
        return d

    @step(stats, "cues", fresh)
    def _():
        ranked = con.execute(f"""
            SELECT word FROM (SELECT unnest(keywords) AS word FROM {pq(URL_WORDS)})
            GROUP BY word ORDER BY count(*) DESC, word LIMIT 1000
        """).fetchall()
        keywords = [w for (w,) in ranked if len(w) >= 3 and not w.isdigit() and w not in STOPWORDS][:N_CUE_KEYWORDS]
        symbols = [s for (s,) in con.execute(f"""
            SELECT last_word_symbols FROM {pq(URL_WORDS)} WHERE last_word_symbols <> ''
            GROUP BY last_word_symbols ORDER BY count(*) DESC, last_word_symbols LIMIT {N_CUE_SYMBOLS}
        """).fetchall()]
        return {"keywords": keywords, "symbols": symbols}

    # The targets are scanned once per step (no 29M-row table in memory); each step is cached
    # on its own so that a small machine can run them one at a time.
    def targets_sql() -> str:
        kw, sym = sql_list(stats["cues"]["keywords"]), sql_list(stats["cues"]["symbols"])
        return f"""(
            SELECT target_type,
                   {SKILL_KEY} AS skill,
                   coalesce(list_has_any(keywords, {kw}), false)
                     OR coalesce(list_contains({sym}, last_word_symbols), false) AS cued,
                   CASE WHEN target_type = 'file' AND lower(extension) IN {DOC_EXTENSIONS}
                        THEN regexp_extract(target, '[^/]+$') END AS doc_name
            FROM {pq(TARGETS)}
        )"""

    @step(stats, "pointers", fresh)
    def _():
        return one(con, f"""
            SELECT count(*)                                   AS targets,
                   count(*) FILTER (WHERE cued)               AS pointers,
                   count(DISTINCT skill)                      AS skills_with_targets,
                   count(DISTINCT skill) FILTER (WHERE cued)  AS skills_with_pointers
            FROM {targets_sql()}
        """)

    @step(stats, "pointers_by_type", fresh)
    def _():
        return rows(con, f"""
            SELECT target_type,
                   count(*)                                   AS targets,
                   count(*) FILTER (WHERE cued)               AS pointers,
                   count(DISTINCT skill) FILTER (WHERE cued)  AS skills_with_pointers
            FROM {targets_sql()} GROUP BY target_type ORDER BY pointers DESC
        """)

    @step(stats, "doc_files", fresh)
    def _():
        return rows(con, f"""
            SELECT doc_name AS file_name,
                   count(*)               AS pointers,
                   count(DISTINCT skill)  AS skills
            FROM {targets_sql()} WHERE doc_name IS NOT NULL AND cued
            GROUP BY doc_name ORDER BY skills DESC LIMIT 40
        """)

    @step(stats, "github_links", fresh)
    def _():
        create_github_links(con)
        d = {}
        d["by_kind"] = rows(con, """
            SELECT link_kind, coalesce(ref_class, '-') AS ref_class,
                   count(*) AS urls, count(DISTINCT skill) AS skills
            FROM gh GROUP BY ALL ORDER BY urls DESC
        """)
        return d

    @step(stats, "mutable_sources", fresh)
    def _():
        create_github_links(con)
        if "copies" not in {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}:
            con.execute(f"""
                CREATE TEMP TABLE copies AS
                SELECT file_sha, count(*) AS copies, count(DISTINCT repo_full_name) AS repos
                FROM {pq(ARTIFACTS)} WHERE file_sha IS NOT NULL GROUP BY file_sha
            """)
        # every SKILL.md file behind a unique English skill: its own file_sha and those of the
        # near-copies removed in notebook 02 (each file_sha then counts all its exact copies)
        con.execute(f"""
            CREATE OR REPLACE TEMP TABLE skill_shas AS
            SELECT DISTINCT skill, file_sha FROM (
                SELECT {SKILL_KEY} AS skill, file_sha FROM {pq(UNIQUE)}
                UNION ALL
                SELECT hash(kept_repo_full_name || chr(10) || kept_path) AS skill, file_sha FROM {pq(REMOVED)}
            ) WHERE file_sha IS NOT NULL
        """)
        # files on a branch (raw.githubusercontent.com or github.com/.../blob/<branch>/...): their
        # content changes whenever someone pushes to that branch
        con.execute("""
            CREATE OR REPLACE TEMP TABLE mutable AS
            SELECT DISTINCT url, skill FROM gh WHERE link_kind IN ('raw_file', 'blob_file') AND ref_class = 'branch'
        """)
        con.execute("""
            CREATE OR REPLACE TEMP TABLE mutable_files AS
            SELECT DISTINCT m.url, s.file_sha FROM mutable m JOIN skill_shas s USING (skill)
        """)
        d = one(con, """
            SELECT (SELECT count(DISTINCT url) FROM mutable)    AS urls,
                   (SELECT count(DISTINCT skill) FROM mutable)  AS skills,
                   count(*)                                     AS distinct_files,
                   sum(c.copies)                                AS files_with_copies
            FROM (SELECT DISTINCT file_sha FROM mutable_files) f JOIN copies c USING (file_sha)
        """)
        d["repos_with_copies"] = one(con, f"""
            SELECT count(DISTINCT a.repo_full_name) AS n
            FROM (SELECT DISTINCT file_sha FROM mutable_files) f
            JOIN (SELECT file_sha, repo_full_name FROM {pq(ARTIFACTS)}) a USING (file_sha)
        """)["n"]
        d["urls_in_2plus_skills"] = one(con, """
            SELECT count(*) AS n FROM (SELECT url FROM mutable GROUP BY url HAVING count(*) >= 2)
        """)["n"]
        reach = """
            WITH s AS (SELECT url, count(*) AS skills FROM mutable GROUP BY url),
                 f AS (SELECT f.url, sum(c.copies) AS files_with_copies
                       FROM mutable_files f JOIN copies c USING (file_sha) GROUP BY f.url)
            SELECT f.url, s.skills, f.files_with_copies FROM f JOIN s USING (url)
        """
        top = rows(con, reach + " ORDER BY f.files_with_copies DESC, f.url LIMIT 10")
        mcp = rows(con, reach + " WHERE f.url ILIKE '%modelcontextprotocol/%-sdk/%README.md%'"
                                " ORDER BY f.files_with_copies DESC LIMIT 10")
        wanted = sorted({r["url"] for r in top + mcp})
        if wanted:
            repos = dict(con.execute(f"""
                SELECT f.url, count(DISTINCT a.repo_full_name)
                FROM mutable_files f
                JOIN (SELECT file_sha, repo_full_name FROM {pq(ARTIFACTS)}) a USING (file_sha)
                WHERE f.url IN ({", ".join("'" + u.replace("'", "''") + "'" for u in wanted)})
                GROUP BY f.url
            """).fetchall())
            for r in top + mcp:
                r["repos_with_copies"] = repos.get(r["url"])
        d["top"], d["mcp_sdk_readmes"] = top, mcp
        return d

    con.close()


def create_github_links(con) -> None:
    """GitHub links in skills, with what they point at and whether their ref can move."""
    if "gh" in {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}:
        return
    con.execute(f"""
        CREATE TEMP TABLE gh AS
        WITH g AS (
            SELECT url, lower(url) AS u, {SKILL_KEY} AS skill,
                   CASE
                     WHEN domain = 'raw.githubusercontent.com'
                       THEN regexp_extract(url, '(?i)^[a-z]+://raw\\.githubusercontent\\.com/[^/]+/[^/]+/([^/?#]+)', 1)
                     ELSE regexp_extract(url, '(?i)^[a-z]+://(?:www\\.)?github\\.com/[^/]+/[^/]+/(?:blob|raw|tree)/([^/?#]+)', 1)
                   END AS ref
            FROM {pq(URLS)}
            WHERE domain IN ('github.com', 'www.github.com', 'raw.githubusercontent.com')
        )
        SELECT url, skill, ref,
               CASE
                 WHEN regexp_matches(u, '^[a-z]+://raw\\.githubusercontent\\.com/[^/]+/[^/]+/[^/]+/.+') THEN 'raw_file'
                 WHEN regexp_matches(u, '^[a-z]+://(www\\.)?github\\.com/[^/]+/[^/]+/(blob|raw)/[^/]+/.+') THEN 'blob_file'
                 WHEN regexp_matches(u, '^[a-z]+://(www\\.)?github\\.com/[^/]+/[^/]+/tree/') THEN 'folder'
                 WHEN regexp_matches(u, '^[a-z]+://(www\\.)?github\\.com/[^/]+/[^/]+/(issues|pull|discussions|wiki)') THEN 'issue_pr_wiki'
                 WHEN regexp_matches(u, '^[a-z]+://(www\\.)?github\\.com/[^/]+/[^/?#]+/?([?#].*)?$') THEN 'repo_page'
                 ELSE 'other'
               END AS link_kind,
               CASE
                 WHEN ref IS NULL OR ref = '' THEN NULL
                 WHEN regexp_matches(u, '/refs/tags/') THEN 'tag'
                 WHEN regexp_full_match(lower(ref), '[0-9a-f]{{40}}') THEN 'commit'
                 WHEN regexp_full_match(lower(ref), '[0-9a-f]{{7,39}}') AND regexp_matches(ref, '[0-9]') THEN 'commit'
                 WHEN regexp_full_match(lower(ref), 'v?[0-9]+(\\.[0-9]+)+([-+][0-9a-z.]+)?') THEN 'tag'
                 ELSE 'branch'
               END AS ref_class
        FROM g
    """)


# --------------------------------------------------------------------------- figures

BLUE, ORANGE, AQUA = "#2a78d6", "#eb6834", "#1baf7a"  # validated categorical slots 1-3 (dataviz reference)
INK, INK2, GRID = "#0b0b0b", "#52514e", "#e4e3df"
COLUMN_WIDTH = 3.45  # inches: one column of the IEEEtran compsoc journal layout


def style() -> None:
    plt.rcParams.update({
        "font.family": "DejaVu Sans", "font.size": 7.2, "axes.labelsize": 7.2,
        "xtick.labelsize": 6.8, "ytick.labelsize": 6.8, "legend.fontsize": 6.8,
        "axes.edgecolor": INK2, "axes.labelcolor": INK, "text.color": INK,
        "xtick.color": INK2, "ytick.color": INK2, "axes.linewidth": 0.6,
        "xtick.major.width": 0.6, "ytick.major.width": 0.6,
        "axes.spines.top": False, "axes.spines.right": False,
        "pdf.fonttype": 42, "savefig.bbox": "tight", "savefig.pad_inches": 0.02,
    })


def hbar(ax, labels, values, colors, fmt):
    y = range(len(labels))[::-1]
    ax.barh(list(y), values, color=colors, height=0.68, edgecolor="white", linewidth=0.8)
    ax.set_yticks(list(y))
    ax.set_yticklabels(labels)
    ax.tick_params(axis="y", length=0)
    ax.grid(axis="x", color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.spines["left"].set_visible(False)
    top = max(values)
    for yi, v in zip(y, values):
        ax.text(v + top * 0.012, yi, fmt(v), va="center", ha="left", fontsize=6.6, color=INK2)
    ax.set_xlim(0, top * 1.16)


def fig_copies(stats: dict) -> None:
    c = stats["copies"]
    ks = [k for k, _ in c["ccdf"]]
    share = [s for _, s in c["ccdf"]]
    fig, ax = plt.subplots(figsize=(COLUMN_WIDTH, 1.55))
    ax.step(ks, share, where="post", color=BLUE, linewidth=1.6)
    ax.set_xscale("log")
    ax.set_yscale("log")
    ax.set_xlabel("Exact copies of the same SKILL.md file on GitHub ($k$)")
    ax.set_ylabel("Distinct files with\n$\\geq k$ copies")
    ax.grid(True, which="major", color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{100 * v:g}%"))
    top = c["top"][0]
    ax.annotate(f"most copied: {top['name'] or 'unnamed'}\n({top['copies']:,} copies)",
                xy=(top["copies"], share[-1]), xytext=(0.60, 0.80), textcoords="axes fraction",
                fontsize=6.6, color=INK2, arrowprops={"arrowstyle": "-", "color": INK2, "linewidth": 0.6})
    fig.savefig(FIGURES / "copies_ccdf.pdf")
    plt.close(fig)


def fig_domains(stats: dict, n: int = 10) -> None:
    total = stats["unique_skills"]["skills"]
    top = stats["urls"]["top_domains"][:n]
    placeholder = lambda d: d in ("localhost", "127.0.0.1", "0.0.0.0") or d.endswith(("example.com", "example.org", "example.net"))
    colors = [ORANGE if placeholder(r["domain"]) else BLUE for r in top]
    fig, ax = plt.subplots(figsize=(COLUMN_WIDTH, 1.7))
    hbar(ax, [r["domain"] for r in top], [100 * r["skills"] / total for r in top], colors, lambda v: f"{v:.1f}%")
    ax.set_xlabel("Skills linking to the host (% of unique English skills)")
    ax.legend(handles=[Patch(color=BLUE, label="real host"), Patch(color=ORANGE, label="placeholder or local address")],
              loc="lower right", frameon=False, handlelength=1.0)
    fig.savefig(FIGURES / "top_domains.pdf")
    plt.close(fig)


def fig_files(stats: dict, n: int = 10) -> None:
    docs = stats["doc_files"][:n]

    def kind(name: str) -> str:
        low = name.lower()
        if low in AGENT_FILES:
            return "agent"
        if low in PROJECT_DOCS:
            return "project"
        return "other"

    color = {"agent": ORANGE, "project": AQUA, "other": BLUE}
    fig, ax = plt.subplots(figsize=(COLUMN_WIDTH, 1.7))
    hbar(ax, [r["file_name"] for r in docs], [r["skills"] / 1000 for r in docs],
         [color[kind(r["file_name"])] for r in docs], lambda v: f"{v:.1f}k")
    ax.set_xlabel("Skills pointing to a file of that name (thousands)")
    ax.legend(handles=[Patch(color=ORANGE, label="agent instruction file"),
                       Patch(color=AQUA, label="project document"),
                       Patch(color=BLUE, label="other document or config")],
              loc="lower right", frameon=False, handlelength=1.0)
    fig.savefig(FIGURES / "top_files.pdf")
    plt.close(fig)


def draw(stats: dict) -> None:
    FIGURES.mkdir(parents=True, exist_ok=True)
    style()
    fig_copies(stats)
    fig_domains(stats)
    fig_files(stats)
    log.info("figures written to %s", FIGURES.relative_to(ROOT))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fresh", action="store_true", help="recompute every step")
    parser.add_argument("--figures-only", action="store_true", help="redraw figures from stats.json")
    parser.add_argument("--stop-after", metavar="STEP", help="stop after this step (to run long steps one at a time)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("fontTools").setLevel(logging.WARNING)  # quiet font subsetting when saving PDFs
    stats = load_stats()
    if not args.figures_only:
        try:
            compute(stats, fresh=args.fresh, stop_after=args.stop_after)
        except StopAfter:
            log.info("stopped after %s", args.stop_after)
            return
    draw(stats)


if __name__ == "__main__":
    main()
