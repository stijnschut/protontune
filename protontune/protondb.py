"""ProtonDB data handling for ProtonTune.

Supports multiple data sources:
1. Local data dump: CSV or JSON files placed in the data directory
2. GitHub data dump: automatic download and extraction of the official
   ProtonDB data dump from github.com/bdefore/protondb-data (ODbL-licensed)
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from protontune.models import ProtonDBReport
from protontune.report_index import (
    PersistentIndex,
    ReportIndexError,
    metadata_for,
    read_metadata,
    write_index,
)
from protontune.utils import atomic_write, ensure_config_dir

# Default data directory within the package
_DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"

# User-data directory where the downloaded dump can be placed
_USER_DATA_DIR = Path.home() / ".config" / "steam-proton-optimizer" / "data"

# GitHub repo for data dumps
_GITHUB_REPO = "https://github.com/bdefore/protondb-data"
_GITHUB_RAW = "https://raw.githubusercontent.com/bdefore/protondb-data/master"
_GITHUB_API = "https://api.github.com/repos/bdefore/protondb-data/git/trees/master?recursive=1"


def _data_dirs() -> list[Path]:
    """Return data directories to search, in priority order."""
    _USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    return [_USER_DATA_DIR, _DEFAULT_DATA_DIR]


def _read_manifest(data_dir: Path) -> dict:
    try:
        data = json.loads((data_dir / ".extracted.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _dump_date(path: Path) -> float:
    """Return the date represented by a dump, falling back to file timestamps."""
    parsed = _parse_dump_date(path.name)
    if parsed != (0, 0, 0):
        try:
            return datetime(*parsed).timestamp()
        except (ValueError, OverflowError, OSError):
            pass

    data_dir = path.parent
    manifest = _read_manifest(data_dir)
    sources = manifest.get("file_sources")
    if isinstance(sources, dict):
        matching = [
            source for name, source in sources.items()
            if isinstance(name, str) and (
                name.startswith(path.name + "/") if path.is_dir() else name == path.name
            )
        ]
        dates = [
            _parse_dump_date(str(source).rsplit("/", 1)[-1])
            for source in matching
        ]
        dates = [date for date in dates if date != (0, 0, 0)]
        if dates:
            try:
                return datetime(*max(dates)).timestamp()
            except (ValueError, OverflowError, OSError):
                pass
        try:
            return _file_date(path)
        except OSError:
            return 0.0

    files = manifest.get("files", [])
    if isinstance(files, list):
        belongs = (
            any(isinstance(f, str) and f.startswith(path.name + "/") for f in files)
            if path.is_dir() else path.name in files
        )
        if belongs:
            source = str(manifest.get("source", "")).rsplit("/", 1)[-1]
            parsed = _parse_dump_date(source)
            if parsed != (0, 0, 0):
                try:
                    return datetime(*parsed).timestamp()
                except (ValueError, OverflowError, OSError):
                    pass

    try:
        return _file_date(path)
    except OSError:
        return 0.0


def _file_date(path: Path) -> float:
    if path.is_dir():
        times = [p.stat().st_mtime for p in path.glob("*.json") if p.is_file()]
        if times:
            return max(times)
    return path.stat().st_mtime


def find_dump_file() -> Optional[Path]:
    """Locate the newest extracted ProtonDB dump on disk.

    The user data directory takes precedence over the bundled data directory.
    Within a directory, flat files and per-game report directories are compared
    by date. Unextracted archives are returned only if no extracted data exists.
    """
    for data_dir in _data_dirs():
        if not data_dir.exists():
            continue

        candidates: list[Path] = []
        reports_dir = data_dir / "reports"
        if reports_dir.is_dir() and any(reports_dir.glob("*.json")):
            candidates.append(reports_dir)

        for pattern in ("reports_*.json", "protondb_data*.csv",
                        "protondb_data*.json", "protondb-reports*.csv",
                        "protondb-reports*.json"):
            candidates.extend(p for p in data_dir.glob(pattern) if p.is_file())

        if candidates:
            return max(candidates, key=lambda p: (_dump_date(p), p.stat().st_mtime, p.name))

        archives = [p for p in data_dir.glob("*.tar.gz") if p.is_file()]
        if archives:
            return max(archives, key=lambda p: (_dump_date(p), p.name))

    return None


def get_dump_info() -> Optional[dict]:
    """Return metadata about the found dump file, or None."""
    path = find_dump_file()
    if not path:
        return None

    if path.is_dir():
        files = [p for p in path.rglob("*") if p.is_file()]
        return {
            "path": str(path),
            "size_mb": round(sum(p.stat().st_size for p in files) / (1024 * 1024), 2),
            "modified": datetime.fromtimestamp(_dump_date(path)).strftime("%Y-%m-%d"),
            "format": "directory (extracted reports)",
            "games": len(list(path.glob("*.json"))),
        }
    else:
        info = {
            "path": str(path),
            "size_mb": round(path.stat().st_size / (1024 * 1024), 2),
            "modified": datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d"),
        }
    if path.suffix == ".gz":
        info["format"] = "tar.gz (archive — needs extraction)"
    else:
        info["format"] = path.suffix[1:] if path.suffix else "unknown"
        # For the flat reports_*.json format, count games by scanning the file
        if path.name.startswith("reports_") and path.suffix == ".json":
            info["format"] = "flat JSON (PII-removed dump)"
            info["note"] = "Use option 5 to verify or re-download"

    return info


def is_dump_stale(days: int = 90) -> bool:
    """Check whether the local ProtonDB data dump is older than `days`.

    Returns True if the data is missing or older than the threshold.
    """
    path = find_dump_file()
    if not path:
        return True

    age = datetime.now() - datetime.fromtimestamp(_dump_date(path))
    return age.days > days


def get_dump_age_days() -> Optional[int]:
    """Return how many days old the ProtonDB dump is, or None if missing."""
    path = find_dump_file()
    if not path:
        return None
    age = datetime.now() - datetime.fromtimestamp(_dump_date(path))
    return age.days


def list_dump_files() -> list[Path]:
    """List all data dump files in the user data directory.

    Includes JSON, CSV, tar.gz, and .extracted.json manifest files.
    """
    result: list[Path] = []
    if not _USER_DATA_DIR.exists():
        return result

    for pattern in ("reports_*.json", "*.tar.gz", "protondb_data*.csv",
                    "protondb_data*.json"):
        for f in sorted(_USER_DATA_DIR.glob(pattern)):
            result.append(f)
    return result


def delete_dump_file(path: Path) -> bool:
    """Delete a data dump file and its associated metadata.

    Also removes .extracted.json if it references the deleted file.
    """
    try:
        path.unlink(missing_ok=True)
        clear_cache()
        index_path = _index_path()
        metadata = read_metadata(index_path) if index_path.is_file() else None
        if metadata:
            try:
                indexed_source = json.loads(metadata).get("source")
            except (ValueError, AttributeError):
                indexed_source = None
            if indexed_source == str(path.absolute()):
                index_path.unlink(missing_ok=True)
        # Clean up manifest if it references this file
        manifest = _USER_DATA_DIR / ".extracted.json"
        if manifest.exists():
            try:
                data = json.loads(manifest.read_text())
                if not isinstance(data, dict):
                    return True
                files = data.get("files", [])
                rel_name = path.name
                changed = False
                if isinstance(files, list) and rel_name in files:
                    data["files"] = [f for f in files if f != rel_name]
                    changed = True
                sources = data.get("file_sources")
                if isinstance(sources, dict) and rel_name in sources:
                    del sources[rel_name]
                    changed = True
                if changed:
                    atomic_write(manifest, json.dumps(data, indent=2))
            except (json.JSONDecodeError, OSError):
                pass
        return True
    except OSError:
        return False


def load_reports_for_game(app_id: str) -> list[ProtonDBReport]:
    """Load all ProtonDB reports for a specific AppID from the local dump.

    Supports:
    - Extracted reports/ directory (from GitHub tar.gz, per-game JSON files)
    - reports_*.json flat file (the PII-removed GitHub dump)
    - Flat CSV files (legacy)
    - Flat JSON files (legacy)

    Returns an empty list if no dump file is found or the AppID
    has no matching reports.
    """
    global _cache
    dump_path = find_dump_file()
    if not dump_path:
        _cache = None
        return []

    app_id = str(app_id)
    # Directory of extracted JSON reports (from tar.gz -> reports/*.json)
    if dump_path.is_dir():
        game_file = dump_path / f"{app_id}.json"
        if not game_file.is_file():
            return []
        source = game_file
    else:
        source = dump_path

    try:
        st = source.stat()
        signature = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    except OSError as e:
        print(f"Warning: failed to read ProtonDB dump: {e}")
        return []

    if dump_path.is_dir():
        cached = _directory_cache.get(source)
        if cached and cached[0] == signature:
            return cached[1]
        reports = _load_reports_from_json_file(source)
        _directory_cache[source] = (signature, reports)
        return reports

    if _cache and _cache[0] == source and _cache[1] == signature:
        cached_index = _cache[2]
        if isinstance(cached_index, PersistentIndex):
            try:
                return cached_index.load(app_id)
            except ReportIndexError:
                pass  # Rebuild a missing or damaged index.
        else:
            return cached_index.get(app_id, [])

    _cache = None  # Release the previous dump before loading another one.
    suffix = dump_path.suffix.lower()
    if suffix == ".gz":
        return []

    index_path = _index_path()
    expected = metadata_for(source, signature)
    if index_path.is_file():
        persistent = PersistentIndex(index_path, expected)
        try:
            reports = persistent.load(app_id)
            _cache = (source, signature, persistent)
            return reports
        except ReportIndexError:
            pass

    index: dict[str, list[ProtonDBReport]] = {}
    try:
        write_index(index_path, expected, _iter_dump_reports(dump_path), source, signature)
        persistent = PersistentIndex(index_path, expected)
        reports = persistent.load(app_id)
        _cache = (source, signature, persistent)
        return reports
    except (sqlite3.Error, ReportIndexError) as e:
        print(f"Warning: failed to save ProtonDB index: {e}")
    except OSError as e:
        # A missing or unreadable source is reported by the fallback loader.
        if dump_path.is_file():
            print(f"Warning: failed to save ProtonDB index: {e}")
    except (ValueError, csv.Error, AttributeError, TypeError) as e:
        print(f"Warning: failed to read ProtonDB dump: {e}")
        _cache = (source, signature, {})
        return []

    try:
        for entry_id, report in _iter_dump_reports(dump_path):
            index.setdefault(entry_id, []).append(report)
    except (OSError, ValueError, csv.Error, AttributeError, TypeError) as e:
        print(f"Warning: failed to read ProtonDB dump: {e}")
        index = {}

    _cache = (source, signature, index)
    return index.get(app_id, [])


def _index_path() -> Path:
    return _USER_DATA_DIR / ".protondb-index.sqlite3"


def _iter_dump_reports(dump_path: Path):
    suffix = dump_path.suffix.lower()
    if suffix == ".csv":
        with dump_path.open("r", encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                row_id = (row.get("app_id", "") or row.get("steam_id", "") or "").strip()
                report = _row_to_report(row)
                if report:
                    yield row_id, _compact(report)
    elif suffix == ".json":
        flat = dump_path.name.startswith("reports_")
        for entry_id, entry in _iter_json_entries(dump_path, flat):
            if flat:
                report = _parse_legacy_report(entry, entry_id, compact=True)
            else:
                report = _parse_json_report(entry, entry_id)
            if report:
                yield entry_id, _compact(report)


_cache = None
_directory_cache: dict[Path, tuple] = {}


def clear_cache() -> None:
    """Discard cached reports after downloading or deleting data."""
    global _cache
    _cache = None
    _directory_cache.clear()


def _compact(report: ProtonDBReport) -> ProtonDBReport:
    """Discard report text that recommendations do not use."""
    report.system_info = None
    report.comments = None
    report.author = ""
    return report


def _iter_array(f):
    """Yield elements of a JSON array without loading the entire file."""
    decoder = json.JSONDecoder()
    buffer = ""
    pos = 0
    eof = False

    def fill() -> None:
        nonlocal buffer, pos, eof
        chunk = f.read(1024 * 1024)
        buffer = buffer[pos:] + chunk
        pos = 0
        if not chunk:
            eof = True

    def skip_space() -> None:
        nonlocal pos
        while True:
            while pos < len(buffer) and buffer[pos].isspace():
                pos += 1
            if pos < len(buffer) or eof:
                return
            fill()

    fill()
    if buffer.startswith("\ufeff"):
        pos = 1
    skip_space()
    if pos >= len(buffer) or buffer[pos] != "[":
        raise ValueError("Expected a JSON array.")
    pos += 1
    first = True
    while True:
        skip_space()
        if pos >= len(buffer):
            raise ValueError("Unexpected end of JSON array.")
        if buffer[pos] == "]":
            pos += 1
            skip_space()
            if pos < len(buffer):
                raise ValueError("Unexpected data after JSON array.")
            return
        if not first:
            if buffer[pos] != ",":
                raise ValueError("Expected a comma in JSON array.")
            pos += 1
            skip_space()
            if pos < len(buffer) and buffer[pos] == "]":
                raise ValueError("Unexpected trailing comma in JSON array.")
        first = False

        while True:
            try:
                value, end = decoder.raw_decode(buffer, pos)
                # A number at the end of a chunk may be incomplete.
                if end == len(buffer) and not eof:
                    raise json.JSONDecodeError("Incomplete value", buffer, pos)
                pos = end
                break
            except json.JSONDecodeError:
                if eof:
                    raise
                # Append another chunk while retaining the current buffer.
                chunk = f.read(1024 * 1024)
                if chunk:
                    buffer += chunk
                else:
                    eof = True
        yield value
        if pos >= 1024 * 1024:
            buffer = buffer[pos:]
            pos = 0


def _iter_json_entries(path: Path, flat: bool):
    with path.open("r", encoding="utf-8", errors="replace") as f:
        first = f.read(1)
        while first and first.isspace():
            first = f.read(1)
        f.seek(0)

        if first == "[":
            for entry in _iter_array(f):
                if not isinstance(entry, dict):
                    continue
                if flat:
                    app = entry.get("app") or {}
                    steam = app.get("steam") or {} if isinstance(app, dict) else {}
                    entry_id = (
                        (steam.get("appId", "") if isinstance(steam, dict) else "")
                        or entry.get("steamId", "")
                        or ""
                    )
                else:
                    entry_id = entry.get("app_id", "")
                yield str(entry_id), entry
        elif not flat:
            data = json.load(f)
            if isinstance(data, dict):
                for entry_id, entries in data.items():
                    if isinstance(entries, list):
                        for entry in entries:
                            if isinstance(entry, dict):
                                yield str(entry_id), entry


# ─── GitHub Dump Download & Extraction ────────────────────────────────────

def _get_latest_dump_url() -> Optional[str]:
    """Find the URL of the latest ProtonDB data dump on GitHub."""
    dumps = list_available_dumps()
    if dumps:
        return dumps[0]["url"]
    return None


def list_available_dumps() -> list[dict]:
    """List all available data dump archives from the GitHub repo, sorted newest-first."""
    global last_download_error
    last_download_error = None
    try:
        import urllib.request
        req = urllib.request.Request(_GITHUB_API)
        req.add_header("User-Agent", "ProtonTune/0.1")
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())

        archives = []
        for entry in data.get("tree", []):
            path = entry.get("path", "")
            if path.startswith("reports/") and path.endswith(".tar.gz"):
                name = path.split("/")[-1]
                size_mb = round(entry.get("size", 0) / (1024 * 1024), 2)
                date_key = _parse_dump_date(name)
                archives.append({
                    "name": name,
                    "size_mb": size_mb,
                    "url": f"{_GITHUB_REPO}/raw/master/{path}",
                    "date_key": date_key,
                })

        # Sort by date descending (newest first)
        archives.sort(key=lambda a: a["date_key"], reverse=True)
        return archives
    except Exception as e:
        last_download_error = f"{type(e).__name__}: {e}"
        return []


_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _parse_dump_date(name: str) -> tuple[int, int, int]:
    """Extract a sortable date tuple (year, month, day) from a dump filename.

    Handles formats like:
        reports_jan1_2026.tar.gz  -> (2026, 1, 1)
        reports_sep5_2020.tar.gz  -> (2020, 9, 5)
        reports_apr3_2024.tar.gz  -> (2024, 4, 3)
    """
    import re
    match = re.match(r"reports_([a-z]+)(\d+)_(\d+)", name)
    if not match:
        return (0, 0, 0)
    month_str = match.group(1).lower()
    day = int(match.group(2))
    year = int(match.group(3))
    month = _MONTH_MAP.get(month_str, 0)
    return (year, month, day)


last_download_error: Optional[str] = None


def _safe_extract(tar: tarfile.TarFile, dest_dir: Path) -> list[str]:
    """Extract regular files and directories safely on every supported Python."""
    import shutil

    dest_dir.mkdir(parents=True, exist_ok=True)
    root = dest_dir.resolve()
    extracted: list[str] = []

    # Validate the whole archive before installing any of its contents.
    members = tar.getmembers()
    for member in members:
        name = Path(member.name)
        target = dest_dir / name
        if name.is_absolute() or ".." in name.parts:
            raise tarfile.TarError(f"Unsafe path in archive: {member.name}")
        resolved = target.resolve()
        if resolved != root and root not in resolved.parents:
            raise tarfile.TarError(f"Unsafe path in archive: {member.name}")
        if not (member.isfile() or member.isdir()):
            raise tarfile.TarError(f"Unsupported entry in archive: {member.name}")
        current = dest_dir
        for part in name.parts:
            current = current / part
            if current.is_symlink():
                raise tarfile.TarError(f"Archive path crosses a symbolic link: {member.name}")

    with tempfile.TemporaryDirectory(prefix=".extract-", dir=dest_dir) as staging:
        stage = Path(staging)
        for member in members:
            relative = Path(member.name)
            if relative == Path("."):
                continue
            target = stage / relative
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise tarfile.TarError(f"Cannot read archive entry: {member.name}")
            with source, target.open("wb") as out:
                shutil.copyfileobj(source, out, length=1024 * 1024)
            extracted.append(relative.as_posix())

        for relative_name in extracted:
            target = dest_dir / relative_name
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(stage / relative_name, target)
    return extracted


def download_and_extract(dump_url: str) -> bool:
    """Download a ProtonDB data dump tar.gz and extract it.

    Returns True on success, False on failure. The failure reason is stored in
    ``last_download_error``.
    """
    global last_download_error
    import urllib.request

    last_download_error = None
    dest_dir = _USER_DATA_DIR
    tmp_path: Optional[str] = None

    try:
        ensure_config_dir()
        with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
            tmp_path = tmp.name
            req = urllib.request.Request(dump_url)
            req.add_header("User-Agent", "ProtonTune/0.1")
            with urllib.request.urlopen(req, timeout=300) as response:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    tmp.write(chunk)

        with tarfile.open(tmp_path, "r:gz") as tar:
            extracted = _safe_extract(tar, dest_dir)

        previous = _read_manifest(dest_dir)
        file_sources: dict[str, str] = {}
        old_sources = previous.get("file_sources", {})
        if isinstance(old_sources, dict):
            file_sources.update({
                k: v for k, v in old_sources.items()
                if isinstance(k, str) and isinstance(v, str) and (dest_dir / k).exists()
            })
        else:
            old_sources = {}
        previous_files = previous.get("files", [])
        if isinstance(previous_files, list):
            for name in previous_files:
                if isinstance(name, str) and (dest_dir / name).exists():
                    file_sources.setdefault(name, str(previous.get("source", "")))

        json_files = [name for name in extracted if name.endswith(".json")]
        for name in json_files:
            file_sources[name] = dump_url

        manifest = {
            "source": dump_url,
            "extracted_at": datetime.now().isoformat(),
            "files": sorted(json_files),
            "file_sources": file_sources,
        }
        atomic_write(dest_dir / ".extracted.json", json.dumps(manifest, indent=2))
        clear_cache()
        return True

    except Exception as e:
        last_download_error = f"{type(e).__name__}: {e}"
        clear_cache()
        return False
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ─── JSON Report Parsing ──────────────────────────────────────────────────

def _load_reports_from_json_file(path: Path) -> list[ProtonDBReport]:
    """Load reports from a single game's JSON file (from the extracted dump)."""
    reports: list[ProtonDBReport] = []
    app_id = path.stem  # filename without .json is the AppID

    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))

        # Handle both dict and list formats
        if isinstance(data, list):
            entries = data
        elif isinstance(data, dict):
            entries = data.get("reports", data.get(app_id, [data]))
            if isinstance(entries, dict):
                entries = [entries]
        else:
            entries = []

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            report = _parse_json_report(entry, app_id)
            if report:
                reports.append(report)

    except (OSError, json.JSONDecodeError):
        pass

    return reports


