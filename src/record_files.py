"""JSON-lines record files: how large numbers of Python rows reach DuckDB.

Passing millions of values to DuckDB as query parameters is slow and memory-hungry
(it stalled saving 1.88M language results and pushed the machine into swap).
Instead, rows are appended to a newline-delimited JSON file batch by batch and
read back with DuckDB's read_json: linear time, flat memory, and the file keeps
what was done if the process stops early.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping

_DUCKDB_TYPES = {bool: "BOOLEAN", int: "BIGINT", float: "DOUBLE", str: "VARCHAR"}


def _duckdb_type(value: Any) -> str:
    return _DUCKDB_TYPES.get(type(value), "VARCHAR")


def _merge_types(old: str, new: str) -> str:
    if old == new:
        return old
    if {old, new} == {"BIGINT", "DOUBLE"}:
        return "DOUBLE"
    return "VARCHAR"


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _drop_partial_line(path: Path) -> None:
    """Truncate the file after its last newline, dropping a line cut off mid-write."""
    with open(path, "rb+") as f:
        end = f.seek(0, 2)
        if end == 0:
            return
        f.seek(end - 1)
        if f.read(1) == b"\n":
            return
        pos = end
        while pos > 0:
            start = max(0, pos - (1 << 16))
            f.seek(start)
            newline = f.read(pos - start).rfind(b"\n")
            if newline != -1:
                f.truncate(start + newline + 1)
                return
            pos = start
        f.truncate(0)


class RecordWriter:
    """Append dict rows to a JSON-lines file and track a DuckDB type for each field.

    ``types`` fixes the order of known fields and, where the value is not None,
    their type; other fields get the type of their first non-null value. With
    ``append=True`` an existing file is continued (a line cut off by a crash is
    dropped first); otherwise it is overwritten.
    """

    def __init__(self, path: str | Path, types: Mapping[str, str | None] | None = None, *, append: bool = False) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._types: dict[str, str | None] = dict(types or {})
        self._fixed = {name for name, t in self._types.items() if t}
        if append and self.path.exists():
            _drop_partial_line(self.path)
        self._file = open(self.path, "a" if append else "w", encoding="utf-8")
        self.written = 0  # rows written by this writer (not counting earlier appends)

    def write(self, records: Iterable[Mapping[str, Any]]) -> None:
        types, fixed, lines = self._types, self._fixed, []
        for record in records:
            for name, value in record.items():
                if name in fixed:
                    continue
                if value is None:
                    types.setdefault(name, None)
                    continue
                old = types.get(name)
                types[name] = _duckdb_type(value) if old is None else _merge_types(old, _duckdb_type(value))
            lines.append(json.dumps(record, ensure_ascii=False, default=str))
        if lines:
            self._file.write("\n".join(lines) + "\n")
            self._file.flush()  # each batch is on disk before the next one starts
            self.written += len(lines)

    def schema(self) -> dict[str, str]:
        """Field -> DuckDB type, in first-seen order (VARCHAR when only nulls were seen)."""
        return {name: t or "VARCHAR" for name, t in self._types.items()}

    def close(self) -> None:
        if not self._file.closed:
            self._file.close()


def records_query(path: str | Path, schema: Mapping[str, str]) -> tuple[str, list[Any]]:
    """A SELECT over a JSON-lines record file, typed by ``schema``, and its parameters.

    Fields in the file that are not in ``schema`` are ignored; missing ones are NULL.
    """
    if not schema:
        raise ValueError("records_query needs at least one column")
    path = Path(path)
    if not path.exists() or path.stat().st_size == 0:
        columns = ", ".join(f"NULL::{t} AS {_ident(name)}" for name, t in schema.items())
        return f"SELECT {columns} LIMIT 0", []
    columns = ", ".join(f"{_literal(name)}: {_literal(t)}" for name, t in schema.items())
    return f"SELECT * FROM read_json(?, format = 'newline_delimited', columns = {{{columns}}})", [str(path)]
