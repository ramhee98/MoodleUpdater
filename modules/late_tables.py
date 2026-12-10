"""Late tables (dump_late_tables): big tables, typically logs, dumped to their own file
and restored by --rollback only after the site is back up.

The main dump keeps the structure of these tables but not their rows (mariadb-dump
--ignore-table-data), so after a restore they exist, empty, and Moodle can write to
them at once. The late dump <main>.late.sql holds only their rows: no CREATE/DROP
TABLE (it must never wipe rows the live site wrote meanwhile), no LOCK TABLES (a
write lock would block every page that logs) and INSERT IGNORE (a half-done load
can simply be run again). Both dumps run at the same time, so they are two
snapshots taken moments apart; for append-only logs that is fine.

So that rows written by the live site never collide with old rows loaded later,
the late dump ends with each table's next id, read after both dumps finished
(above every id in either file); the rollback sets AUTO_INCREMENT to it before the
site starts. The main dump starts with a line naming the late tables, so a
rollback knows they are missing from it even without a run record.
"""
import json
import os
import re
import subprocess

from modules.db_tools import db_host_args, resolve_db_tool, sanitize_db_output

MAIN_MARKER = "-- MoodleUpdater late tables: "
# Tables whose rows were left out on purpose (--dump-skip-tables): empty after a restore.
SKIP_MARKER = "-- MoodleUpdater skipped table data: "
IDS_MARKER = "-- MoodleUpdater next ids: "
LATE_SUFFIX = ".late.sql"
_NAME_RE = re.compile(r"^[a-z0-9_]+$")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9_]*$")
# A full table name (prefix + name), as read back from a dump file.
_TABLE_RE = re.compile(r"^[A-Za-z0-9_]+$")
_HEAD_BYTES = 256 * 1024
_TAIL_BYTES = 64 * 1024
# Statements a late dump must not contain: they would replace or lock the live table.
_FORBIDDEN_RE = re.compile(rb"^(?:DROP TABLE|CREATE TABLE|LOCK TABLES|USE |CREATE DATABASE)", re.MULTILINE)


def parse_late_tables(setting, prefix):
    """Full table names from the dump_late_tables setting (names without the prefix,
    comma separated). Raises ValueError with the reason if a name or the prefix is
    not a plain identifier."""
    if not _PREFIX_RE.match(prefix or ""):
        raise ValueError(f"the table prefix {prefix!r} is not a plain identifier")
    tables = []
    for name in (setting or "").split(","):
        name = name.strip()
        if not name:
            continue
        if not _NAME_RE.match(name):
            raise ValueError(f"{name!r} is not a table name (letters, digits and _, without the prefix)")
        if prefix + name not in tables:
            tables.append(prefix + name)
    return tables


def late_path(main_path):
    """The late dump that belongs to a main dump: <base>.late.sql."""
    base = main_path[:-4] if main_path.endswith(".sql") else main_path
    return base + LATE_SUFFIX


def main_header(tables, late_file):
    return f"{MAIN_MARKER}{', '.join(tables)} (their rows are in {os.path.basename(late_file)})\n"


def skip_header(tables):
    return f"{SKIP_MARKER}{', '.join(tables)} (their rows are not in this dump)\n"


def _marker_tables(main_path, marker):
    """Table names from the marker line among the MoodleUpdater lines at the top of
    a dump, or []."""
    with open(main_path, "rb") as f:
        for _ in range(8):
            line = f.readline(4096).decode("utf-8", "replace")
            if not line.startswith("-- MoodleUpdater "):
                return []
            if line.startswith(marker):
                names = line[len(marker):].split(" (", 1)[0]
                return [name.strip() for name in names.split(",") if name.strip()]
    return []


def dump_late_tables(main_path):
    """The late tables a main dump was made without, from its header, or []."""
    return _marker_tables(main_path, MAIN_MARKER)


def dump_skipped_tables(main_path):
    """The tables whose rows a dump left out (--dump-skip-tables), or []."""
    return _marker_tables(main_path, SKIP_MARKER)


def ids_line(ids):
    return IDS_MARKER + json.dumps(ids, sort_keys=True) + "\n"


def read_late_ids(late_file):
    """{table: next id} from the end of a late dump, or None if it has no such line."""
    with open(late_file, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - _TAIL_BYTES))
        tail = f.read().decode("utf-8", "replace")
    for line in reversed(tail.splitlines()):
        if line.startswith(IDS_MARKER):
            try:
                ids = json.loads(line[len(IDS_MARKER):])
            except ValueError:
                return None
            if isinstance(ids, dict) and all(isinstance(v, int) and v > 0 for v in ids.values()):
                return ids
            return None
    return None


