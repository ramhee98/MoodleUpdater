"""Run records: one small JSON file per update run that made a backup or dump.

A record ties the directory backup and the DB dump of one run together, with the
Moodle version before and after, so a rollback can restore code and database that
belong together. Records live in folder_backup_path as <moodle>_run_<timestamp>.json.
"""
import json
import logging
import os
import re
import socket
import tempfile
import unicodedata

from modules.config_manager import ConfigManager

RECORD_FORMAT = 1
NOTE_MAX = 200
TIMESTAMP_RE = r"\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}"


def record_pattern(moodle):
    return re.compile(rf"^{re.escape(moodle)}_run_({TIMESTAMP_RE})(?:-\d+)?\.json$")


def write_run_record(directory, moodle, timestamp, **fields):
    """Write the record for one run and return its path, or None if it could not be
    written (logged; a missing record only limits a later rollback)."""
    data = {"format": RECORD_FORMAT, "timestamp": timestamp, **fields}
    base = os.path.join(directory, f"{moodle}_run_{timestamp}")
    path, counter = f"{base}.json", 1
    while os.path.lexists(path):
        path, counter = f"{base}-{counter}.json", counter + 1
    try:
        # O_EXCL and O_NOFOLLOW: never overwrite or follow anything already there.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
    except OSError as e:
        logging.warning(f"Could not write the run record {path}: {e}")
        return None
    logging.info(f"Run record saved in {path}")
    return path


def load_run_records(directory, moodle):
    """All readable records of this Moodle folder name in directory, newest first.
    Each dict gets its own path as "record_path"."""
    pattern = record_pattern(moodle)
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    records = []
    for name in names:
        path = os.path.join(directory, name)
        if not pattern.match(name) or os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            logging.warning(f"Ignoring unreadable run record {path}: {e}")
            continue
        if not isinstance(data, dict) or not isinstance(data.get("timestamp"), str):
            logging.warning(f"Ignoring invalid run record {path}")
            continue
        data["record_path"] = path
        records.append(data)
    records.sort(key=lambda r: (r["timestamp"], r["record_path"]), reverse=True)
    return records


def record_points_to_something(record, gone=()):
    """True if the backup folder or dump file of the record still exists (paths in
    gone count as already removed)."""
    for key in ("backup_folder", "dump_file"):
        path = record.get(key)
        if path and path not in gone and os.path.lexists(path):
            return True
    return False


def _one_line(text):
    """text as one plain line: control and format characters (terminal escape
    codes, newlines) become spaces and whitespace is collapsed."""
    chars = [" " if unicodedata.category(c).startswith("C") else c for c in str(text)]
    return " ".join("".join(chars).split())


def clean_note(text):
    """A note as one plain line (see _one_line), at most NOTE_MAX characters. None
    if nothing is left."""
    if text is None:
        return None
    note = _one_line(text)
    if len(note) > NOTE_MAX:
        logging.warning(f"The note was cut to {NOTE_MAX} characters.")
        note = note[:NOTE_MAX].rstrip()
    return note or None


def site_origin(configphppath):
    """Where a run happens, as stored in its record: this machine's hostname and
    the site's $CFG->wwwroot (None where unknown)."""
    wwwroot = None
    if configphppath and os.path.isfile(configphppath):
        wwwroot = ConfigManager.read_moodle_config(configphppath).get("wwwroot")
    return {"host": socket.gethostname() or None, "wwwroot": wwwroot.rstrip("/") if wwwroot else None}


def _differs(recorded, current, fold=False):
    """recorded (from a record) if it is known and not current; else None."""
    if not isinstance(recorded, str) or not recorded.strip() or not current:
        return None
    a, b = recorded.rstrip("/"), current.rstrip("/")
    if fold:
        a, b = a.lower(), b.lower()
    return None if a == b else _one_line(recorded.rstrip("/"))[:NOTE_MAX] or None


def foreign_host(record, here):
    """The hostname a run was made on, if it is not this machine's; None if it is,
    or if either is unknown (records written before hosts were recorded)."""
    return _differs(record.get("host"), (here or {}).get("host"), fold=True)


def foreign_wwwroot(record, here):
    """The site (wwwroot) a run was made of, if it is not this site's; None if it
    is, or if either is unknown."""
    return _differs(record.get("wwwroot"), (here or {}).get("wwwroot"))


def update_run_record(record_path, **fields):
    """Rewrite a record with fields changed (a value of None removes the field).
    Atomic: a new private file in the same folder replaces the record, which must be
    a regular file, not a symlink. Returns True on success (logged otherwise)."""
    try:
        if os.path.islink(record_path) or not os.path.isfile(record_path):
            raise OSError(f"{record_path} is not a regular file")
        with open(record_path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("not a run record")
        for key, value in fields.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        data.pop("record_path", None)
        fd, temp = tempfile.mkstemp(prefix=".run_record_", suffix=".tmp", dir=os.path.dirname(record_path))
        try:
            with os.fdopen(fd, "w") as f:  # mkstemp: mode 0600, O_EXCL
                json.dump(data, f, indent=2)
                f.write("\n")
            os.replace(temp, record_path)
        except BaseException:
            try:
                os.remove(temp)
            except OSError:
                pass
            raise
    except (OSError, ValueError) as e:
        logging.error(f"Could not update the run record {record_path}: {e}")
        return False
    return True


def pinned_paths(records):
    """Real paths of the backups and dumps that pinned records name (keep_backups
    leaves them alone)."""
    paths = set()
    for record in records:
        if record.get("pinned"):
            for key in ("backup_folder", "dump_file", "late_dump_file"):
                if record.get(key):
                    paths.add(os.path.realpath(record[key]))
    return paths