def _parse_json_report(entry: dict, app_id: str) -> Optional[ProtonDBReport]:
    """Convert a JSON report dict to a ProtonDBReport.

    Handles both pre-2022 and post-2022 data formats.
    """
    try:
        reported_at = _parse_date(entry.get("reportedAt", "") or entry.get("reported_at", "") or entry.get("date", ""))
    except (ValueError, TypeError):
        reported_at = datetime.min

    # Determine Proton version: pre-2022 uses 'protonVersion', post-2022 uses 'variant'
    proton_version = entry.get("protonVersion") or entry.get("proton_version") or ""
    variant = entry.get("variant", "")

    # In post-2022 format, protonVersion is only present for variant='older'
    # The build name is in 'customProtonVersion' for custom builds
    proton_build = entry.get("customProtonVersion") or entry.get("proton_build", "")

    # Rating/verdict
    rating = entry.get("verdict") or entry.get("rating", "")
    if isinstance(rating, dict):
        rating = rating.get("value", rating.get("label", ""))

    # Launch options (post-2022 field)
    launch_options = entry.get("launchOptions") or entry.get("launch_options") or entry.get("options", "")

    # System info (post-2022: 'specs' object)
    specs = entry.get("specs", {})
    if isinstance(specs, dict):
        gpu = specs.get("gpu", entry.get("gpu", ""))
        gpu_driver = specs.get("gpuDriver", specs.get("gpu_driver", entry.get("gpu_driver", "")))
        os_str = specs.get("os", entry.get("os", ""))
        system_info = json.dumps(specs) if specs else entry.get("system_info", "")
    else:
        gpu = entry.get("gpu", "")
        gpu_driver = entry.get("gpu_driver", "")
        os_str = entry.get("os", "")
        system_info = entry.get("system_info", "")

    # Comments/conclusion (post-2022)
    comments = entry.get("concludingNotes") or entry.get("concluding_notes") or entry.get("comments", "")

    return ProtonDBReport(
        app_id=app_id,
        steam_id=str(entry.get("steamId", entry.get("steam_id", app_id))),
        reported_at=reported_at,
        author=entry.get("author", "anonymous"),
        system_info=system_info or None,
        gpu=gpu or None,
        gpu_driver=gpu_driver or None,
        os=os_str or None,
        proton_version=proton_version or None,
        proton_build=proton_build or None,
        rating=rating or None,
        comments=comments or None,
        launch_options=launch_options or None,
        variant=variant or None,
    )