def validate_late_dump(path, tables):
    """None if path is a complete late dump of exactly these tables, else the reason."""
    if not path or not os.path.lexists(path):
        return f"the late dump {path} is missing"
    if os.path.islink(path) or not os.path.isfile(path):
        return f"{path} is not a regular file"
    try:
        ids = read_late_ids(path)
        with open(path, "rb") as f:
            head = f.read(_HEAD_BYTES)
    except OSError as e:
        return f"cannot read the late dump {path}: {e}"
    if ids is None:
        return f"{path} is incomplete (no '{IDS_MARKER.strip()}' line at the end)"
    if not tables or not all(_TABLE_RE.match(t) for t in tables) or not all(_TABLE_RE.match(t) for t in ids):
        return f"{path} or its main dump names tables that are not plain identifiers"
    if set(ids) != set(tables):
        return f"{path} holds {', '.join(sorted(ids))}, but the main dump is missing {', '.join(sorted(tables))}"
    if _FORBIDDEN_RE.search(head):
        return f"{path} contains CREATE, DROP, LOCK or USE statements; it was not made by MoodleUpdater"
    return None


def supports_ignore_table_data(tool):
    """True if the dump tool knows --ignore-table-data (MariaDB's does, MySQL's not)."""
    try:
        result = subprocess.run([tool, "--help"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return "--ignore-table-data" in result.stdout


def _client(dbname, dbuser, dbpass, dbhost, sql):
    command = [resolve_db_tool("mariadb", "mysql"), "-u", dbuser, *db_host_args(dbhost), "-N", "-B", dbname, "-e", sql]
    return subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          env={**os.environ, "MYSQL_PWD": dbpass})


def existing_tables(tables, dbname, dbuser, dbpass, dbhost=None):
    """The tables of the list that exist in the database. Raises RuntimeError on error."""
    quoted = ", ".join(f"'{t}'" for t in tables)  # names are checked identifiers
    result = _client(dbname, dbuser, dbpass, dbhost, "SELECT table_name FROM information_schema.tables "
                     f"WHERE table_schema = DATABASE() AND table_name IN ({quoted});")
    if result.returncode != 0:
        raise RuntimeError(sanitize_db_output(result.stderr, dbpass) or "query failed")
    found = set(result.stdout.split())
    return [t for t in tables if t in found]


def largest_tables(dbname, dbuser, dbpass, dbhost=None, limit=8):
    """[(table, bytes, approximate rows)] of the largest tables, largest first.
    Raises RuntimeError on error."""
    result = _client(dbname, dbuser, dbpass, dbhost,
                     "SELECT table_name, data_length + index_length, table_rows FROM information_schema.tables "
                     f"WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE' "
                     f"ORDER BY data_length + index_length DESC LIMIT {int(limit)};")
    if result.returncode != 0:
        raise RuntimeError(sanitize_db_output(result.stderr, dbpass) or "query failed")
    tables = []
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[1].isdigit():
            tables.append((parts[0], int(parts[1]), int(parts[2]) if parts[2].isdigit() else 0))
    return tables


def next_ids(tables, dbname, dbuser, dbpass, dbhost=None):
    """{table: MAX(id) + 1}, read through the primary key. Raises RuntimeError on error."""
    sql = " UNION ALL ".join(f"SELECT '{t}', COALESCE(MAX(id), 0) + 1 FROM `{t}`" for t in tables) + ";"
    result = _client(dbname, dbuser, dbpass, dbhost, sql)
    if result.returncode != 0:
        raise RuntimeError(sanitize_db_output(result.stderr, dbpass) or "query failed")
    ids = {}
    for line in result.stdout.splitlines():
        name, _, value = line.partition("\t")
        if name in tables and value.strip().isdigit():
            ids[name] = int(value)
    if set(ids) != set(tables):
        raise RuntimeError(f"unexpected answer: {result.stdout.strip()!r}")
    return ids


def set_next_ids_sql(ids):
    """ALTER TABLE statements that make each table continue after its late rows."""
    return " ".join(f"ALTER TABLE `{t}` AUTO_INCREMENT = {int(n)};" for t, n in sorted(ids.items())
                    if _TABLE_RE.match(t))
