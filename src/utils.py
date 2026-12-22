"""Project helpers: run language detection over all skills and query its saved results.

``detect_languages()`` runs once and writes one row per skill to
``data/parquet/skill_languages.parquet``; the other functions read that file,
so statistics never need detection to run again.

Filtering is staged: each stage saves an *instance* (a Parquet file under
``data/instances/``) and the next stage filters that file::

    all skills (artifacts) --language--> 01_english_skills.parquet
                           --dedup-----> 02_unique_english_skills.parquet --broad filter--> 03_....parquet

    db.save_filtered(UNIQUE_SKILLS_PATH, INSTANCES_DIR / "03_<name>.parquet", lambda r: ...)
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Iterable

import duckdb
from language import LanguageFilter
from record_files import records_query
from skills_db import DEFAULT_PARQUET_DIR, SkillsDB
from redirections import TargetRecorder
from resolve import DEFAULT_MAX_HOPS, resolve_targets, trace_chains
from urls import UrlLocator, UrlWordsRecorder

# One row per skill with content: detected language, share, confidence, kept (= selected language).
LANGUAGES_PATH = DEFAULT_PARQUET_DIR / "skill_languages.parquet"
ARTIFACTS_PATH = DEFAULT_PARQUET_DIR / "artifacts.parquet"
REPOS_PATH = DEFAULT_PARQUET_DIR / "repos.parquet"
SIBLINGS_PATH = DEFAULT_PARQUET_DIR / "artifact_siblings.parquet"

# Saved instances: the output of each filter stage, input of the next one.
INSTANCES_DIR = DEFAULT_PARQUET_DIR.parent / "instances"
ENGLISH_SKILLS_PATH = INSTANCES_DIR / "01_english_skills.parquet"
UNIQUE_SKILLS_PATH = INSTANCES_DIR / "02_unique_english_skills.parquet"
DUPLICATES_PATH = INSTANCES_DIR / "02_removed_duplicates.parquet"  # which copy was removed, which was kept
DEDUP_SUMMARY_PATH = INSTANCES_DIR / "02_dedup_summary.csv"  # the numbers of the dedup step
URLS_PATH = INSTANCES_DIR / "03_skill_urls.parquet"  # one row per URL in a unique English skill, with its location
URL_WORDS_PATH = INSTANCES_DIR / "03_url_words.parquet"  # one row per URL: the words written before it
TARGETS_PATH = INSTANCES_DIR / "03_redirect_targets.parquet"  # one row per URL/file/path/anchor in a skill, with the words before it
RESOLVED_TARGETS_PATH = INSTANCES_DIR / "04_resolved_targets.parquet"  # every target with where it resolves to (resolve.py)
CHAIN_EDGES_PATH = INSTANCES_DIR / "04_chain_edges.parquet"  # targets inside bundled files, hops 2..max_hops
CHAIN_SUMMARY_PATH = INSTANCES_DIR / "04_chain_summary.parquet"  # per (skill, bundled file at hop 1): what its chain reaches
BUNDLED_SCANS_DIR = INSTANCES_DIR / "04_bundled_scans"  # targets found in bundled files' text, one scan per distinct text

# Hand-labeling files (data/ is gitignored: back up or copy labeled files you want to keep in git).
LABELING_DIR = DEFAULT_PARQUET_DIR.parent / "labeling"

# The judge's inputs, the files to upload to Google Drive, and its answers.
JUDGE_DIR = DEFAULT_PARQUET_DIR.parent / "judge"

log = logging.getLogger(__name__)


def detect_languages(
    db: SkillsDB,
    path: str | Path = LANGUAGES_PATH,
    *,
    keep: Iterable[str] = ("en",),
    overwrite: bool = False,
) -> Path:
    """Detect every skill's language and save the per-skill results to ``path``.

    Skipped when ``path`` already exists, unless ``overwrite=True``. ``keep``
    sets which languages count as selected (the ``kept`` column).

    Takes ~45 min for all 1.88M skills. Results are written to
    ``<path stem>.partial.jsonl`` as they are produced; if a run stops early,
    the next run continues from there instead of starting over (``overwrite=True``
    starts over). Call it from under an ``if __name__ == "__main__":`` guard:
    cleaning runs in worker processes.
    """
    path = Path(path)
    if path.exists() and not overwrite:
        log.info("%s already exists, skipping language detection", path)
        return path
    partial = path.with_name(path.stem + ".partial.jsonl")
    if overwrite and partial.exists():
        partial.unlink()

    with LanguageFilter(keep=keep, results_path=partial, append=True) as selected:
        # Skills already in the partial file (from a run that stopped early) are skipped.
        done_sql, done_params = records_query(partial, {"repo_full_name": "VARCHAR", "path": "VARCHAR"})
        done = set(db.con.execute(done_sql, done_params).fetchall())
        if done:
            log.info("languages: resuming, %s skills already done", f"{len(done):,}")

        predicates = [lambda r: r["content"] is not None]  # cheap check first: skip skills without text
        if done:
            predicates.append(lambda r: (r["repo_full_name"], r["path"]) not in done)
        skills = db.filter(
            "artifacts",
            *predicates,
            selected,
            where={"content_fetched": 1},
            columns=["repo_full_name", "path", "description", "content"],
        )
        next_report = 100_000
        for _ in skills:  # selected skills arrive here; the filter records every skill it sees
            if selected.seen >= next_report:
                log.info("languages: %s skills checked", f"{len(done) + selected.seen:,}")
                next_report += 100_000
        selected.save(path)

    partial.unlink()
    total, kept = db.con.execute("SELECT count(*), count(*) FILTER (WHERE kept) FROM read_parquet(?)", [str(path)]).fetchone()
    log.info("languages: done, %s skills, %s kept -> %s", f"{total:,}", f"{kept:,}", path)
    return path


def skill_languages(db: SkillsDB, path: str | Path = LANGUAGES_PATH) -> duckdb.DuckDBPyRelation:
    """The saved per-skill language results (``.create_view("langs")`` to use it in SQL)."""
    return db.con.read_parquet(str(path))


def language_stats(
    db: SkillsDB,
    path: str | Path = LANGUAGES_PATH,
    *,
    min_letters: int = 0,
    min_confidence: float = 0.0,
) -> duckdb.DuckDBPyRelation:
    """One row per language: skills, % of skills, how mixed, confidence, text length, kept.

    ``min_letters`` / ``min_confidence`` restrict the counts to more reliable
    detections (very short texts are often given an unlikely language).
    """
    return db.sql(
        """
        SELECT coalesce(language, 'unknown') AS language,
               coalesce(any_value(language_name), '(too little text)') AS name,
               count(*) AS skills,
               round(100.0 * count(*) / sum(count(*)) OVER (), 2) AS pct,
               round(avg(share), 3) AS avg_share,
               count(*) FILTER (WHERE second_share >= 0.2) AS mixed_20pct,
               round(avg(confidence), 3) AS avg_confidence,
               median(letters)::BIGINT AS median_letters,
               count(*) FILTER (WHERE kept) AS kept
        FROM read_parquet(?)
        WHERE letters >= ? AND confidence >= ?
        GROUP BY ALL
        ORDER BY skills DESC
        """,
        params=[str(path), min_letters, min_confidence],
    )


def english_skills(
    db: SkillsDB,
    path: str | Path = LANGUAGES_PATH,
    artifacts_path: str | Path = ARTIFACTS_PATH,
    *,
    min_share: float = 0.5,
) -> duckdb.DuckDBPyRelation:
    """Artifacts rows of English skills, plus their language columns.

    English = main language English and at least ``min_share`` of the prose in
    English (0.5, the default, is the same rule as the ``kept`` column).
    """
    return db.sql(
        """
        SELECT a.*,
               l.share          AS english_share,
               l.confidence     AS language_confidence,
               l.second_language,
               l.second_share   AS second_language_share,
               l.letters        AS prose_letters
        FROM read_parquet(?) a
        JOIN read_parquet(?) l USING (repo_full_name, path)
        WHERE l.language = 'en' AND l.share >= ?
        """,
        params=[str(artifacts_path), str(path), min_share],
    )


def save_english_skills(
    db: SkillsDB,
    path: str | Path = ENGLISH_SKILLS_PATH,
    *,
    languages_path: str | Path = LANGUAGES_PATH,
    min_share: float = 0.5,
    overwrite: bool = False,
) -> Path:
    """Save the English skills as instance ``01_english_skills.parquet``: the input of the next filter.

    Built from the saved detection results (``detect_languages()``), so detection
    does not run again. ``min_share``: see ``english_skills()``. Skipped when
    ``path`` exists, unless ``overwrite=True`` (needed after changing ``min_share``).
    """
    path = Path(path)
    if path.exists() and not overwrite:
        log.info("%s already exists, skipping", path)
        return path
    if not Path(languages_path).exists():
        raise FileNotFoundError(f"{languages_path} not found; run detect_languages() first")

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    db.con.execute("SET preserve_insertion_order = false")  # stream the join to disk
    try:
        english_skills(db, languages_path, min_share=min_share).write_parquet(str(tmp), compression="zstd")
    finally:
        db.con.execute("RESET preserve_insertion_order")
    tmp.replace(path)
    log.info("saved English skills instance -> %s", path)
    return path


# --------------------------------------------------------------------------- stage 2: duplicates

# How two skills count as duplicates, in the order the dedup notebook applies them.
# "combined" (column dedup_key) is what is actually removed: same file_sha OR same cleaned text.
DEDUP_METHODS = {
    "file_sha": ("file_sha", "identical bytes (the git file hash already in the dataset)"),
    "clean_hash": ("clean_hash", "identical text after cleaning line endings, trailing spaces, blank lines, BOM"),
    "combined": ("dedup_key", "same file_sha or same cleaned text (used to remove duplicates)"),
}

# The cleaning behind clean_hash, as a DuckDB macro: drop carriage returns (Windows
# line endings) and BOMs, drop spaces/tabs at line ends, collapse 3+ newlines into
# one blank line, trim the ends. Everything else must match exactly.
_CLEAN_MACRO = r"""
CREATE OR REPLACE TEMP MACRO skill_clean(t) AS trim(
    regexp_replace(
        regexp_replace(replace(replace(t, chr(13), ''), chr(65279), ''), '[ \t]+(\n|$)', '\1', 'g'),
        '\n{3,}', chr(10) || chr(10), 'g'),
    chr(10) || chr(32) || chr(9));
