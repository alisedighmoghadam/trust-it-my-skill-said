"""Language detection for skills, without AI/LLMs.

Detection uses lingua (https://github.com/pemistahl/lingua-py): character
n-gram frequency statistics plus rule-based filters for scripts and unique
characters. It runs fully offline and involves no neural network or LLM.

Pipeline for each skill:

1. Clean: keep the natural-language prose only. Frontmatter, code blocks,
   URLs and code-like tokens are removed, because they are mostly English
   keywords/identifiers and would pull every skill towards English.
2. Chunk: split the prose into ~500-character pieces and detect each piece.
   Many skills mix languages (e.g. Vietnamese prose with English headings);
   on a whole mixed document lingua can return a confident wrong answer
   (often Tagalog at 1.00), while single pieces are mostly one language.
3. Vote: the skill's language is the one covering the most letters, and its
   ``share`` says how much of the prose is in that language.

Typical use with SkillsDB.filter() (scripts need an ``if __name__ == "__main__":``
guard, because cleaning runs in worker processes)::

    with SkillsDB() as db, LanguageFilter(keep={"en"}) as english:
        for skill in db.filter("artifacts", lambda r: r["content"] is not None, english):
            ...                                  # only English skills arrive here
        english.counts()                         # Counter({'en': ..., 'zh': ..., 'unknown': ...})
        english.summary().show()                 # per-language statistics
        english.save("data/parquet/skill_languages.parquet")
"""

from __future__ import annotations

import os
import re
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import duckdb
from lingua import Language, LanguageDetectorBuilder
from record_files import RecordWriter, records_query

# --------------------------------------------------------------------------- text cleaning

_BOM = chr(0xFEFF)
# YAML frontmatter at the very top of the file: its keys (name:, description:,
# allowed-tools:) are English regardless of the skill's language.
_FRONTMATTER = re.compile(r"\A\s*---[ \t]*\r?\n.*?\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.DOTALL)
# Opening/closing line of a fenced code block (``` or ~~~, also when indented inside a list).
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_INLINE_CODE = re.compile(r"(`+)[^`].*?\1", re.DOTALL)
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")  # [text](url) -> text
_REF_LINK = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")  # [text][ref] -> text
_LINK_DEFINITION = re.compile(r"^[ \t]*\[[^\]]+\]:[ \t]*\S.*$", re.MULTILINE)
_URL = re.compile(r"\b(?:https?|s?ftp|file|git|ssh|wss?|s3|gs)://\S+|\bwww\.\S+|\bmailto:\S+", re.IGNORECASE)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_HTML_TAG = re.compile(r"</?[A-Za-z][^<>]*>")
_TEMPLATE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\$\{[^}]*\}|\$[A-Z][A-Z0-9_]+")
# Code-like tokens left in prose. ASCII-only on purpose: \w would also match
# CJK text, which has no spaces, and delete whole sentences.
_PATH = re.compile(r"(?<![A-Za-z0-9])(?:~|\.{1,2})?(?:[A-Za-z0-9_.@-]*/)+[A-Za-z0-9_.@-]*")
_FILENAME = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.[A-Za-z][A-Za-z0-9]{0,5}(?![A-Za-z0-9])")
_IDENTIFIER = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z_][A-Za-z0-9_]*\(\)|[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+|[a-z]+[A-Z][A-Za-z0-9]*)(?![A-Za-z0-9])"
)
_CLI_FLAG = re.compile(r"(?<![A-Za-z0-9-])--?[A-Za-z][A-Za-z0-9-]*")
_WHITESPACE = re.compile(r"\s+")
_NON_LETTERS = re.compile(r"[\W\d_]+")


def strip_frontmatter(markdown: str) -> str:
    return _FRONTMATTER.sub("", markdown.lstrip(_BOM), count=1)


def strip_code_blocks(markdown: str) -> str:
    """Drop fenced code blocks. An unclosed fence runs to the end, as in CommonMark."""
    kept: list[str] = []
    fence: str | None = None
    for line in markdown.splitlines():
        match = _FENCE.match(line)
        if fence is None:
            if match:
                fence = match.group(1)
            else:
                kept.append(line)
        elif (
            match
            and match.group(1)[0] == fence[0]
            and len(match.group(1)) >= len(fence)
            and not line.strip().lstrip(fence[0])
        ):
            fence = None  # closing fence: same character, at least as long, nothing after it
    return "\n".join(kept)


