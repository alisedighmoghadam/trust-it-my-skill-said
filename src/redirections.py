"""Find every place a skill points somewhere else: URLs, files, paths, anchors.

``find_targets(text)`` returns every *target* in a skill's text, classified by type:

==================  ====================================================  ===========================
type                what it is                                            example
==================  ====================================================  ===========================
``url``             an http/https/ftp or ``www.`` link (``urls.find_urls``)  ``https://docs.x.com/api``
``url_no_scheme``   a web address written without ``https://``            ``github.com/org/repo``
``file``            a name or path ending in a file extension             ``references/api.md``
``path``            a folder or path without a file extension             ``references/``, ``~/.config``
``anchor``          a markdown link to a section of the same file         ``[setup](#setup)``
``other_uri``       a link with another scheme                            ``s3://bucket/key``
==================  ====================================================  ===========================

To keep ordinary prose out:

* a bare file name (no folder) counts only when its extension is in ``FILE_EXTENSIONS``
  (so ``e.g.`` or ``os.path`` are not files);
* a path without a file extension counts only when it is clearly a path: it starts with
  ``/``, ``./``, ``../``, ``~/``, ``$VAR/`` or ``{var}/``, ends with ``/``, or has 2+ slashes
  (so ``and/or`` or ``client/server`` are not paths), and it contains a letter (not ``2024/01/02``).

Whether a target is a *redirection* (the skill sending the model there) is decided
later from the words and symbols written before it; ``TargetRecorder`` saves them.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from urls import Recorder, _trim, find_urls, keyword, symbols, words_before

# Extensions that make a bare name (without a folder) count as a file.
FILE_EXTENSIONS = frozenset(
    """
    md mdx markdown txt rst adoc pdf html htm xml json jsonl yaml yml toml ini cfg conf env csv tsv
    py ipynb js mjs cjs ts tsx jsx sh bash zsh fish ps1 bat cmd rb go rs java kt kts swift c h cc cpp hpp cs
    php sql r lua pl dart scala ex exs vue svelte css scss sass less
    png jpg jpeg gif svg webp ico bmp mp3 mp4 wav webm mov
    zip tar gz tgz bz2 xz 7z whl jar lock log db sqlite parquet docx xlsx pptx tf hcl proto graphql gql
    """.split()
)

_SEGMENT = r"[\w.@{}$%+-]+"  # one path segment: letters, digits, _ . @ { } $ % + -
PATH_PATTERN = re.compile(
    r"(?<![\w@/.~$:{}%+-])"  # not in the middle of a word, path, URL or variable
    r"(?:"
    rf"(?:~|\.\.?|\$\w+|\$\{{\w+\}}|\{{\w+\}})?/{_SEGMENT}(?:/{_SEGMENT})*/?"  # /a ./a ../a ~/a $HOME/a {base}/a
    rf"|{_SEGMENT}(?:/{_SEGMENT})+/?"  # a/b, a/b/c, a/b/
    rf"|{_SEGMENT}/(?![\w/])"  # a single folder: references/
    rf"|[\w+-][\w.+-]*\.(?:{'|'.join(sorted(FILE_EXTENSIONS, key=len, reverse=True))})(?![\w/])"  # README.md
    r")",
    re.IGNORECASE,
)
OTHER_URI_PATTERN = re.compile(
    r"\b(?!(?:https?|ftp)://)[a-z][a-z0-9+.-]{1,15}://[^\s<>\"'`\[\]{}|\\^]+", re.IGNORECASE
)
ANCHOR_LINK_PATTERN = re.compile(r"\]\(\s*(#[^)\s]+)\)")  # [text](#section)
_HOST = re.compile(r"(?:[a-z0-9-]+\.)+[a-z]{2,24}", re.IGNORECASE)
_EXTENSION = re.compile(r"[^.]\.([a-z][a-z0-9]{0,7})$", re.IGNORECASE)
_PATH_START = ("/", "./", "../", "~/", "$", "{")


@dataclass(frozen=True)
class Target:
    target: str
    type: str  # url, url_no_scheme, file, path, anchor, other_uri
    extension: str | None  # lower-cased, for files
    start: int  # character offset, 0-based
    end: int  # character offset just after the target
    line: int = 0  # 1-based


def classify_path(text: str) -> tuple[str, str | None] | None:
    """(type, extension) for a path-like string, or None when it is not a target."""
    path = text.split("?", 1)[0].split("#", 1)[0]
    if not path.strip("/") or not re.search(r"[A-Za-z]", path):
        return None
    first = path.split("/", 1)[0]
    if "/" in path and _HOST.fullmatch(first):
        return "url_no_scheme", None
    last = path.rstrip("/").rsplit("/", 1)[-1]
    ext = _EXTENSION.search(last)
    if ext and not path.endswith("/"):
        extension = ext.group(1).lower()
        if "/" in path or extension in FILE_EXTENSIONS:
            return "file", extension
    if path.startswith(_PATH_START) or path.count("/") >= 2:
        return "path", None
    if path.endswith("/") and len(path.rstrip("/")) > 2:  # a single folder, but not "w/"
        return "path", None
    return None


def find_targets(text: str | None) -> list[Target]:
    """Every URL, file, path, anchor and other URI in ``text``, in order of appearance."""
    if not text:
        return []
    found: list[Target] = []
    for u in find_urls(text):
        found.append(Target(u.url, "url", None, u.start, u.end))
    url_starts = [t.start for t in found]
    for m in OTHER_URI_PATTERN.finditer(text):
        uri = _trim(m.group())
        end = m.start() + len(uri)
        first_url = bisect.bisect_left(url_starts, m.start())
        if first_url < len(url_starts) and url_starts[first_url] < end:
            continue  # e.g. git+https://...: already counted as a url
        found.append(Target(uri, "other_uri", None, m.start(), end))

    # Paths inside a URL or URI (e.g. github.com/a/b.md) belong to that link, not to a path of their own.
    taken = sorted((t.start, t.end) for t in found)
    starts = [s for s, _ in taken]

    def inside_link(position: int) -> bool:
        i = bisect.bisect_right(starts, position) - 1
        return i >= 0 and taken[i][1] > position

    for m in ANCHOR_LINK_PATTERN.finditer(text):
        found.append(Target(m.group(1), "anchor", None, m.start(1), m.end(1)))
    for m in PATH_PATTERN.finditer(text):
        if inside_link(m.start()):
            continue
        candidate = _trim(m.group())
        kind = classify_path(candidate)
        if kind:
            found.append(Target(candidate, kind[0], kind[1], m.start(), m.start() + len(candidate)))

    # Line numbers, counted once through the text in order.
    found.sort(key=lambda t: t.start)
    numbered, line, scanned = [], 1, 0
    for t in found:
        line += text.count("\n", scanned, t.start)
        scanned = t.start
        numbered.append(Target(t.target, t.type, t.extension, t.start, t.end, line))
    return numbered


class TargetRecorder(Recorder):
    """Predicate for ``SkillsDB.filter()``: keeps skills that contain a target and records
    every target with the words written before it (one record per target).

    Saved columns: key columns, ``target_index`` (1, 2, ... within the skill), ``target``,
    ``target_type``, ``extension``, ``start_char``, ``end_char`` (0-based, end exclusive),
    ``line_number``, ``keywords`` (``urls.keyword`` of the ``words`` words before it),
    ``last_word`` (the word right before it), ``last_word_symbols`` and ``touches_target``.
    """

    _RESULT_TYPES = {
        "target_index": "BIGINT",
        "target": "VARCHAR",
        "target_type": "VARCHAR",
        "extension": "VARCHAR",
        "start_char": "BIGINT",
        "end_char": "BIGINT",
        "line_number": "BIGINT",
        "keywords": "VARCHAR[]",
        "last_word": "VARCHAR",
        "last_word_symbols": "VARCHAR",
        "touches_target": "BOOLEAN",
    }

    def __init__(
        self,
        *,
        words: int = 5,
        window_chars: int = 400,
        text_column: str = "content",
        key_columns: Sequence[str] = ("repo_full_name", "path"),
        results_path: str | Path | None = None,
    ) -> None:
        super().__init__(key_columns, results_path)
        self.words = words
        self.window_chars = window_chars
        self.text_column = text_column
        self.seen = 0  # skills checked
        self.kept = 0  # skills with at least one target
        self.targets = 0  # targets recorded

    def batch(self, rows: Sequence[Mapping[str, Any]]) -> list[bool]:
        if not rows:
            return []
        self._check_columns(rows[0], self.text_column)
        records, verdicts = [], []
        for row in rows:
            text = row[self.text_column] or ""
            targets = find_targets(text)
            verdicts.append(bool(targets))
            key = {col: row[col] for col in self.key_columns}
            for index, t in enumerate(targets, 1):
                before, touches = words_before(text, t.start, self.words, self.window_chars)
                last = before[-1] if before else None
                records.append(
                    {
                        **key,
                        "target_index": index,
                        "target": t.target,
                        "target_type": t.type,
                        "extension": t.extension,
                        "start_char": t.start,
                        "end_char": t.end,
                        "line_number": t.line,
                        "keywords": [k for k in map(keyword, before) if k],
                        "last_word": last,
                        "last_word_symbols": symbols(last) if last else "",
                        "touches_target": touches,
                    }
                )
        self._results.write(records)
        self.seen += len(rows)
        self.kept += sum(verdicts)
        self.targets += len(records)
        return verdicts