def _parse_legacy_report(
    entry: dict, app_id: str, compact: bool = False
) -> Optional[ProtonDBReport]:
    """Parse a report entry from the legacy flat JSON array format.

    Handles the structure:
    - app.steam.appId / app.title
    - responses.verdict, responses.protonVersion, responses.launchOptions
    - timestamp (Unix)
    - systemInfo.gpu, systemInfo.gpuDriver, systemInfo.os
    """
    responses = entry.get("responses", {})
    if not isinstance(responses, dict):
        responses = {}

    system_info = entry.get("systemInfo", {})
    if not isinstance(system_info, dict):
        system_info = {}

    # Timestamp: Unix timestamp in seconds
    timestamp = entry.get("timestamp", 0)
    if timestamp:
        try:
            reported_at = datetime.fromtimestamp(int(timestamp))
        except (ValueError, OSError):
            reported_at = datetime.min
    else:
        reported_at = datetime.min

    # Verdict mapping:
    #   "yes", "out the box" -> Gold/Platinum (working)
    #   "no", "is le borked" -> Borked
    #   anything else -> reported as-is
    raw_verdict = responses.get("verdict", "")
    notes = responses.get("notes", {})
    if isinstance(notes, dict):
        notes_verdict = notes.get("verdict", "")
    else:
        notes_verdict = ""

    if raw_verdict == "yes" or raw_verdict == "out the box":
        rating = "Gold"
    elif raw_verdict == "no":
        rating = "Borked"
    elif notes_verdict:
        # Use notes verdict as description (e.g. "is le borked")
        rating = notes_verdict
    else:
        rating = raw_verdict or None

    return ProtonDBReport(
        app_id=app_id,
        steam_id=app_id,
        reported_at=reported_at,
        author=responses.get("author", "anonymous"),
        system_info=json.dumps(system_info) if system_info and not compact else None,
        gpu=system_info.get("gpu", "") or None,
        gpu_driver=system_info.get("gpuDriver", "") or None,
        os=system_info.get("os", "") or None,
        proton_version=responses.get("protonVersion", "") or None,
        proton_build=responses.get("customProtonVersion", "") or None,
        rating=rating,
        comments=responses.get("notes", {}).get("extra", "") if isinstance(responses.get("notes"), dict) else None,
        launch_options=responses.get("launchOptions", "") or None,
        variant=responses.get("variant") or entry.get("variant") or None,
    )