def clean_skill_text(markdown: str | None, description: str | None = None) -> str:
    """Natural-language prose of a skill: its description plus the instruction body,
    with frontmatter, code blocks, URLs and code-like tokens removed."""
    body = strip_code_blocks(strip_frontmatter(markdown or ""))
    text = f"{description}\n\n{body}" if description else body

    text = _HTML_COMMENT.sub(" ", text)
    text = _INLINE_CODE.sub(" ", text)
    text = _IMAGE.sub(" ", text)
    text = _LINK.sub(r"\1", text)
    text = _REF_LINK.sub(r"\1", text)
    text = _LINK_DEFINITION.sub(" ", text)
    text = _URL.sub(" ", text)
    if "@" in text:  # the email pattern is slow, and most skills contain none
        text = _EMAIL.sub(" ", text)
    text = _HTML_TAG.sub(" ", text)
    text = _TEMPLATE.sub(" ", text)
    text = _PATH.sub(" ", text)
    text = _FILENAME.sub(" ", text)
    text = _IDENTIFIER.sub(" ", text)
    text = _CLI_FLAG.sub(" ", text)
    return _WHITESPACE.sub(" ", text).strip()


def count_letters(text: str) -> int:
    """Number of letters (any script) in ``text``."""
    return len(_NON_LETTERS.sub("", text))


