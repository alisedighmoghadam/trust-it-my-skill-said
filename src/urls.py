"""Find URLs in skill text, record where each one is, and the words written before it.

A URL is a match of ``URL_PATTERN``: an ``http://``, ``https://`` or ``ftp://`` link,
or a bare ``www.`` link. Trailing sentence punctuation and unbalanced closing
parentheses (e.g. the ``)`` of a markdown link) are trimmed off.

Each URL's location in the skill's ``content``:

* ``start_char`` / ``end_char``: character offsets, 0-based, end exclusive.
  In Python ``content[start_char:end_char] == url``; in DuckDB
  ``substring(content, start_char + 1, end_char - start_char) = url``.
* ``line_number`` / ``column_number``: 1-based, as an editor shows them.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import duckdb
from record_files import RecordWriter, records_query

URL_PATTERN = re.compile(
    r"""
    (?: \b(?:https?|ftp):// | \bwww\. )   # a scheme, or a bare www.
    [^\s<>"'`\[\]{}|\\^]+                  # then everything up to whitespace, a quote or a bracket
    """,
    re.IGNORECASE | re.VERBOSE,
)
_TRAILING_PUNCTUATION = ".,;:!?*_~"  # ends the sentence (or markdown emphasis), not the URL
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_HOST_END = re.compile(r"[/?#]")
_EDGE_SYMBOLS = re.compile(r"^[\W_]+|[\W_]+$")  # non-letters/digits at the start or end of a word


@dataclass(frozen=True)
class UrlMatch:
    url: str
    domain: str
    start: int  # character offset of the first character, 0-based
    end: int  # character offset just after the last character
    line: int  # 1-based
    column: int  # 1-based


def _trim(url: str) -> str:
    """Drop trailing punctuation and unbalanced closing parentheses."""
    while url:
        last = url[-1]
        if last in _TRAILING_PUNCTUATION or (last == ")" and url.count(")") > url.count("(")):
            url = url[:-1]
        else:
            break
    return url


def url_domain(url: str) -> str:
    """Lower-cased host of a URL: no scheme, user, port or path (``https://a.b:8/x`` -> ``a.b``)."""
    host = _HOST_END.split(_SCHEME.sub("", url, count=1), maxsplit=1)[0]
    host = host.rsplit("@", 1)[-1].split(":", 1)[0]
    return host.lower().rstrip(".")


def find_urls(text: str | None) -> list[UrlMatch]:
    """Every URL in ``text`` with its location, in order of appearance."""
    if not text:
        return []
    found = []
    line, line_start, scanned = 1, 0, 0  # line number at offset `scanned`, and where that line starts
    for match in URL_PATTERN.finditer(text):
        url = _trim(match.group())
        domain = url_domain(url)
        if not domain:  # e.g. a bare "https://" placeholder
            continue
        start = match.start()
        newlines = text.count("\n", scanned, start)
        if newlines:
            line += newlines
            line_start = text.rfind("\n", scanned, start) + 1
        scanned = start
        found.append(UrlMatch(url, domain, start, start + len(url), line, start - line_start + 1))
    return found


def words_before(text: str, start: int, words: int = 5, window_chars: int = 400) -> tuple[list[str], bool]:
    """The last ``words`` whitespace-separated words before offset ``start`` in ``text``,
    and whether the last one touches position ``start`` (no whitespace in between).

    Only the ``window_chars`` characters before ``start`` are read; a word cut off at
    the start of that window is dropped, so very long words can leave fewer than ``words``.
    """
    window_start = max(0, start - window_chars)
    before = text[window_start:start]
    tokens = before.split()
    if tokens and window_start > 0 and not before[0].isspace() and not text[window_start - 1].isspace():
        tokens = tokens[1:]  # this word starts before the window
    touches = bool(before) and not before[-1].isspace()
    return (tokens[-words:] if words > 0 else []), touches


def keyword(word: str) -> str:
    """A word lower-cased, with symbols at its start and end removed (``**See:**`` -> ``see``)."""
    return _EDGE_SYMBOLS.sub("", word.lower())


def symbols(word: str) -> str:
    """Only the characters of ``word`` that are not letters, digits or whitespace (``[guide](`` -> ``[](``)."""
    return "".join(ch for ch in word if not ch.isalnum() and not ch.isspace())


class Recorder:
    """Base for predicates that write one or more records per row to a JSON-lines file.

    Records go to ``results_path``, or to a temporary file deleted on ``close()``;
    ``save(path)`` writes them to Parquet.
    """

    _RESULT_TYPES: dict[str, str] = {}

    def __init__(self, key_columns: Sequence[str], results_path: str | Path | None) -> None:
        self.key_columns = tuple(key_columns)
        self._owns_results = results_path is None
        if results_path is None:
            handle, results_path = tempfile.mkstemp(prefix=f"{type(self).__name__.lower()}_", suffix=".jsonl")
            os.close(handle)
        types: dict[str, str | None] = {name: None for name in self.key_columns}
        types.update(self._RESULT_TYPES)
        self._results = RecordWriter(results_path, types)
        self.results_path = self._results.path

    def close(self) -> None:
        self._results.close()
        if self._owns_results and self.results_path.exists():
            self.results_path.unlink()

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __call__(self, row: Mapping[str, Any]) -> bool:
        return self.batch([row])[0]

    def batch(self, rows: Sequence[Mapping[str, Any]]) -> list[bool]:
        raise NotImplementedError

    def _check_columns(self, row: Mapping[str, Any], *columns: str) -> None:
        missing = [c for c in (*columns, *self.key_columns) if c not in row]
        if missing:
            raise KeyError(f"{type(self).__name__} needs column(s) {missing}; include them in filter(columns=...)")

    def save(self, path: str | Path) -> Path:
        """Write every record to a Parquet file (written to .tmp, then renamed)."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        sql, params = records_query(self.results_path, self._results.schema())
        con = duckdb.connect()
        try:
            target = str(tmp).replace("'", "''")
            con.execute(f"COPY ({sql}) TO '{target}' (FORMAT parquet, COMPRESSION zstd)", params)
        finally:
            con.close()
        tmp.replace(path)
        return path


class UrlLocator(Recorder):
    """Predicate for ``SkillsDB.filter()``: keeps skills whose text contains a URL and
    records every URL's location (one record per URL).

    Saved columns: key columns, ``url_index`` (1, 2, ... within the skill), ``url``,
    ``domain``, ``start_char``, ``end_char``, ``line_number``, ``column_number``.
    """

    _RESULT_TYPES = {
        "url_index": "BIGINT",
        "url": "VARCHAR",
        "domain": "VARCHAR",
        "start_char": "BIGINT",
        "end_char": "BIGINT",
        "line_number": "BIGINT",
        "column_number": "BIGINT",
    }

    def __init__(
        self,
        *,
        text_column: str = "content",
        key_columns: Sequence[str] = ("repo_full_name", "path"),
        results_path: str | Path | None = None,
    ) -> None:
        super().__init__(key_columns, results_path)
        self.text_column = text_column
        self.seen = 0  # skills checked
        self.kept = 0  # skills with at least one URL
        self.urls = 0  # URLs found

    def batch(self, rows: Sequence[Mapping[str, Any]]) -> list[bool]:
        if not rows:
            return []
        self._check_columns(rows[0], self.text_column)
        records, verdicts = [], []
        for row in rows:
            matches = find_urls(row[self.text_column])
            key = {col: row[col] for col in self.key_columns}
            for index, m in enumerate(matches, 1):
                records.append(
                    {
                        **key,
                        "url_index": index,
                        "url": m.url,
                        "domain": m.domain,
                        "start_char": m.start,
                        "end_char": m.end,
                        "line_number": m.line,
                        "column_number": m.column,
                    }
                )
            verdicts.append(bool(matches))
        self._results.write(records)
        self.seen += len(rows)
        self.kept += sum(verdicts)
        self.urls += len(records)
        return verdicts


class UrlWordsRecorder(Recorder):
    """Predicate for ``SkillsDB.filter()``: for each saved URL location of a skill, records
    the ``words`` words before the URL (see ``words_before``). Keeps skills with URLs.

    ``locations`` maps a skill key (tuple of the key column values) to
    ``(url_indexes, start_chars)``, e.g. built from ``03_skill_urls.parquet``.

    Saved columns: key columns, ``url_index``, ``words`` (as split on whitespace),
    ``keywords`` (``keyword()`` of each word, empty ones dropped), ``last_word`` (the
    word right before the URL), ``last_word_symbols`` (``symbols()`` of it) and
    ``touches_url`` (the last word is directly attached to the URL).
    """

    _RESULT_TYPES = {
        "url_index": "BIGINT",
        "words": "VARCHAR[]",
        "keywords": "VARCHAR[]",
        "last_word": "VARCHAR",
        "last_word_symbols": "VARCHAR",
        "touches_url": "BOOLEAN",
    }

    def __init__(
        self,
        locations: Mapping[tuple, tuple[Sequence[int], Sequence[int]]],
        *,
        words: int = 5,
        window_chars: int = 400,
        text_column: str = "content",
        key_columns: Sequence[str] = ("repo_full_name", "path"),
        results_path: str | Path | None = None,
    ) -> None:
        super().__init__(key_columns, results_path)
        self.locations = locations
        self.words = words
        self.window_chars = window_chars
        self.text_column = text_column
        self.seen = 0  # skills checked
        self.kept = 0  # skills with URLs
        self.urls = 0  # URLs recorded

    def batch(self, rows: Sequence[Mapping[str, Any]]) -> list[bool]:
        if not rows:
            return []
        self._check_columns(rows[0], self.text_column)
        records, verdicts = [], []
        for row in rows:
            located = self.locations.get(tuple(row[col] for col in self.key_columns))
            verdicts.append(bool(located))
            if not located:
                continue
            text = row[self.text_column] or ""
            key = {col: row[col] for col in self.key_columns}
            for url_index, start in zip(*located):
                found, touches = words_before(text, start, self.words, self.window_chars)
                last = found[-1] if found else None
                records.append(
                    {
                        **key,
                        "url_index": url_index,
                        "words": found,
                        "keywords": [k for k in map(keyword, found) if k],
                        "last_word": last,
                        "last_word_symbols": symbols(last) if last else "",
                        "touches_url": touches,
                    }
                )
        self._results.write(records)
        self.seen += len(rows)
        self.kept += sum(verdicts)
        self.urls += len(records)
        return verdicts
