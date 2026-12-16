"""Rollback: put an earlier run's directory backup and DB dump back in place.

Only reachable through --rollback with allow_rollback = True in config.ini. The
current code is moved aside (never deleted) and, unless disabled, the current
database is dumped first, so a rollback can itself be undone.
"""
import datetime
import logging
import os
import re
import shutil
import stat
import subprocess
import time

from modules.db_tools import db_host_args, resolve_db_tool, sanitize_db_output
from modules.moodle_version import MoodleVersionChecker
from modules.db_tuning import LOCAL_HOSTS
from modules.late_tables import set_next_ids_sql
from modules.parallel_import import index_sort_warning, load_dump, load_dump_single
from modules.run_records import clean_note, foreign_host, foreign_wwwroot, load_run_records

# Written by mysqldump/mariadb-dump as the last line of a complete dump.
DUMP_COMPLETED_MARKER = "-- Dump completed"
# With --databases the dump selects its database near the top.
_USE_RE = re.compile(r"^USE `((?:[^`]|``)+)`;", re.MULTILINE)
_TABLE_MARKER_RE = re.compile(r"^-- Table structure for table `((?:[^`]|``)+)`", re.MULTILINE)
_HEAD_BYTES = 256 * 1024
_TAIL_BYTES = 4096
# Run record kind of what a rollback replaced (update records have no kind).
BEFORE_ROLLBACK = "before_rollback"


# --- what to restore -----------------------------------------------------------------

def dump_database_name(path):
    """Database the dump restores into (its USE statement), or None."""
    with open(path, "rb") as f:
        head = f.read(_HEAD_BYTES).decode("utf-8", errors="replace")
    match = _USE_RE.search(head)
    return match.group(1).replace("``", "`") if match else None


