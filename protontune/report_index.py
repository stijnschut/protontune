"""Persistent per-game index for flat ProtonDB dumps."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import fields
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from protontune.models import ProtonDBReport

_VERSION = 2
_FIELDS = tuple(f.name for f in fields(ProtonDBReport))


class ReportIndexError(Exception):
    """The persistent index is missing, stale, or unreadable."""


def metadata_for(source: Path, signature: tuple) -> str:
    return json.dumps({
        "version": _VERSION,
        "source": str(source.absolute()),
        "signature": list(signature),
    }, sort_keys=True)


_COLUMNS = ", ".join(_FIELDS)
_SCALARS = (str, int, float, type(None))


def _encode(app_id: str, report: ProtonDBReport) -> tuple:
    data = report.__dict__
    values = [data[name] for name in _FIELDS]
    reported_at = data["reported_at"]
    if isinstance(reported_at, datetime):
        values[_FIELDS.index("reported_at")] = reported_at.isoformat()
    if all(type(value) in _SCALARS for value in values):
        return (app_id, None, *values)
    encoded = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return (app_id, encoded, *([None] * len(_FIELDS)))


def _decode(row: tuple) -> ProtonDBReport:
    encoded, *row_values = row
    if encoded is not None:
        row_values = json.loads(encoded)
    values = dict(zip(_FIELDS, row_values, strict=True))
    if isinstance(values.get("reported_at"), str):
        values["reported_at"] = datetime.fromisoformat(values["reported_at"])
    return ProtonDBReport(**values)


def read_metadata(path: Path) -> Optional[str]:
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT value FROM metadata WHERE key = 'source'").fetchone()
            return row[0] if row else None
    except (sqlite3.Error, OSError, ValueError):
        return None


class PersistentIndex:
    """Read reports for individual games from an existing index."""

    def __init__(self, path: Path, expected: str):
        self.path = path
        self.expected = expected
        self.games: dict[str, list[ProtonDBReport]] = {}

    def load(self, app_id: str) -> list[ProtonDBReport]:
        if app_id in self.games:
            return self.games[app_id]
        try:
            uri = self.path.absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                db.execute("BEGIN")
                meta = db.execute(
                    "SELECT value FROM metadata WHERE key = 'source'"
                ).fetchone()
                if not meta or meta[0] != self.expected:
                    raise ReportIndexError("Persistent index does not match the dump.")
                rows = db.execute(
                    f"SELECT encoded, {_COLUMNS} FROM reports WHERE lookup_id = ? ORDER BY rowid",
                    (app_id,),
                ).fetchall()
            reports = [_decode(row) for row in rows]
        except (sqlite3.Error, OSError, ValueError, TypeError) as e:
            raise ReportIndexError(str(e)) from e
        self.games[app_id] = reports
        return reports


def write_index(
    path: Path,
    expected: str,
    reports: Iterable[tuple[str, ProtonDBReport]],
    source: Path,
    signature: tuple,
) -> None:
    """Build an index in a temporary file and atomically replace the old one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".protondb-index-", suffix=".tmp", dir=path.parent)
    os.close(fd)
    temp = Path(name)
    try:
        placeholders = ", ".join("?" for _ in range(len(_FIELDS) + 2))
        insert = f"INSERT INTO reports VALUES ({placeholders})"
        with closing(sqlite3.connect(temp)) as db:
            db.execute("PRAGMA journal_mode=OFF")
            db.execute("PRAGMA synchronous=OFF")
            db.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute(
                f"CREATE TABLE reports (lookup_id TEXT NOT NULL, encoded TEXT, {_COLUMNS})"
            )
            batch = []
            for app_id, report in reports:
                batch.append(_encode(app_id, report))
                if len(batch) >= 5000:
                    db.executemany(insert, batch)
                    batch.clear()
            if batch:
                db.executemany(insert, batch)
            db.execute("CREATE INDEX reports_app_id ON reports(lookup_id)")
            db.execute("INSERT INTO metadata VALUES ('source', ?)", (expected,))
            db.commit()

        st = source.stat()
        current = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
        if current != signature:
            raise OSError("ProtonDB dump changed while its index was being built.")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
