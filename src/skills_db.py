"""DuckDB access to the agent-skills SQLite release: CRUD and Parquet export.

The SQLite file is ATTACHed through DuckDB's ``sqlite`` extension.

* Keyed CRUD (create / get / read / update / delete) is sent to SQLite with
  DuckDB's ``sqlite_query`` table function so it uses SQLite's primary-key
  indexes. DuckDB cannot push a WHERE clause down into an attached SQLite
  table, so ``UPDATE src.artifacts ... WHERE pk = ?`` would scan the whole
  44 GB file (~30 s per call); ``sqlite_query`` does the same lookup in ~1 ms.
  Writes use ``... RETURNING`` so each call hands back the affected rows.
* Bulk reads and the Parquet export go through DuckDB's own scanner.

The database is opened read-only unless ``read_only=False`` is passed, so the
release file cannot be modified by accident.

Example::

    with SkillsDB() as db:
        db.get("repos", "anthropics/skills")
        db.read("artifacts", {"repo_full_name": "anthropics/skills"}, limit=5).show()
        db.export_parquet()

    with SkillsDB(read_only=False) as db:
        run = db.create("mining_runs", {"artifact_type": "skill", "query": "q",
                                        "started_at": "2026-11-16T00:00:00Z"})
        db.update("mining_runs", run["run_id"], {"note": "manual run"})
        db.delete("mining_runs", run["run_id"])
"""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, NamedTuple, Sequence

import duckdb
from record_files import RecordWriter, records_query

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SQLITE_PATH = PROJECT_ROOT / "data" / "agent_skills_release.db"
DEFAULT_PARQUET_DIR = PROJECT_ROOT / "data" / "parquet"

ALIAS = "src"  # name the SQLite file is attached under; DuckDB SQL can use src.<table>

log = logging.getLogger(__name__)


def _ident(name: str) -> str:
    """Quote an identifier; the same syntax works in DuckDB and SQLite."""
    return '"' + name.replace('"', '""') + '"'


def _literal(text: str) -> str:
    """Quote a string literal for places DuckDB does not accept a parameter (ATTACH, COPY)."""
    return "'" + text.replace("'", "''") + "'"


def _to_param(value: Any) -> Any:
    """Normalise a Python value to one sqlite_query can bind (int, float, str, bytes or None)."""
    if isinstance(value, bool):  # SQLite has no boolean type; the dataset stores flags as 0/1
        return int(value)
    if value is None or isinstance(value, (int, float, str, bytes)):
        return value
    return str(value)


class _RowIds(NamedTuple):
    seen: int  # rows fetched in this batch
    kept: list  # ids of the rows every predicate accepted


def _placeholder(value: Any) -> str:
    """Typed placeholder: sqlite_query binds only BIGINT, DOUBLE, VARCHAR, BLOB and NULL,
    while DuckDB would type a small Python int as INTEGER."""
    if value is None:
        return "?"
    if isinstance(value, int):
        return "?::BIGINT"
    if isinstance(value, float):
        return "?::DOUBLE"
    if isinstance(value, bytes):
        return "?::BLOB"
    return "?::VARCHAR"