"""

# Which copy of a duplicate group is kept: the earliest first commit, then the
# oldest repository, then the most stars, then alphabetical (always decides).
KEEP_ORDER = "first_commit_at NULLS LAST, repo_created_at NULLS LAST, stars DESC NULLS LAST, repo_full_name, path"


def skill_hashes(db: SkillsDB, source: str | Path = ENGLISH_SKILLS_PATH) -> duckdb.DuckDBPyRelation:
    """Clean every skill's text in ``source`` and hash it (sha256), next to its ``file_sha``.

    Materialised as the temp table ``skill_hashes``, one row per skill:
    key, ``name``, ``file_sha``, ``content_sha_ok``, ``clean_hash``, ``dedup_key``
    (shared by skills with the same file_sha or the same clean_hash), ``raw_chars`` and
    ``has_crlf`` (to see what cleaning changed), and the fields ``KEEP_ORDER`` uses.
    Reads all the skill text once.
    """
    db.con.execute(_CLEAN_MACRO)
    db.con.execute(
        """
        CREATE OR REPLACE TEMP TABLE skill_hashes AS
        WITH hashed AS (
            SELECT s.repo_full_name, s.path, s.name, s.file_sha, s.content_sha_ok,
                   s.first_commit_at, r.created_at AS repo_created_at, r.stars,
                   length(s.content)               AS raw_chars,
                   contains(s.content, chr(13))    AS has_crlf,
                   sha256(skill_clean(s.content))  AS clean_hash
            FROM read_parquet(?) s
            LEFT JOIN read_parquet(?) r ON r.full_name = s.repo_full_name
        )
        SELECT *,
               -- skills with the same file_sha join one clean_hash group, so a duplicate
               -- by either method ends up in the same group
               CASE WHEN file_sha IS NULL THEN clean_hash
                    ELSE min(clean_hash) OVER (PARTITION BY file_sha) END AS dedup_key
        FROM hashed
        """,
        [str(source), str(REPOS_PATH)],
    )
    return db.con.table("skill_hashes")


def dedup_counts(db: SkillsDB) -> duckdb.DuckDBPyRelation:
    """Per method in ``DEDUP_METHODS``: skills, duplicates (copies beyond the first),
    unique skills left, duplicate groups, largest group. Needs ``skill_hashes()`` first."""
    parts = []
    for step, (method, (column, same_when)) in enumerate(DEDUP_METHODS.items(), 1):
        same_when = same_when.replace("'", "''")
        parts.append(
            f"""
            SELECT {step} AS step, '{method}' AS method, '{same_when}' AS duplicate_when,
                   sum(n) AS skills,
                   sum(CASE WHEN h IS NOT NULL THEN n - 1 ELSE 0 END) AS duplicates,
                   count(*) FILTER (WHERE h IS NOT NULL AND n > 1) AS duplicate_groups,
                   max(CASE WHEN h IS NOT NULL THEN n END) AS largest_group
            FROM (SELECT {column} AS h, count(*) AS n FROM skill_hashes GROUP BY 1)
            """
        )
    return db.sql(
        f"""
        SELECT step, method, duplicate_when, skills, duplicates,
               round(100.0 * duplicates / skills, 2) AS duplicates_pct,
               skills - duplicates AS unique_skills, duplicate_groups, largest_group
        FROM ({' UNION ALL '.join(parts)})
        ORDER BY step
        """
    )


def duplicate_skills(db: SkillsDB) -> duckdb.DuckDBPyRelation:
    """The skills to remove: every member of a duplicate group (``dedup_key``) except the kept copy.

    One row per removed skill, with the group size, the kept copy's key, and
    ``identical_to_kept``: whether its bytes equal the kept copy's (same file_sha)
    or it only matched after cleaning. Needs ``skill_hashes()`` first.
    """
    return db.sql(
        f"""
        SELECT repo_full_name, path, name, file_sha, clean_hash, dedup_key, group_size,
               kept_repo_full_name, kept_path,
               file_sha IS NOT DISTINCT FROM kept_file_sha AS identical_to_kept
        FROM (
            SELECT *,
                   count(*) OVER grp                        AS group_size,
                   row_number() OVER ordered                AS rank_in_group,
                   first_value(repo_full_name) OVER ordered AS kept_repo_full_name,
                   first_value(path) OVER ordered           AS kept_path,
                   first_value(file_sha) OVER ordered       AS kept_file_sha
            FROM skill_hashes
            WHERE dedup_key IS NOT NULL
            WINDOW grp AS (PARTITION BY dedup_key),
                   ordered AS (PARTITION BY dedup_key ORDER BY {KEEP_ORDER})
        )
        WHERE rank_in_group > 1
        """
    )


# --------------------------------------------------------------------------- stage 3: broad filter


def extract_urls(
    db: SkillsDB,
    source: str | Path = UNIQUE_SKILLS_PATH,
    path: str | Path = URLS_PATH,
    *,
    overwrite: bool = False,
) -> Path:
    """Find every URL in the skills of ``source`` and save their locations to ``path``.

    One row per URL (see ``urls.UrlLocator``): skill key, url_index, url, domain,
    start_char/end_char (0-based offsets into ``content``, end exclusive),
    line_number/column_number (1-based). Skills without URLs have no rows.
    Skipped when ``path`` exists, unless ``overwrite=True``.
    """
    path = Path(path)
    if path.exists() and not overwrite:
        log.info("%s already exists, skipping URL extraction", path)
        return path

    with UrlLocator() as locator:
        next_report = 200_000
        for _ in db.filter(source, locator, columns=["repo_full_name", "path", "content"]):
            if locator.seen >= next_report:
                log.info("urls: %s skills checked, %s with URLs", f"{locator.seen:,}", f"{locator.kept:,}")
                next_report += 200_000
        locator.save(path)
        log.info(
            "urls: %s skills checked, %s with URLs, %s URLs -> %s",
            f"{locator.seen:,}",
            f"{locator.kept:,}",
            f"{locator.urls:,}",
            path,
        )
    return path


def extract_url_words(
    db: SkillsDB,
    source: str | Path = UNIQUE_SKILLS_PATH,
    urls_path: str | Path = URLS_PATH,
    path: str | Path = URL_WORDS_PATH,
    *,
    words: int = 5,
    window_chars: int = 400,
    overwrite: bool = False,
) -> Path:
    """For every saved URL location (``extract_urls()``), save the ``words`` words before the URL.

    One row per URL (see ``urls.UrlWordsRecorder``): skill key, url_index, words,
    keywords, last_word, last_word_symbols, touches_url. Only the ``window_chars``
    characters before each URL are read. Skipped when ``path`` exists, unless
    ``overwrite=True`` (needed after changing ``words``).
    """
    path = Path(path)
    if path.exists() and not overwrite:
        log.info("%s already exists, skipping", path)
        return path

    # Skill key -> (url_indexes, start_chars), in url order, from the saved locations.
    locations = {
        (repo, skill_path): (indexes, starts)
        for repo, skill_path, indexes, starts in db.sql(
            """
            SELECT repo_full_name, path,
                   list(url_index ORDER BY url_index), list(start_char ORDER BY url_index)
            FROM read_parquet(?)
            GROUP BY ALL
            """,
            params=[str(urls_path)],
        ).fetchall()
    }
    log.info("url words: %s skills with URLs", f"{len(locations):,}")

    with UrlWordsRecorder(locations, words=words, window_chars=window_chars) as recorder:
        skills = db.filter(
            source,
            lambda r: (r["repo_full_name"], r["path"]) in locations,  # only skills that have URLs
            recorder,
            columns=["repo_full_name", "path", "content"],
        )
        next_report = 200_000
        for _ in skills:
            if recorder.seen >= next_report:
                log.info("url words: %s skills done", f"{recorder.seen:,}")
                next_report += 200_000
        recorder.save(path)
        log.info("url words: %s URLs in %s skills -> %s", f"{recorder.urls:,}", f"{recorder.seen:,}", path)
    return path


def extract_redirect_targets(
    db: SkillsDB,
    source: str | Path = UNIQUE_SKILLS_PATH,
    path: str | Path = TARGETS_PATH,
    *,
    words: int = 5,
    window_chars: int = 400,
    overwrite: bool = False,
) -> Path:
    """Find every URL, file, path, anchor and other URI in the skills of ``source`` and save
    them with the ``words`` words before each (see ``redirections.TargetRecorder``).

    Which of them are redirections is decided afterwards from those words (cues), so
    the cues can change without searching the text again. Skipped when ``path`` exists,
    unless ``overwrite=True``.
    """
    path = Path(path)
    if path.exists() and not overwrite:
        log.info("%s already exists, skipping", path)
        return path

    with TargetRecorder(words=words, window_chars=window_chars) as recorder:
        next_report = 200_000
        for _ in db.filter(source, recorder, columns=["repo_full_name", "path", "content"]):
            if recorder.seen >= next_report:
                log.info(
                    "targets: %s skills checked, %s targets so far", f"{recorder.seen:,}", f"{recorder.targets:,}"
                )
                next_report += 200_000
        recorder.save(path)
        log.info(
            "targets: %s skills checked, %s with targets, %s targets -> %s",
            f"{recorder.seen:,}",
            f"{recorder.kept:,}",
            f"{recorder.targets:,}",
            path,
        )
    return path


def resolve_redirect_targets(
    db: SkillsDB,
    targets_path: str | Path = TARGETS_PATH,
    path: str | Path = RESOLVED_TARGETS_PATH,
    *,
    overwrite: bool = False,
) -> Path:
    """Resolve every target to ``bundled``, ``project_local``, ``external`` or ``unclear``
    (see ``resolve.py``) and save them to ``path``. Skipped when ``path`` exists, unless
    ``overwrite=True``."""
    return resolve_targets(db.con, targets_path, UNIQUE_SKILLS_PATH, SIBLINGS_PATH, path, overwrite=overwrite)


def trace_bundled_chains(
    db: SkillsDB,
    resolved_path: str | Path = RESOLVED_TARGETS_PATH,
    *,
    max_hops: int = DEFAULT_MAX_HOPS,
    workers: int | None = None,
    overwrite: bool = False,
) -> tuple[Path, Path]:
    """Scan the bundled files SKILL.md points to, and the files they point to, up to
    ``max_hops`` links from SKILL.md (see ``resolve.trace_chains``). Saves
    ``CHAIN_EDGES_PATH`` and ``CHAIN_SUMMARY_PATH``; skipped when both exist, unless
    ``overwrite=True``."""
    return trace_chains(
        db.con,
        resolved_path,
        UNIQUE_SKILLS_PATH,
        SIBLINGS_PATH,
        CHAIN_EDGES_PATH,
        CHAIN_SUMMARY_PATH,
        BUNDLED_SCANS_DIR,
        max_hops=max_hops,
        workers=workers,
        overwrite=overwrite,
    )