def dump_is_complete(path):
    """True if the dump ends with the completion marker (a dump cut off by a full
    disk or a lost connection does not)."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - _TAIL_BYTES))
        tail = f.read().decode("utf-8", errors="replace")
    return DUMP_COMPLETED_MARKER in tail


def validate_dump(path, dbname, rename=False):
    """None if path is a complete dump of dbname (with rename, of any database),
    else the reason it is refused."""
    try:
        st = os.lstat(path)
    except OSError as e:
        return f"cannot read the dump {path}: {e}"
    if not stat.S_ISREG(st.st_mode):
        return f"{path} is not a regular file"
    try:
        if not dump_is_complete(path):
            return f"{path} is incomplete (no '{DUMP_COMPLETED_MARKER}' line at the end)"
        name = dump_database_name(path)
    except OSError as e:
        return f"cannot read the dump {path}: {e}"
    if name is None:
        return f"{path} does not select a database (no USE statement); it was not made by MoodleUpdater"
    if name != dbname and not rename:
        return (f"{path} is a dump of database '{name}', but the configured database is '{dbname}' "
                "(--rollback-rename-db loads it into the configured database)")
    return None


def dump_prefix_problem(path, prefix, late_tables=()):
    """None if the dump's first table and its late tables start with the table
    prefix, else the reason it is refused. Without a prefix there is nothing to check."""
    if not prefix:
        return None
    try:
        with open(path, "rb") as f:
            head = f.read(_HEAD_BYTES).decode("utf-8", errors="replace")
    except OSError as e:
        return f"cannot read the dump {path}: {e}"
    match = _TABLE_MARKER_RE.search(head)
    names = ([match.group(1).replace("``", "`")] if match else []) + list(late_tables)
    if not names:
        logging.warning(f"No table found near the start of {path}: its table prefix is not checked.")
    for name in names:
        if not name.startswith(prefix):
            return (f"{path} has the table `{name}`, which does not start with the table prefix "
                    f"'{prefix}' of config.php")
    return None


def code_root_of_backup(backup_folder, moodle, backup_type=None):
    """The Moodle code folder inside a directory backup: the backup itself for a
    partial backup, <backup>/<moodle> for a full one. Without a known type (a
    backup given by hand) a full backup is recognized by its <moodle> folder."""
    if backup_type is None:
        nested = os.path.join(backup_folder, moodle)
        backup_type = "full" if os.path.isdir(nested) and not os.path.islink(nested) else "partial"
    return os.path.join(backup_folder, moodle) if backup_type == "full" else backup_folder


def validate_code_backup(root):
    """None if root looks like a restorable Moodle code folder, else the reason."""
    if os.path.islink(root) or not os.path.isdir(root):
        return f"{root} is not a directory"
    if not os.path.isfile(os.path.join(root, "config.php")):
        return f"{root} has no config.php"
    if MoodleVersionChecker(root, None, None).get_local_version()[1] == "Unknown":
        return f"{root} has no readable version.php"
    return None


def eligible_records(directory, moodle, moodle_path, restore_code, restore_db):
    """Run records of this Moodle instance whose needed backup and/or dump exist,
    newest first. Records of other instances with the same folder name are ignored."""
    wanted = os.path.realpath(moodle_path)
    result = []
    for record in load_run_records(directory, moodle):
        if record.get("moodle_path") and os.path.realpath(record["moodle_path"]) != wanted:
            continue
        if restore_code and not (record.get("backup_folder") and os.path.isdir(record["backup_folder"])):
            continue
        if restore_db and not (record.get("dump_file") and os.path.isfile(record["dump_file"])):
            continue
        result.append(record)
    return result


def _age(timestamp, now=None):
    try:
        then = datetime.datetime.strptime(timestamp, "%Y-%m-%d-%H-%M-%S")
    except ValueError:
        return "unknown age"
    seconds = ((now or datetime.datetime.now()) - then).total_seconds()
    if seconds < 3600:
        return f"{max(0, int(seconds // 60))} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    days = int(seconds // 86400)
    return f"{days} day{'s' if days != 1 else ''} ago"


def describe_record(record, now=None, here=None):
    """One line describing a run for the selection list. With here (site_origin of
    this server), a run made on another server or of another site says where."""
    try:
        when = datetime.datetime.strptime(record["timestamp"], "%Y-%m-%d-%H-%M-%S").strftime("%Y-%m-%d %H:%M")
    except ValueError:
        when = record["timestamp"]
    contents = []
    if record.get("backup_folder"):
        contents.append(f"{record.get('backup_type') or 'directory'} backup"
                        + (" without files" if record.get("without_files") else ""))
    if record.get("dump_file"):
        skipped = record.get("skipped_tables")
        contents.append(f"dump without the rows of {len(skipped)} table(s)" if isinstance(skipped, list) and skipped
                        else "dump")
    versions = f"{record.get('release_before') or '?'} -> {record.get('release_after') or '?'}"
    if is_before_rollback(record):
        target = record.get("rolled_back_to")
        try:
            target = datetime.datetime.strptime(target, "%Y-%m-%d-%H-%M-%S").strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            target = target or "files given by hand"
        status = f"  [before rollback to {target}" + ("" if record.get("succeeded") else ", rollback failed") + "]"
    else:
        status = "" if record.get("succeeded") else "  [update failed]"
    origin = [o for o in (foreign_host(record, here), foreign_wwwroot(record, here)) if o]
    if origin:
        status += f"  [from {', '.join(origin)}]"
    if record.get("pinned"):
        status += "  [pinned]"
    note = clean_note(record.get("note")) if isinstance(record.get("note"), str) else None
    if note:
        status += f'  "{note}"'
    return f"{when}  {versions}  {' + '.join(contents)}  ({_age(record['timestamp'], now)}){status}"


def is_before_rollback(record):
    """True for the record of what a rollback replaced (not of an update)."""
    return record.get("kind") == BEFORE_ROLLBACK


def default_choice(records):
    """Index of the newest update run in records (newest first), else 0."""
    return next((i for i, r in enumerate(records) if not is_before_rollback(r)), 0)


def select_record(records, run):
    """The record named by --rollback-run (a timestamp or 'latest'), or None.
    'latest' is the newest update run: retrying a rollback must never undo the
    previous one. A record of what a rollback replaced is chosen by its timestamp."""
    if not records:
        return None
    if run == "latest":
        return next((r for r in records if not is_before_rollback(r)), None)
    return next((r for r in records if r["timestamp"] == run), None)


# --- doing it ------------------------------------------------------------------------

def _quote_identifier(name):
    return "`" + name.replace("`", "``") + "`"


class Rollback:
    """Restores code and/or database. Each step returns True on success and logs
    what it did; paths needed to undo the rollback end up in the attributes."""

    def __init__(self, path, moodle, dry_run=False, db=None, import_jobs=1, defer_indexes=False,
                 rename_from=None, chown=None, keep_live_config=True):
        self.path = path
        self.moodle = moodle
        self.dry_run = dry_run
        # (dbname, dbuser, dbpass, dbhost), or None when the database is not restored
        self.db = db
        # Connections that load the dump, one table each (rollback_import_jobs)
        self.import_jobs = import_jobs
        # Add secondary indexes after each table's data (rollback_defer_indexes)
        self.defer_indexes = defer_indexes
        # Database name the dump was made of, if it differs (--rollback-rename-db)
        self.rename_from = rename_from
        # (user, group) the restored code is given, or None
        self.chown = chown
        # Put the live config.php into the restored code (unless --rollback-backup-config)
        self.keep_live_config = keep_live_config
        self.timestamp = time.strftime('%Y-%m-%d-%H-%M-%S')
        # Where the replaced code was moved (None until restore_code() succeeds)
        self.aside_path = None
        # Set once tables were dropped: from then on the database is not the old one
        self.db_touched = False

    @property
    def live_path(self):
        return os.path.join(self.path, self.moodle)

    def restore_code(self, source_root):
        """Copy source_root next to the live code, then swap: the live code is moved
        aside to .<moodle>_rolledback_<timestamp> and kept."""
        staging = os.path.join(self.path, f".{self.moodle}_rollback_{self.timestamp}")
        aside = os.path.join(self.path, f".{self.moodle}_rolledback_{self.timestamp}")
        live = self.live_path
        live_config = os.path.join(live, "config.php")
        keep_config = self.keep_live_config and os.path.isfile(live_config) and not os.path.islink(live_config)
        if self.dry_run:
            logging.info(f"[Dry Run] Would copy {source_root} to {staging}")
            if keep_config:
                logging.info(f"[Dry Run] Would put the live config.php into {staging}")
            if self.chown:
                logging.info(f"[Dry Run] Would set ownership of {staging} to {self.chown[0]}:{self.chown[1]}")
            logging.info(f"[Dry Run] Would move {live} aside to {aside} and put the copy in its place")
            self.aside_path = aside
            return True

        logging.info(f"Copying the code from {source_root}...")
        try:
            os.mkdir(staging, 0o700)
            # -a keeps symlinks, permissions, ownership and timestamps of the backup.
            subprocess.run(['rsync', '-a', os.path.join(source_root, ''), staging], check=True,
                           stdin=subprocess.DEVNULL)
            live_mode = stat.S_IMODE(os.stat(live).st_mode) if os.path.isdir(live) else 0o755
            os.chmod(staging, live_mode)
            if keep_config:
                # The backup's config.php may be another server's (wwwroot, dataroot, database login).
                target = os.path.join(staging, "config.php")
                if os.path.lexists(target):
                    os.unlink(target)  # never write through a symlink from the backup
                shutil.copy2(live_config, target)
                logging.info("The live config.php is kept.")
            elif self.keep_live_config:
                logging.warning("There is no live config.php: the backup's config.php is used.")
            else:
                logging.info("The backup's config.php is used (--rollback-backup-config).")
        except (OSError, subprocess.CalledProcessError) as e:
            logging.error(f"Copying the code backup failed: {e}. The current code was left untouched.")
            shutil.rmtree(staging, ignore_errors=True)
            return False
        if self.chown:
            # Before the swap, as for an update: a failure leaves the current code live.
            try:
                subprocess.run(['chown', '-R', f'{self.chown[0]}:{self.chown[1]}', staging], check=True,
                               stdin=subprocess.DEVNULL)
            except (OSError, subprocess.CalledProcessError) as e:
                logging.error(f"Setting the ownership of the restored code failed: {e}. The current code was "
                              "left untouched.")
                shutil.rmtree(staging, ignore_errors=True)
                return False

        moved = False
        try:
            if os.path.lexists(live):
                os.rename(live, aside)
                moved = True
                # Holds config.php (DB password): keep it private while it waits.
                os.chmod(aside, 0o700)
            os.rename(staging, live)
        except OSError as e:
            logging.error(f"Could not swap in the restored code: {e}")
            if moved and not os.path.lexists(live):
                try:
                    os.rename(aside, live)
                    logging.info("The current code was put back.")
                except OSError as restore_error:
                    logging.critical(f"Could not put the current code back either: {restore_error}. "
                                     f"Restore it manually with: mv '{aside}' '{live}'")
            shutil.rmtree(staging, ignore_errors=True)
            return False
        self.aside_path = aside if moved else None
        logging.info(f"Code restored from {source_root}." + (f" The replaced code is kept at {aside}." if moved else ""))
        return True

    def _command(self, *args):
        _, dbuser, _, dbhost = self.db
        return [resolve_db_tool('mariadb', 'mysql'), '-u', dbuser, *db_host_args(dbhost), *args]

    def _env(self):
        # The password goes through the environment, never argv (visible to every local user in ps).
        return {**os.environ, 'MYSQL_PWD': self.db[2]}

    def _mysql(self, *args, **kwargs):
        return subprocess.run(self._command(*args), capture_output=True, text=True, env=self._env(), **kwargs)

    def _tables(self):
        """[(name, type)] of everything in the database, or None on error."""
        result = self._mysql('-N', '-B', self.db[0], '-e',
                             "SELECT table_name, table_type FROM information_schema.tables "
                             "WHERE table_schema = DATABASE();", stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            logging.error(f"Could not list the tables of {self.db[0]}: {sanitize_db_output(result.stderr, self.db[2])}")
            return None
        tables = []
        for line in result.stdout.splitlines():
            name, _, kind = line.partition("\t")
            if name:
                tables.append((name, kind))
        return tables

    def set_next_ids(self, ids):
        """Make each late table continue after the ids of its rows still to be loaded,
        so rows the live site writes never collide with them."""
        dbname, _, dbpass, _ = self.db
        if self.dry_run:
            logging.info(f"[Dry Run] Would set the next ids of {', '.join(sorted(ids))}")
            return True
        result = self._mysql('-N', '-B', dbname, '-e', set_next_ids_sql(ids), stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            logging.error(f"Could not set the next ids of {', '.join(sorted(ids))}: "
                          f"{sanitize_db_output(result.stderr, dbpass)}.")
            return False
        logging.info("Late tables continue after their old rows: "
                     + ", ".join(f"{table} from id {n}" for table, n in sorted(ids.items())))
        return True

    def load_late(self, late_file, site_up=True):
        """Load the rows of the late tables, normally while the site is up. Safe to
        repeat: the late dump uses INSERT IGNORE."""
        dbname, dbuser, dbpass, _ = self.db
        resume = f"mariadb -u {dbuser} -p {dbname} < '{late_file}'"
        when = "with the site up" if site_up else "before the site starts"
        if self.dry_run:
            logging.info(f"[Dry Run] Would load {late_file} into {dbname} {when}")
            return True
        logging.info(f"Loading the late tables from {late_file} ({os.path.getsize(late_file) / 1024 ** 3:.1f} GB) "
                     f"{when}. This can take a while; if it is interrupted, resume with: {resume}")
        start = time.time()
        try:
            error = load_dump_single(late_file, self._command('--max_allowed_packet=1G', dbname), self._env())
        except OSError as e:
            error = f"could not read {late_file}: {e}"
        except KeyboardInterrupt:
            logging.error(f"Loading the late tables was interrupted. Resume with: {resume}")
            return False
        if error is not None:
            logging.error(f"Loading the late tables failed: {sanitize_db_output(error, dbpass)}. "
                          f"Resume with: {resume}")
            return False
        logging.info(f"Late tables loaded in {int(time.time() - start)} seconds.")
        return True

    def restore_database(self, dump):
        """Drop every table and view of the database (not the database itself: that
        needs no extra privileges and keeps its character set and grants), then load
        the dump."""
        dbname, _, dbpass, _ = self.db
        over = f" over up to {self.import_jobs} connections" if self.import_jobs > 1 else ""
        if self.defer_indexes:
            over += ", adding secondary indexes after each table's data"
        rename = (self.rename_from, dbname) if self.rename_from and self.rename_from != dbname else None
        if rename:
            over += f", rewriting its database name '{self.rename_from}' to '{dbname}'"
        if self.dry_run:
            logging.info(f"[Dry Run] Would drop all tables and views in database {dbname}")
            logging.info(f"[Dry Run] Would load {dump} into {dbname}{over}")
            return True

        tables = self._tables()
        if tables is None:
            return False
        views = [name for name, kind in tables if kind == "VIEW"]
        base = [name for name, kind in tables if kind != "VIEW"]
        statements = ["SET FOREIGN_KEY_CHECKS=0;"]
        if views:
            statements.append(f"DROP VIEW IF EXISTS {', '.join(map(_quote_identifier, views))};")
        if base:
            statements.append(f"DROP TABLE IF EXISTS {', '.join(map(_quote_identifier, base))};")
        logging.info(f"Dropping {len(base)} table(s) and {len(views)} view(s) in database {dbname}...")
        self.db_touched = True
        result = self._mysql(dbname, input="\n".join(statements) + "\n")
        if result.returncode != 0:
            logging.error(f"Dropping the tables failed: {sanitize_db_output(result.stderr, dbpass)}")
            return False

        if self.defer_indexes and (self.db[3] or "").strip().lower() in LOCAL_HOSTS:
            result = self._mysql('-N', '-B', '-e', "SELECT @@tmpdir, @@innodb_tmpdir;", stdin=subprocess.DEVNULL)
            if result.returncode == 0:
                tmpdir, _, innodb_tmpdir = result.stdout.strip("\n").partition("\t")
                warning = index_sort_warning(tmpdir, innodb_tmpdir)
                if warning:
                    logging.warning(f"rollback_defer_indexes: {warning}")
        logging.info(f"Loading {dump} into {dbname}{over} (this can take a while)...")
        start = time.time()
        # The client buffer only grows as needed; the server's own limit still applies.
        client = ('--max_allowed_packet=1G', dbname)
        try:
            if self.import_jobs > 1:
                error = load_dump(dump, self._command(*client), self._env(), self.import_jobs, self.defer_indexes,
                                  rename)
            else:
                error = load_dump_single(dump, self._command(*client), self._env(), self.defer_indexes, rename)
        except OSError as e:
            logging.error(f"Could not read {dump}: {e}")
            return False
        if error is not None:
            logging.error(f"Loading the dump failed: {sanitize_db_output(error, dbpass)}")
            return False
        logging.info(f"Database restored from {dump} in {int(time.time() - start)} seconds.")
        return True