class SkillsDB:
    """CRUD over the agent-skills SQLite release, driven through DuckDB."""

    def __init__(
        self,
        sqlite_path: str | Path = DEFAULT_SQLITE_PATH,
        *,
        read_only: bool = True,
    ) -> None:
        self.sqlite_path = Path(sqlite_path).resolve()
        if not self.sqlite_path.is_file():
            raise FileNotFoundError(f"SQLite database not found: {self.sqlite_path}")
        self.read_only = read_only

        self.con = duckdb.connect()
        self.con.execute("INSTALL sqlite; LOAD sqlite;")
        options = "TYPE sqlite, READ_ONLY" if read_only else "TYPE sqlite"
        self.con.execute(f"ATTACH {_literal(str(self.sqlite_path))} AS {ALIAS} ({options})")

        self._columns: dict[str, dict[str, str]] = {}  # table -> {column: duckdb type}, in table order
        self._pks: dict[str, tuple[str, ...]] = {}
        self._load_schema()

    # ------------------------------------------------------------------ lifecycle

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> SkillsDB:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ schema

    def _load_schema(self) -> None:
        rows = self.con.execute(
            """
            SELECT table_name, column_name, data_type
            FROM information_schema.columns
            WHERE table_catalog = ?
            ORDER BY table_name, ordinal_position
            """,
            [ALIAS],
        ).fetchall()
        for table, column, dtype in rows:
            if not table.startswith("sqlite_"):  # skip SQLite internals such as sqlite_sequence
                self._columns.setdefault(table, {})[column] = dtype

        for table, pk_columns in self.con.execute(
            """
            SELECT table_name, constraint_column_names
            FROM duckdb_constraints()
            WHERE database_name = ? AND constraint_type = 'PRIMARY KEY'
            """,
            [ALIAS],
        ).fetchall():
            self._pks[table] = tuple(pk_columns)

    def tables(self) -> list[str]:
        return sorted(self._columns)

    def columns(self, table: str) -> list[str]:
        return list(self._table(table))

    def primary_key(self, table: str) -> tuple[str, ...]:
        self._table(table)
        if table not in self._pks:
            raise ValueError(f"Table {table!r} has no primary key")
        return self._pks[table]

    def count(self, table: str) -> int:
        """Row count, computed by SQLite (uses the smallest index, so it is fast)."""
        self._table(table)
        (n,) = self.con.execute(
            f"SELECT * FROM sqlite_query('{ALIAS}', ?)", [f"SELECT count(*) FROM {_ident(table)}"]
        ).fetchone()
        return int(n)

    def _table(self, table: str) -> dict[str, str]:
        try:
            return self._columns[table]
        except KeyError:
            raise ValueError(f"Unknown table {table!r}; expected one of {self.tables()}") from None

    def _check_columns(self, table: str, names: Iterable[str]) -> list[str]:
        known = self._table(table)
        names = list(names)
        unknown = [n for n in names if n not in known]
        if unknown:
            raise ValueError(f"Unknown column(s) for {table!r}: {unknown}")
        return names

    # ------------------------------------------------------------------ SQLite passthrough

    def _sqlite(
        self,
        table: str,
        sql: str,
        params: Sequence[Any] = (),
        columns: Sequence[str] | None = None,
    ) -> tuple[str, list[Any]]:
        """DuckDB SQL (and its parameters) that runs ``sql`` inside SQLite.

        ``sqlite_query`` returns every column as VARCHAR; the cast restores the
        types DuckDB's own scanner (and the Parquet files) use.
        """
        types = self._table(table)
        columns = list(columns or types)
        params = [_to_param(p) for p in params]
        select = ", ".join(f"CAST({_ident(c)} AS {types[c]}) AS {_ident(c)}" for c in columns)
        args = f", params = row({', '.join(map(_placeholder, params))})" if params else ""
        return f"SELECT {select} FROM sqlite_query('{ALIAS}', ?{args})", [sql, *params]

    def _fetch_dicts(self, table: str, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        # execute() runs the statement exactly once, which matters for the RETURNING writes.
        cursor = self.con.execute(*self._sqlite(table, sql, params))
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def _key_filter(self, table: str, key: Any) -> tuple[str, list[Any]]:
        """WHERE clause + params for a primary key given as a scalar, a sequence or a mapping."""
        pk = self.primary_key(table)
        if isinstance(key, Mapping):
            if set(key) != set(pk):
                raise ValueError(f"Key for {table!r} must have exactly the columns {list(pk)}")
            values = [key[c] for c in pk]
        elif isinstance(key, (str, bytes)) or not isinstance(key, Sequence):
            if len(pk) != 1:
                raise ValueError(f"Key for {table!r} is composite {list(pk)}; pass a tuple or a mapping")
            values = [key]
        else:
            values = list(key)
            if len(values) != len(pk):
                raise ValueError(f"Key for {table!r} needs {len(pk)} values {list(pk)}, got {len(values)}")
        return " AND ".join(f"{_ident(c)} = ?" for c in pk), values

    def _require_writable(self) -> None:
        if self.read_only:
            raise PermissionError("SkillsDB was opened read-only; pass read_only=False to modify the data")

    # ------------------------------------------------------------------ Create

    def create(self, table: str, row: Mapping[str, Any]) -> dict[str, Any]:
        """Insert one row and return it as stored, including generated keys (e.g. ``run_id``)."""
        self._require_writable()
        cols = self._check_columns(table, row)
        if not cols:
            raise ValueError("create() needs at least one column")
        sql = (
            f"INSERT INTO {_ident(table)} ({', '.join(map(_ident, cols))}) "
            f"VALUES ({', '.join('?' * len(cols))}) RETURNING *"
        )
        return self._fetch_dicts(table, sql, [row[c] for c in cols])[0]

    # ------------------------------------------------------------------ Read

    def get(self, table: str, key: Any) -> dict[str, Any] | None:
        """Fetch one row by primary key, or None if it does not exist.

        ``key`` is the value for a single-column key (``db.get("repos", "owner/name")``),
        or a tuple/mapping for composite keys (``db.get("artifacts", (repo, path))``).
        """
        where, params = self._key_filter(table, key)
        rows = self._fetch_dicts(table, f"SELECT * FROM {_ident(table)} WHERE {where}", params)
        return rows[0] if rows else None

    def read(
        self,
        table: str,
        where: Mapping[str, Any] | None = None,
        *,
        columns: Sequence[str] | None = None,
        order_by: str | Sequence[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> duckdb.DuckDBPyRelation:
        """Rows matching ``where`` (column == value, None matches NULL) as a DuckDB relation.

        ``order_by`` takes column names; prefix one with ``-`` for descending.
        The filter runs inside SQLite, so filtering on indexed columns
        (primary keys, ``artifacts.repo_full_name``, ``artifacts.file_sha``) is fast.
        Call ``.show()``, ``.fetchall()``, ``.df()`` etc. on the result.
        """
        sql, params, columns = self._select(table, where, columns, order_by, limit, offset)
        duck_sql, duck_params = self._sqlite(table, sql, params, columns)
        return self.con.sql(duck_sql, params=duck_params)

    def filter(
        self,
        source: str | Path,
        *predicates: Callable[[dict[str, Any]], bool],
        where: Mapping[str, Any] | None = None,
        columns: Sequence[str] | None = None,
        batch_size: int = 5_000,
    ) -> Iterator[dict[str, Any]]:
        """Stream ``source`` and yield the rows that every predicate accepts.

        ``source`` is a table of the SQLite database (``"artifacts"``) or a saved
        instance: a Parquet file, e.g. the output of an earlier ``save_filtered()``.
        That is how filters are chained: each stage reads the previous stage's file.

        A predicate is any callable that takes a row (a dict) and returns a bool,
        e.g. ``lambda r: (r["stars"] or 0) >= 100`` (NULLs arrive as None, so guard
        comparisons). Predicates run in the order given, and each sees only the
        rows the earlier ones kept, so put cheap checks first.

        An object with a ``batch(rows) -> list[bool]`` method is handed whole
        batches instead of single rows, which lets expensive checks run in
        parallel (see ``language.LanguageFilter``).

        ``where`` (column == value) and ``columns`` are applied by the database
        before any Python code. Rows are fetched ``batch_size`` at a time, so
        memory stays flat however large the source is.

            english = LanguageFilter(keep={"en"})
            for skill in db.filter("artifacts", lambda r: r["content"] is not None, english,
                                   where={"content_fetched": 1}):
                ...
        """
        for rows, _ in self._filtered_batches(source, predicates, where, columns, batch_size):
            yield from rows

    def save_filtered(
        self,
        source: str | Path,
        out_path: str | Path,
        *predicates: Callable[[dict[str, Any]], bool],
        where: Mapping[str, Any] | None = None,
        columns: Sequence[str] | None = None,
        batch_size: int = 5_000,
        overwrite: bool = False,
    ) -> Path:
        """Run ``filter()`` over ``source`` and save the kept rows as a new instance (Parquet).

        The instance holds every column of ``source`` for the kept rows (not only
        the streamed ``columns``), plus any fields the predicates added to the
        rows, such as ``detected_language_share`` from ``LanguageFilter``. Pass it
        as ``source`` to the next ``filter()`` / ``save_filtered()`` call.

        ``columns`` only limits what the predicates see (less data to stream).
        Skipped when ``out_path`` exists, unless ``overwrite=True``.
        """
        out_path = Path(out_path)
        if out_path.exists() and not overwrite:
            log.info("%s already exists, skipping", out_path)
            return out_path

        instance = self._instance_path(source)
        if instance is None:
            key = list(self.primary_key(str(source)))
            key_types = [self._table(str(source))[k] for k in key]
            base = self.columns(str(source))
            if columns is not None:  # the key identifies the kept rows, so it is always streamed
                columns = list(columns) + [k for k in key if k not in columns]
        else:
            key = ["file_row_number"]  # position in the Parquet file identifies the kept rows
            key_types = ["BIGINT"]
            base = list(self._parquet_schema(instance))

        # The kept rows' ids, plus any fields the predicates added, go to a JSON-lines
        # file batch by batch; DuckDB then joins them back to the full source rows.
        base_columns = set(base)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        kept_file = out_path.with_name(out_path.name + ".kept.jsonl")
        tmp = out_path.with_name(out_path.name + ".tmp")
        writer = RecordWriter(kept_file, dict(zip(key, key_types)))
        seen = 0
        started = time.perf_counter()
        try:
            for rows, row_ids in self._filtered_batches(source, predicates, where, columns, batch_size, row_ids=True):
                seen += row_ids.seen
                records = []
                for row, row_id in zip(rows, row_ids.kept):
                    record = dict(zip(key, row_id))
                    record.update((name, value) for name, value in row.items() if name not in base_columns)
                    records.append(record)
                writer.write(records)
            writer.close()

            schema = writer.schema()
            extras = [name for name in schema if name not in key]
            kept_sql, kept_params = records_query(kept_file, schema)
            self.con.execute(f"CREATE OR REPLACE TEMP TABLE _kept AS {kept_sql}", kept_params)
            added = "".join(f", k.{_ident(name)}" for name in extras)
            if instance is None:
                full = (
                    f"SELECT s.*{added} FROM {ALIAS}.{_ident(str(source))} s "
                    f"JOIN _kept k USING ({', '.join(map(_ident, key))})"
                )
            else:
                full = (
                    f"SELECT s.* EXCLUDE (file_row_number){added} "
                    f"FROM read_parquet({_literal(str(instance))}, file_row_number = true) s "
                    f"JOIN _kept k USING (file_row_number)"
                )
            self.con.execute("SET preserve_insertion_order = false")
            self.con.execute(f"COPY ({full}) TO {_literal(str(tmp))} (FORMAT parquet, COMPRESSION zstd)")
        finally:
            writer.close()
            self.con.execute("RESET preserve_insertion_order")
            self.con.execute("DROP TABLE IF EXISTS _kept")
            if kept_file.exists():
                kept_file.unlink()
        tmp.replace(out_path)
        kept = writer.written
        log.info(
            "saved %s of %s rows (%.1f%%) -> %s in %.0fs",
            f"{kept:,}",
            f"{seen:,}",
            100 * kept / seen if seen else 0,
            out_path,
            time.perf_counter() - started,
        )
        return out_path

    # ---- filter internals

    @staticmethod
    def _instance_path(source: str | Path) -> Path | None:
        """The Parquet path when ``source`` is a saved instance, None when it is a table name."""
        if isinstance(source, Path) or str(source).endswith(".parquet"):
            path = Path(source)
            if not path.is_file():
                raise FileNotFoundError(f"Instance not found: {path}")
            return path
        return None

    def _parquet_schema(self, path: Path) -> dict[str, str]:
        rows = self.con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]).fetchall()
        return {name: dtype for name, dtype, *_ in rows}

    def _source_query(
        self,
        source: str | Path,
        where: Mapping[str, Any] | None,
        columns: Sequence[str] | None,
        row_ids: bool,
    ) -> tuple[str, list[Any], list[str]]:
        """DuckDB query streaming ``source``; with ``row_ids`` a Parquet source also yields file_row_number last."""
        instance = self._instance_path(source)
        if instance is None:
            sql, params, columns = self._select(str(source), where, columns)
            duck_sql, duck_params = self._sqlite(str(source), sql, params, columns)
            return duck_sql, duck_params, columns

        schema = self._parquet_schema(instance)
        columns = list(columns or schema)
        unknown = [c for c in [*columns, *(where or {})] if c not in schema]
        if unknown:
            raise ValueError(f"Unknown column(s) for {instance.name}: {unknown}")
        select = ", ".join(map(_ident, columns)) + (", file_row_number" if row_ids else "")
        sql = f"SELECT {select} FROM read_parquet(?{', file_row_number = true' if row_ids else ''})"
        params: list[Any] = [str(instance)]
        if where:
            clauses = []
            for col, value in where.items():
                if value is None:
                    clauses.append(f"{_ident(col)} IS NULL")
                else:
                    clauses.append(f"{_ident(col)} = ?")
                    params.append(_to_param(value))
            sql += " WHERE " + " AND ".join(clauses)
        return sql, params, columns

    def _filtered_batches(
        self,
        source: str | Path,
        predicates: Sequence[Callable[[dict[str, Any]], bool]],
        where: Mapping[str, Any] | None,
        columns: Sequence[str] | None,
        batch_size: int,
        row_ids: bool = False,
    ) -> Iterator[tuple[list[dict[str, Any]], _RowIds]]:
        """Yield (kept rows, their row ids) per fetched batch.

        A row id is the primary-key tuple for a table and (file_row_number,) for a
        Parquet instance; ids are only collected when ``row_ids`` is set.
        """
        instance = self._instance_path(source)
        duck_sql, params, names = self._source_query(source, where, columns, row_ids and instance is not None)
        key = None if instance is not None or not row_ids else [names.index(k) for k in self.primary_key(str(source))]
        # A separate cursor, so the caller can run other queries while consuming the stream.
        cursor = self.con.cursor()
        try:
            cursor.execute(duck_sql, params)
            while True:
                chunk = cursor.fetchmany(batch_size)
                if not chunk:
                    break
                if not row_ids:
                    ids: list[tuple[Any, ...]] = []
                    rows = [dict(zip(names, values)) for values in chunk]
                elif instance is not None:  # file_row_number is the last column
                    ids = [(values[-1],) for values in chunk]
                    rows = [dict(zip(names, values[:-1])) for values in chunk]
                else:
                    ids = [tuple(values[i] for i in key) for values in chunk]
                    rows = [dict(zip(names, values)) for values in chunk]
                fetched = len(chunk)
                for predicate in predicates:
                    if not rows:
                        break
                    batch = getattr(predicate, "batch", None)
                    verdicts = list(batch(rows)) if batch else [predicate(row) for row in rows]
                    if len(verdicts) != len(rows):
                        raise ValueError(f"{predicate!r}.batch() returned {len(verdicts)} results for {len(rows)} rows")
                    rows = [row for row, ok in zip(rows, verdicts) if ok]
                    if row_ids:
                        ids = [row_id for row_id, ok in zip(ids, verdicts) if ok]
                yield rows, _RowIds(fetched, ids)
        finally:
            cursor.close()

    def _select(
        self,
        table: str,
        where: Mapping[str, Any] | None = None,
        columns: Sequence[str] | None = None,
        order_by: str | Sequence[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> tuple[str, list[Any], list[str]]:
        """SQLite SELECT for read()/filter(), with every identifier validated against the schema."""
        columns = self._check_columns(table, columns or self._table(table))
        sql = f"SELECT {', '.join(map(_ident, columns))} FROM {_ident(table)}"
        params: list[Any] = []

        if where:
            clauses = []
            for col in self._check_columns(table, where):
                if where[col] is None:
                    clauses.append(f"{_ident(col)} IS NULL")
                else:
                    clauses.append(f"{_ident(col)} = ?")
                    params.append(where[col])
            sql += " WHERE " + " AND ".join(clauses)

        if order_by:
            terms = [order_by] if isinstance(order_by, str) else list(order_by)
            names = self._check_columns(table, (t.lstrip("-") for t in terms))
            sql += " ORDER BY " + ", ".join(
                _ident(n) + (" DESC" if t.startswith("-") else "") for t, n in zip(terms, names)
            )
        if limit is not None or offset is not None:
            sql += " LIMIT ? OFFSET ?"
            params += [-1 if limit is None else int(limit), int(offset or 0)]
        return sql, params, columns

    def sql(self, query: str, params: Sequence[Any] | None = None) -> duckdb.DuckDBPyRelation:
        """Arbitrary DuckDB SQL; SQLite tables are ``src.<table>``.

        Fine for aggregations and joins. Avoid selective WHERE filters on the
        large tables here: they scan the whole file, so use read()/get() or the
        Parquet files instead.
        """
        return self.con.sql(query, params=params)

    # ------------------------------------------------------------------ Update

    def update(self, table: str, key: Any, values: Mapping[str, Any]) -> dict[str, Any] | None:
        """Set ``values`` on the row with primary key ``key``; return the updated row, or None if absent."""
        self._require_writable()
        cols = self._check_columns(table, values)
        if not cols:
            raise ValueError("update() needs at least one column to set")
        where, key_params = self._key_filter(table, key)
        sql = (
            f"UPDATE {_ident(table)} SET {', '.join(f'{_ident(c)} = ?' for c in cols)} "
            f"WHERE {where} RETURNING *"
        )
        rows = self._fetch_dicts(table, sql, [*(values[c] for c in cols), *key_params])
        return rows[0] if rows else None

    # ------------------------------------------------------------------ Delete

    def delete(self, table: str, key: Any) -> bool:
        """Delete the row with primary key ``key``; return whether a row was deleted."""
        self._require_writable()
        where, params = self._key_filter(table, key)
        sql = f"DELETE FROM {_ident(table)} WHERE {where} RETURNING *"
        return bool(self._fetch_dicts(table, sql, params))

    # ------------------------------------------------------------------ Parquet

    def export_parquet(
        self,
        out_dir: str | Path = DEFAULT_PARQUET_DIR,
        tables: Iterable[str] | None = None,
        *,
        overwrite: bool = False,
    ) -> dict[str, Path]:
        """Write each table to ``<out_dir>/<table>.parquet`` (zstd); return table -> path.

        Existing files are kept unless ``overwrite=True``. Each file is written to
        a ``.tmp`` name and renamed when complete, so an interrupted export never
        leaves a truncated file that looks finished.
        """
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        written: dict[str, Path] = {}

        # Lets DuckDB stream rows straight to disk instead of buffering to keep
        # SQLite's row order; that order carries no meaning in this dataset.
        self.con.execute("SET preserve_insertion_order = false")
        try:
            for table in tables or self.tables():
                self._table(table)
                target = out_dir / f"{table}.parquet"
                written[table] = target
                if target.exists() and not overwrite:
                    log.info("%s: %s already exists, skipping", table, target)
                    continue

                tmp = target.with_name(target.name + ".tmp")
                log.info("%s: exporting %s rows -> %s", table, f"{self.count(table):,}", target)
                started = time.perf_counter()
                self.con.execute(
                    f"COPY (SELECT * FROM {ALIAS}.{_ident(table)}) TO {_literal(str(tmp))} "
                    "(FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE_BYTES '128MB')"
                )
                tmp.replace(target)
                log.info(
                    "%s: done in %.0fs, %.1f MB",
                    table,
                    time.perf_counter() - started,
                    target.stat().st_size / 1e6,
                )
        finally:
            self.con.execute("RESET preserve_insertion_order")
        return written

    def parquet_path(self, table: str, parquet_dir: str | Path = DEFAULT_PARQUET_DIR) -> Path:
        self._table(table)
        path = Path(parquet_dir) / f"{table}.parquet"
        if not path.is_file():
            raise FileNotFoundError(f"{path} not found; run export_parquet() first")
        return path

    def parquet(self, table: str, parquet_dir: str | Path = DEFAULT_PARQUET_DIR) -> duckdb.DuckDBPyRelation:
        """The exported Parquet file for ``table`` as a DuckDB relation."""
        return self.con.read_parquet(str(self.parquet_path(table, parquet_dir)))

    def preview(
        self,
        table: str,
        n: int = 10,
        *,
        parquet_dir: str | Path = DEFAULT_PARQUET_DIR,
        max_col_width: int = 32,
    ) -> None:
        """Print the first ``n`` rows of ``table``'s Parquet file with every column visible.

        Tables wider than the terminal are split into blocks of columns, each
        repeating the primary key so rows can be matched up across blocks.
        """
        source = f"read_parquet({_literal(str(self.parquet_path(table, parquet_dir)))})"
        # Materialise the rows once so every block shows the same rows.
        self.con.execute(f"CREATE OR REPLACE TEMP TABLE _preview AS SELECT * FROM {source} LIMIT {int(n)}")
        try:
            rows = self.con.table("_preview")
            data = rows.fetchall()
            types = [str(t) for t in rows.types]

            # Rendered width of each column: its widest cell/header/type, capped, plus borders.
            widths = {
                name: min(
                    max([len(name), len(types[i])] + [len(str(r[i])) if r[i] is not None else 4 for r in data]),
                    max_col_width,
                )
                + 3
                for i, name in enumerate(rows.columns)
            }
            term = shutil.get_terminal_size((200, 24)).columns
            key = [c for c in self._pks.get(table, ()) if c in widths]
            key_width = sum(widths[c] for c in key)

            blocks: list[list[str]] = [[]]
            used = key_width
            for col in rows.columns:
                if col in key:
                    continue
                if blocks[-1] and used + widths[col] > term - 2:
                    blocks.append([])
                    used = key_width
                blocks[-1].append(col)
                used += widths[col]

            (total,) = self.con.execute(f"SELECT count(*) FROM {source}").fetchone()
            print(f"\n=== {table}: first {len(data)} of {total:,} rows, {len(rows.columns)} columns ===")
            for block in blocks:
                rows.select(*map(_ident, key + block)).show(max_width=term, max_col_width=max_col_width)
        finally:
            self.con.execute("DROP TABLE IF EXISTS _preview")
