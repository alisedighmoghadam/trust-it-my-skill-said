"""Project helpers: run language detection over all skills and query its saved results.

``detect_languages()`` runs once and writes one row per skill to
``data/parquet/skill_languages.parquet``; the other functions read that file,
so statistics never need detection to run again.

Filtering is staged: each stage saves an *instance* (a Parquet file under
``data/instances/``) and the next stage filters that file::

    all skills (artifacts) --language--> 01_english_skills.parquet --next filter--> 02_....parquet

    db.save_filtered(ENGLISH_SKILLS_PATH, INSTANCES_DIR / "02_<name>.parquet", lambda r: ...)
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Iterable

import duckdb
from language import LanguageFilter
from record_files import records_query
from skills_db import DEFAULT_PARQUET_DIR, SkillsDB

# One row per skill with content: detected language, share, confidence, kept (= selected language).
LANGUAGES_PATH = DEFAULT_PARQUET_DIR / "skill_languages.parquet"
ARTIFACTS_PATH = DEFAULT_PARQUET_DIR / "artifacts.parquet"

# Saved instances: the output of each filter stage, input of the next one.
INSTANCES_DIR = DEFAULT_PARQUET_DIR.parent / "instances"
ENGLISH_SKILLS_PATH = INSTANCES_DIR / "01_english_skills.parquet"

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
