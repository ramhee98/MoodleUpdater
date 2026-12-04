"""Run records: one small JSON file per update run that made a backup or dump.

A record ties the directory backup and the DB dump of one run together, with the
Moodle version before and after, so a rollback can restore code and database that
belong together. Records live in folder_backup_path as <moodle>_run_<timestamp>.json.
"""
import json
import logging
import os
import re

RECORD_FORMAT = 1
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