# ─── Flat File Parsing (legacy CSV/JSON support) ──────────────────────────





def _row_to_report(row: dict) -> Optional[ProtonDBReport]:
    """Convert a CSV row dict to a ProtonDBReport."""
    try:
        reported_at = _parse_date(row.get("reported_at", "") or row.get("date", ""))
    except (ValueError, TypeError):
        reported_at = datetime.min

    return ProtonDBReport(
        app_id=row.get("app_id", "") or row.get("steam_id", ""),
        steam_id=row.get("steam_id", "") or row.get("app_id", ""),
        reported_at=reported_at,
        author=row.get("author", "") or "anonymous",
        system_info=row.get("system_info"),
        gpu=row.get("gpu"),
        gpu_driver=row.get("gpu_driver"),
        os=row.get("os"),
        proton_version=row.get("proton_version") or row.get("proton"),
        proton_build=row.get("proton_build"),
        rating=row.get("rating"),
        comments=row.get("comments"),
        launch_options=row.get("launch_options") or row.get("options"),
        variant=row.get("variant") or None,
    )


def _parse_date(date_str: str) -> datetime:
    """Parse a date string in various common formats."""
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%d/%m/%Y",
    ):
        try:
            return datetime.strptime(date_str.strip(), fmt)
        except (ValueError, AttributeError):
            continue
    raise ValueError(f"Unrecognised date format: {date_str}")