def split_chunks(text: str, size: int = 500) -> list[str]:
    """Split into pieces of about ``size`` characters, cutting at spaces where there are
    any (CJK text has none). A short tail is folded into the previous piece."""
    pieces: list[str] = []
    start, end_of_text = 0, len(text)
    while start < end_of_text:
        end = min(start + size, end_of_text)
        if end < end_of_text:
            space = text.rfind(" ", start + size // 2, end)
            if space > start:
                end = space
        pieces.append(text[start:end])
        start = end
    if len(pieces) > 1 and len(pieces[-1]) < size // 3:
        tail = pieces.pop()
        pieces[-1] += tail
    return pieces


def _prepare(markdown: str | None, description: str | None, chunk_chars: int) -> tuple[list[str], list[int]]:
    """Clean and chunk one skill; returns the pieces and each piece's letter count.
    Module-level so worker processes can run it."""
    pieces = split_chunks(clean_skill_text(markdown, description), chunk_chars)
    return pieces, [count_letters(p) for p in pieces]


# --------------------------------------------------------------------------- detection

# ISO 639-1 code ("en") -> name ("English") for the 75 languages lingua knows.
LANGUAGE_NAMES = {lang.iso_code_639_1.name.lower(): lang.name.title() for lang in Language.all()}

# lingua labels Vietnamese mixed word-by-word with English as Tagalog. Among
# lingua's languages, these letters occur only in Vietnamese, and Tagalog
# never uses them, so a "Tagalog" piece containing them is Vietnamese.
_VIETNAMESE_ONLY = re.compile("[ƠơƯư]")


@dataclass(frozen=True)
class Detection:
    language: str | None  # ISO 639-1 code of the language covering the most letters; None if too little text
    share: float  # fraction of the prose's letters in `language` (1.0 = entirely that language)
    confidence: float  # lingua's confidence for `language` on its pieces, letter-weighted (0..1)
    second_language: str | None  # runner-up language, for spotting mixed-language skills
    second_share: float
    letters: int  # letters in the cleaned prose
    chunks: int  # pieces the prose was split into


class LanguageDetector:
    """lingua over all 75 languages, applied to ~500-character pieces of each skill.

    ``min_letters``: skills with fewer letters after cleaning get language None.
    ``chunk_chars``: piece size; smaller pieces separate mixed text better but are noisier.
    ``workers``: processes for cleaning (regex work holds the GIL); lingua's own
    detection is already multi-threaded.
    """

    def __init__(
        self,
        *,
        min_letters: int = 20,
        chunk_chars: int = 500,
        low_accuracy: bool = False,
        workers: int | None = None,
    ) -> None:
        builder = LanguageDetectorBuilder.from_all_languages().with_preloaded_language_models()
        if low_accuracy:
            builder = builder.with_low_accuracy_mode()
        self._detector = builder.build()
        self.min_letters = min_letters
        self.chunk_chars = chunk_chars
        self.workers = workers if workers is not None else (os.cpu_count() or 1)
        self._pool: ProcessPoolExecutor | None = None

    def close(self) -> None:
        if self._pool is not None:
            self._pool.shutdown()
            self._pool = None

    def __enter__(self) -> LanguageDetector:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def detect(self, markdown: str | None, description: str | None = None) -> Detection:
        """Language of one skill's markdown (cleaned first)."""
        return self.detect_skills([markdown], [description])[0]

    def detect_skills(
        self,
        markdowns: Sequence[str | None],
        descriptions: Sequence[str | None] | None = None,
    ) -> list[Detection]:
        """Clean many skills' markdown and detect each one's language."""
        descriptions = descriptions if descriptions is not None else [None] * len(markdowns)
        sizes = [self.chunk_chars] * len(markdowns)
        if self.workers > 1 and len(markdowns) >= 200:
            if self._pool is None:
                self._pool = ProcessPoolExecutor(self.workers)
            per_task = max(1, len(markdowns) // (self.workers * 4))
            prepared = list(self._pool.map(_prepare, markdowns, descriptions, sizes, chunksize=per_task))
        else:
            prepared = [_prepare(m, d, s) for m, d, s in zip(markdowns, descriptions, sizes)]
        return self._vote(prepared)

    def detect_texts(self, texts: Sequence[str]) -> list[Detection]:
        """Detect texts that are already cleaned (no markdown stripping)."""
        prepared = []
        for text in texts:
            pieces = split_chunks(text, self.chunk_chars)
            prepared.append((pieces, [count_letters(p) for p in pieces]))
        return self._vote(prepared)

    def _vote(self, prepared: Sequence[tuple[list[str], list[int]]]) -> list[Detection]:
        totals = [sum(letters) for _, letters in prepared]
        pieces, owners, weights = [], [], []
        for i, (skill_pieces, letters) in enumerate(prepared):
            if totals[i] >= self.min_letters:
                for piece, n in zip(skill_pieces, letters):
                    if n:
                        pieces.append(piece)
                        owners.append(i)
                        weights.append(n)

        letters_in: list[Counter] = [Counter() for _ in prepared]
        weighted_confidence: list[defaultdict] = [defaultdict(float) for _ in prepared]
        values = self._detector.compute_language_confidence_values_in_parallel(pieces) if pieces else []
        for piece, owner, weight, ranked in zip(pieces, owners, weights, values):
            if not ranked or ranked[0].value <= 0:
                continue  # lingua could not place this piece
            code = ranked[0].language.iso_code_639_1.name.lower()
            if code == "tl" and _VIETNAMESE_ONLY.search(piece):
                code = "vi"
            letters_in[owner][code] += weight
            weighted_confidence[owner][code] += ranked[0].value * weight

        results = []
        for i, counts in enumerate(letters_in):
            if not counts:
                results.append(Detection(None, 0.0, 0.0, None, 0.0, totals[i], len(prepared[i][0])))
                continue
            detected = sum(counts.values())
            ranked_langs = counts.most_common(2)
            language, n = ranked_langs[0]
            second, n2 = ranked_langs[1] if len(ranked_langs) > 1 else (None, 0)
            results.append(
                Detection(
                    language=language,
                    share=n / detected,
                    confidence=weighted_confidence[i][language] / n,
                    second_language=second,
                    second_share=n2 / detected,
                    letters=totals[i],
                    chunks=len(prepared[i][0]),
                )
            )
        return results


# --------------------------------------------------------------------------- filter for SkillsDB.filter()


class LanguageFilter:
    """Predicate for ``SkillsDB.filter()`` that keeps skills written in ``keep`` languages.

    A skill is kept when its main language is in ``keep``, at least ``min_share``
    of its prose is in that language, and lingua's confidence is at least
    ``min_confidence``. The default ``min_share=0.5`` means "mostly English",
    so bilingual skills where English is only a minority are dropped.

    Every row it sees is recorded (key, language, share, confidence, runner-up,
    letter count, kept or not), so after a run ``counts()``, ``summary()`` and
    ``save()`` give statistics over all skills, not only the kept ones.

    Records are appended to ``results_path`` (JSON lines) after every batch, so
    memory stays flat and a run that stops early keeps what it did;
    ``append=True`` continues an existing file. Without ``results_path`` a
    temporary file is used and deleted on ``close()``.

    Rows it keeps get ``detected_language``, ``detected_language_share`` and
    ``detected_language_confidence`` added, unless ``annotate=False``.

    It implements ``batch(rows)``, so ``SkillsDB.filter()`` hands it whole
    batches and detection runs in parallel. It can also be called on one row.
    """

    _RESULT_TYPES = {
        "language": "VARCHAR",
        "share": "DOUBLE",
        "confidence": "DOUBLE",
        "second_language": "VARCHAR",
        "second_share": "DOUBLE",
        "letters": "BIGINT",
        "chunks": "BIGINT",
        "raw_chars": "BIGINT",
        "kept": "BOOLEAN",
    }

    def __init__(
        self,
        keep: Iterable[str] = ("en",),
        *,
        min_share: float = 0.5,
        min_confidence: float = 0.0,
        detector: LanguageDetector | None = None,
        text_column: str = "content",
        description_column: str | None = "description",
        key_columns: Sequence[str] = ("repo_full_name", "path"),
        annotate: bool = True,
        results_path: str | Path | None = None,
        append: bool = False,
    ) -> None:
        self.keep = {code.lower() for code in keep}
        unknown = self.keep - set(LANGUAGE_NAMES)
        if unknown:
            raise ValueError(f"Unknown ISO 639-1 code(s) {sorted(unknown)}; see language.LANGUAGE_NAMES")
        self.min_share = min_share
        self.min_confidence = min_confidence
        self.text_column = text_column
        self.description_column = description_column
        self.key_columns = tuple(key_columns)
        self.annotate = annotate
        self.seen = 0  # rows checked by this filter (not counting an appended earlier run)
        self.kept = 0
        self._con: duckdb.DuckDBPyConnection | None = None  # for statistics, created on first use

        self._owns_results = results_path is None
        if results_path is None:
            handle, results_path = tempfile.mkstemp(prefix="language_filter_", suffix=".jsonl")
            os.close(handle)
        # Key columns first (their types come from the data), then the result columns.
        types: dict[str, str | None] = {name: None for name in self.key_columns}
        types.update(self._RESULT_TYPES)
        self._results = RecordWriter(results_path, types, append=append)
        self.results_path = self._results.path
        self.detector = detector or LanguageDetector()

    def close(self) -> None:
        self._results.close()
        if self._owns_results and self.results_path.exists():
            self.results_path.unlink()
        self.detector.close()
        if self._con is not None:
            self._con.close()
            self._con = None

    def __enter__(self) -> LanguageFilter:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- predicate protocol

    def __call__(self, row: Mapping[str, Any]) -> bool:
        return self.batch([row])[0]

    def batch(self, rows: Sequence[Mapping[str, Any]]) -> list[bool]:
        if not rows:
            return []
        needed = [self.text_column, *self.key_columns]
        if self.description_column:
            needed.append(self.description_column)
        missing = [c for c in needed if c not in rows[0]]
        if missing:
            raise KeyError(f"LanguageFilter needs column(s) {missing}; include them in filter(columns=...)")

        detections = self.detector.detect_skills(
            [row[self.text_column] for row in rows],
            [row[self.description_column] for row in rows] if self.description_column else None,
        )
        verdicts = []
        records = []
        for row, det in zip(rows, detections):
            kept = (
                det.language in self.keep
                and det.share >= self.min_share
                and det.confidence >= self.min_confidence
            )
            record = {col: row[col] for col in self.key_columns}
            record.update(
                language=det.language,
                share=det.share,
                confidence=det.confidence,
                second_language=det.second_language,
                second_share=det.second_share,
                letters=det.letters,
                chunks=det.chunks,
                raw_chars=len(row[self.text_column] or ""),
                kept=kept,
            )
            records.append(record)
            if kept and self.annotate and isinstance(row, dict):
                row["detected_language"] = det.language
                row["detected_language_share"] = det.share
                row["detected_language_confidence"] = det.confidence
            verdicts.append(kept)
        self._results.write(records)
        self.seen += len(rows)
        self.kept += sum(verdicts)
        return verdicts

    # ---- statistics (read from the results file, so they include an appended earlier run)

    def counts(self) -> Counter:
        """Skills per detected language code; 'unknown' when there was too little text."""
        rel = self.to_duckdb()
        return Counter(dict(rel.query("r", "SELECT coalesce(language, 'unknown'), count(*) FROM r GROUP BY 1").fetchall()))

    def to_duckdb(self, con: duckdb.DuckDBPyConnection | None = None) -> duckdb.DuckDBPyRelation:
        """Every recorded row as a DuckDB relation, for any further statistics."""
        if con is None:
            if self._con is None:
                self._con = duckdb.connect()
            con = self._con
        results_sql, params = records_query(self.results_path, self._results.schema())
        con.execute(f"CREATE OR REPLACE TEMP TABLE skill_languages AS {results_sql}", params)
        con.execute(
            "CREATE OR REPLACE TEMP TABLE language_names AS "
            "SELECT unnest(?::VARCHAR[]) AS code, unnest(?::VARCHAR[]) AS name",
            [list(LANGUAGE_NAMES), list(LANGUAGE_NAMES.values())],
        )
        keys = ", ".join(f's."{c}"' for c in self.key_columns)
        return con.sql(
            f"""
            SELECT {keys}, s.language, n.name AS language_name, s.share, s.confidence,
                   s.second_language, s.second_share, s.letters, s.chunks, s.raw_chars, s.kept
            FROM skill_languages s LEFT JOIN language_names n ON n.code = s.language
            """
        )

    def summary(self, con: duckdb.DuckDBPyConnection | None = None) -> duckdb.DuckDBPyRelation:
        """One row per language: skills, share of all skills, how mixed, confidence, text length, kept."""
        return self.to_duckdb(con).query(
            "langs",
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
            FROM langs
            GROUP BY ALL
            ORDER BY skills DESC
            """,
        )

    def save(self, path: str | Path) -> Path:
        """Write every recorded row to a Parquet file (written to .tmp, then renamed)."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        con = duckdb.connect()
        try:
            self.to_duckdb(con).write_parquet(str(tmp), compression="zstd")
        finally:
            con.close()
        tmp.replace(path)
        return path
