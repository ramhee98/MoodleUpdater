# Standard Library
import errno
import fcntl
import getpass
import hashlib
import logging
import os
import re
import shutil
import stat
import sys
import time
from functools import partial

try:
    # Line editing for input(): arrow keys, Home/End and history in typed answers
    # (a note, a path, a branch). Without it the arrow keys type escape codes.
    import readline  # noqa: F401
except ImportError:  # Python built without it: plain input() still works
    pass

# Modules
from modules import child_processes  # noqa: E402 (also puts started programs in their own process group)
from modules.application_setup import ApplicationSetup
from modules.cli import parse_args, resolve_option, run_command
from modules.db_tools import check_db_connection, resolve_db_tool
from modules.disk_space import check_disk_space
from modules.moodle_backup import (
    DEFAULT_CONFIG_PHP_MODE, DEFAULT_DATA_EXCLUDES, FILEDIR, MoodleBackupManager, parse_ignore_checks, is_within, parse_backup_excludes, tree_size,
)
from modules.config_manager import SEPARATOR, ConfigManager
from modules.moodle_version import MoodleVersionChecker
from modules.requirements import (branch_version, check_requirements, get_db_server_version, get_php_version,
                                  parse_environment)
from modules.db_tuning import ImportTuning, parse_memory_mode
from modules.late_tables import (
    dump_late_tables, dump_skipped_tables, existing_tables, largest_tables, late_path, parse_late_tables,
    read_late_ids, supports_ignore_table_data, validate_late_dump,
)
from modules.parallel_import import MAX_JOBS
from modules.parallel_import import parse_jobs as parse_import_jobs
from modules.rollback import (BEFORE_ROLLBACK, Rollback, code_root_of_backup, default_choice, describe_record,
                              dump_database_name, dump_prefix_problem, eligible_records, select_record,
                              validate_code_backup, validate_dump)
from modules.run_records import (clean_note, foreign_wwwroot, load_run_records, site_origin, update_run_record,
                                  write_run_record)
from modules.service_manager import ServiceManager
from modules.steps import run_step, run_steps_concurrently
from modules.system_monitor import SystemMonitor


# Root-only runtime directory for instance locks (real runs always run as root).
# MOODLE_UPDATER_LOCK_DIR overrides it, e.g. on systems without /run.
LOCK_DIR = os.environ.get("MOODLE_UPDATER_LOCK_DIR", "/run/moodle_updater")


def read_config_php(file_path):
    """Return (content, mode) of the config.php to carry over, or abort before
    anything has been changed. The mode is kept so the new copy is never more
    readable than the original; group/other write is always dropped."""
    try:
        with open(file_path, 'r') as file:
            content = file.read()
            mode = stat.S_IMODE(os.fstat(file.fileno()).st_mode) & 0o755
        return content, mode
    except OSError as e:
        logging.error(f"Cannot read {file_path}: {e}")
        sys.exit(1)


def acquire_instance_lock(instance_path, lock_dir=None):
    """Take a per-instance lock so two concurrent moodle_updater.py runs can't
    clobber each other's backups, dumps, or git clones for the same Moodle
    instance, whatever config file or backup folder they use. The lock is keyed
    by the canonical path of the Moodle code directory and lives in a private
    directory; it is released when the returned file object is closed or the
    process ends. Aborts if it is held or the lock location is not trustworthy."""
    lock_dir = lock_dir or LOCK_DIR
    instance = os.path.realpath(instance_path)
    lock_path = os.path.join(lock_dir, hashlib.sha256(instance.encode()).hexdigest()[:16] + ".lock")
    try:
        os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        st = os.lstat(lock_dir)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
            logging.error(f"Lock directory {lock_dir} must be a directory owned by this user and not "
                          "writable by others. Aborting.")
            sys.exit(1)
        # O_NOFOLLOW: never follow a planted symlink; open without truncating, the
        # PID inside belongs to whoever holds the lock.
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        logging.error(f"Cannot open lock file {lock_path}: {e}. Aborting.")
        sys.exit(1)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        logging.error(f"Lock file {lock_path} is not a regular file. Aborting.")
        sys.exit(1)
    lock_fp = os.fdopen(fd, "r+")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in (errno.EAGAIN, errno.EACCES):
            holder = lock_fp.read().split(maxsplit=1)[:1] or ["unknown"]
            logging.error(
                f"Another moodle_updater.py run (PID {holder[0]}) is already in progress for "
                f"{instance} (lock file: {lock_path}). Aborting."
            )
            sys.exit(1)
        raise
    lock_fp.truncate(0)
    lock_fp.write(f"{os.getpid()} {instance}\n")
    lock_fp.flush()
    return lock_fp


def prompt_db_password(prompt):
    """Ask for the DB password without echoing it to the terminal."""
    return getpass.getpass(prompt).strip()


def ensure_db_connection(dbname, dbuser, dbpass, non_interactive, dbhost=None, max_attempts=3):
    """Check the DB credentials, re-prompting for the password interactively.
    Returns the working password or aborts the run."""
    for attempt in range(1, max_attempts + 1):
        try:
            ok, error = check_db_connection(dbname, dbuser, dbpass, dbhost)
        except FileNotFoundError:
            logging.error("Neither mariadb-show nor mysqlshow found. Install the MariaDB/MySQL client tools.")
            sys.exit(1)
        if ok:
            logging.info("Connection to DB established.")
            return dbpass
        logging.error(f"Connection to DB failed: {error}")
        if non_interactive or attempt == max_attempts:
            sys.exit(1)
        dbpass = ""
        while not dbpass:
            dbpass = prompt_db_password("Please enter DB password again: ")
    sys.exit(1)


def log_run_summary(backup_manager, runtime, lanes_runtime=None):
    """Log step durations and the submodule, plugin and upgrade summaries.
    lanes_runtime is the wall time of the parallel phase, or None if nothing ran in parallel."""
    runtime_backup = backup_manager.runtime_backup
    runtime_dump = backup_manager.runtime_dump
    runtime_clone = backup_manager.runtime_clone
    runtime_cliupgrade = backup_manager.runtime_cliupgrade

    # Log if any operation times were recorded
    if runtime_backup:
        logging.info("Directory backup time needed: %d seconds", runtime_backup)
    else:
        runtime_backup = 0

    if runtime_dump:
        logging.info("Database dump time needed: %d seconds", runtime_dump)
    else:
        runtime_dump = 0

    if runtime_clone:
        logging.info("Git clone time needed: %d seconds", runtime_clone)
    else:
        runtime_clone = 0

    if runtime_cliupgrade:
        logging.info("Moodle CLI Upgrade time needed: %d seconds", runtime_cliupgrade)
    else:
        runtime_cliupgrade = 0

    runtime_restore_plugins = backup_manager.runtime_restore_plugins
    if runtime_restore_plugins:
        logging.info("Plugin restore time needed: %d seconds", runtime_restore_plugins)
    else:
        runtime_restore_plugins = 0

    # Log total runtime
    logging.info("Total execution time (excluding user input): %d seconds", runtime)
    if lanes_runtime is not None:
        # Only backup, clone and dump run in parallel; compare their summed
        # durations with the wall time of that phase alone.
        logging.info("Time saved with multithreading: %d seconds", runtime_backup + runtime_dump + runtime_clone - lanes_runtime)

    # Log failed submodules summary at the end if any failed
    if backup_manager.failed_submodules:
        logging.info(SEPARATOR)
        logging.warning(f"SUBMODULE SYNC SUMMARY: {backup_manager.submodules_failed} submodule(s) failed to update")
        logging.warning(f"Failed submodules: {', '.join(backup_manager.failed_submodules)}")

    # Log plugin restore summary at the end if it ran
    if backup_manager.restored_plugins or backup_manager.skipped_plugins:
        logging.info(SEPARATOR)
        logging.info(f"PLUGIN RESTORE SUMMARY: {len(backup_manager.restored_plugins)} restored, {len(backup_manager.skipped_plugins)} already present")
        if backup_manager.restored_plugins:
            logging.info(f"Restored plugins: {', '.join(backup_manager.restored_plugins)}")

    # Log upgrade failure summary at the end if upgrade failed
    if backup_manager.upgrade_failed:
        logging.info(SEPARATOR)
        logging.warning("MOODLE CLI UPGRADE SUMMARY: Upgrade failed!")
        for error in backup_manager.upgrade_error_details:
            logging.warning(f"  - {error}")


WEBSERVER_START_PROMPT_TIMEOUT = 300


def confirm_webserver_start(failed_steps, non_interactive, confirm=None, timeout=WEBSERVER_START_PROMPT_TIMEOUT):
    """After a failed run, ask whether to start the stopped webserver again. Only an
    explicit "n" keeps it stopped: non-interactive runs, a timeout, closed stdin,
    Cancel and Ctrl-C all start it, so an unattended run never leaves the site down."""
    if not failed_steps or non_interactive:
        return True
    confirm = confirm or ApplicationSetup.confirm
    logging.warning(f"The update had errors: {', '.join(failed_steps)}. The webserver is still stopped.")
    try:
        answer = confirm(f"Start the webserver anyway? (it starts automatically in {timeout}s)", "y", timeout)
    except (KeyboardInterrupt, SystemExit):
        logging.warning("No answer given; starting the webserver.")
        return True
    if answer is False:
        logging.warning("Leaving the webserver stopped as requested. Start it manually once the problem is fixed "
                        "(systemctl start apache2 or nginx).")
        return False
    return True


def resolve_output_paths(config, pwd):
    """(folder_backup_path with a trailing slash, db_dump_path); "pwd" or empty
    means the MoodleUpdater directory."""
    folder_backup_path = config.get('settings', 'folder_backup_path', fallback='pwd')
    if folder_backup_path in ["pwd", ""]:
        folder_backup_path = pwd
    if not folder_backup_path.endswith("/"):
        folder_backup_path = os.path.join(folder_backup_path, '')
    db_dump_path = config.get('settings', 'db_dump_path', fallback='pwd')
    if db_dump_path in ["pwd", ""]:
        db_dump_path = pwd
    return folder_backup_path, db_dump_path


def read_keep_backups(config):
    """Number of directory backups and DB dumps to keep (0: keep all). Aborts on
    anything but a non-negative integer, so a typo never deletes backups."""
    value = config.get('settings', 'keep_backups', fallback='').strip()
    if not value:
        return 0
    try:
        keep = int(value)
    except ValueError:
        keep = -1
    if keep < 0:
        logging.error(f"Invalid value for [settings] keep_backups: {value!r}. Use a whole number "
                      "(0 or empty keeps all backups).")
        sys.exit(1)
    return keep


def estimate_space_needs(backup_manager, dir_backup, full_backup, git_clone, db_dump, db_dump_path, db=None):
    """(label, location, bytes) for everything this run will write. db is
    (dbname, dbuser, dbpass, dbhost), or None to skip the database size query."""
    needs = []
    if dir_backup:
        needs.append(("directory backup", backup_manager.folder_backup_path,
                      backup_manager.estimate_backup_size(full_backup)))
    if git_clone and os.path.isdir(backup_manager.clone_path):
        # The new tree is built next to the live one, which stays until the swap.
        needs.append(("new code", backup_manager.path, tree_size(backup_manager.clone_path)))
    if db_dump and db is not None:
        size_mb = SystemMonitor().get_database_size_mb(db[0], db[1], db[2], db[3])
        if size_mb is None:
            logging.warning("Could not determine the database size; the dump is left out of the disk space check.")
        else:
            needs.append(("database dump", db_dump_path, int(size_mb * 1024 * 1024)))
    return needs


def verify_requirements(checker, local_release, remote_release, db=None):
    """Check PHP, the database server (db: (dbuser, dbpass, dbhost), or None to skip it)
    and the installed version against the target branch's environment.xml. Returns
    False only if a requirement is known to be unmet; anything that cannot be
    determined is skipped with a warning."""
    target = branch_version(remote_release)
    if not target:
        logging.warning("Target Moodle version unknown; server requirements not checked.")
        return True
    xml_text = checker.get_remote_file("admin/environment.xml")
    requirements = parse_environment(xml_text, target) if xml_text is not None else None
    if requirements is None:
        logging.warning(f"No requirements for Moodle {target} found in environment.xml; server requirements not checked.")
        return True
    logging.info(f"Checking the server against the requirements of Moodle {target}.")
    if db is None:
        logging.info("Database server version not checked (only with the DB dump, and not in a dry run).")
    db_version = get_db_server_version(*db) if db is not None else None
    return not check_requirements(requirements, target, local_release, get_php_version(), db_version)


def read_table_prefix(config, configphppath):
    """The table prefix: $CFG->prefix from config.php, or db_prefix in config.ini when
    read_db_from_config is False. None if config.php does not set it as a plain string."""
    if ConfigManager.get_bool(config, 'database', 'read_db_from_config', fallback=True):
        return ConfigManager.read_moodle_config(configphppath).get('prefix')
    return config.get('database', 'db_prefix', fallback='mdl_').strip()


def read_full_backup_excludes(config):
    """(full_backup_exclude, full_backup_exclude_data) as pattern lists, or None
    (logged) if one is invalid. A missing setting means its default."""
    result = []
    for key, default in (("full_backup_exclude", ""),
                         ("full_backup_exclude_data", ", ".join(DEFAULT_DATA_EXCLUDES))):
        value = config.get('settings', key, fallback=None)
        try:
            result.append(parse_backup_excludes(default if value is None else value))
        except ValueError as e:
            logging.error(f"{key}: {e}. Nothing was changed.")
            return None
    return tuple(result)


def read_ignore_checks(config):
    """ignore_checks as a set of check ids, or None (logged) if invalid."""
    try:
        return parse_ignore_checks(config.get('settings', 'ignore_checks', fallback=''))
    except ValueError as e:
        logging.error(f"ignore_checks: {e}. Nothing was changed.")
        return None


def find_dataroot(configphppath, path):
    """moodledata: $CFG->dataroot from config.php, else <path>/moodledata if it
    exists (logged as a guess), else None (logged)."""
    dataroot = ConfigManager.read_moodle_config(configphppath).get('dataroot') \
        if os.path.isfile(configphppath) else None
    if dataroot:
        if os.path.islink(dataroot.rstrip("/")):
            logging.info(f"moodledata {dataroot} is a symlink to {os.path.realpath(dataroot)}.")
        return dataroot
    guess = os.path.join(path, "moodledata")
    if os.path.isdir(guess):
        logging.warning(f"Could not read $CFG->dataroot from {configphppath}; assuming moodledata is {guess}.")
        return guess
    logging.warning(f"Could not read $CFG->dataroot from {configphppath} and there is no {guess}: the full "
                    "backup contains no moodledata.")
    return None


def _check_skip_tables(tables, db, dry_run):
    """None if the dump can leave out the rows of tables, else the reason."""
    if dry_run:
        return None  # no database connection in a dry run
    tool = resolve_db_tool('mariadb-dump', 'mysqldump')
    if not supports_ignore_table_data(tool):
        return f"{tool} has no --ignore-table-data (MySQL's mysqldump), so it cannot leave out rows"
    try:
        found = existing_tables(tables, *db)
    except RuntimeError as e:
        return f"could not check the tables: {e}"
    missing = [table for table in tables if table not in found]
    return f"{', '.join(missing)} not found in {db[0]}" if missing else None


def choose_skip_tables(args, non_interactive, dry_run, config, configphppath, db):
    """Full names of the tables whose rows the dump leaves out: --dump-skip-tables,
    else asked (interactive only, with the largest tables listed). None (logged) if
    --dump-skip-tables is invalid."""
    prefix = read_table_prefix(config, configphppath)
    prefix = 'mdl_' if prefix is None else prefix
    if args.dump_skip_tables is not None:
        try:
            tables = parse_late_tables(args.dump_skip_tables, prefix)
        except ValueError as e:
            logging.error(f"--dump-skip-tables: {e}. Nothing was changed.")
            return None
        problem = _check_skip_tables(tables, db, dry_run) if tables else None
        if problem:
            logging.error(f"--dump-skip-tables: {problem}. Nothing was changed.")
            return None
        return tables
    if non_interactive:
        return []
    if not dry_run:
        try:
            largest = largest_tables(*db)
        except RuntimeError as e:
            largest = []
            logging.warning(f"Could not list the largest tables: {e}")
        if largest:
            print(f"Largest tables in {db[0]}:")
            width = max(len(name) for name, _, _ in largest) - len(prefix)
            for name, size, rows in largest:
                short = name[len(prefix):] if name.startswith(prefix) else name
                print(f"  {short:<{width}}  {size / 1024 ** 3:6.1f} GB  {rows:>13,} rows")
    while True:
        try:
            answer = input("Leave the rows of any tables out of the dump? A rollback leaves them empty. "
                           "Names without prefix, comma separated (Enter for none): ")
        except EOFError:
            answer = ""
        try:
            tables = parse_late_tables(answer, prefix)
        except ValueError as e:
            print(f"{e}. Try again.")
            continue
        problem = _check_skip_tables(tables, db, dry_run) if tables else None
        if problem:
            print(f"{problem}. Try again.")
            continue
        return tables


def resolve_late_tables(config, configphppath):
    """Full names of the dump_late_tables (with the table prefix from config.php, or
    db_prefix in config.ini), [] if none, or None (logged) if the setting is invalid."""
    setting = config.get('settings', 'dump_late_tables', fallback='').strip()
    if not setting:
        return []
    prefix = read_table_prefix(config, configphppath)
    try:
        return parse_late_tables(setting, 'mdl_' if prefix is None else prefix)
    except ValueError as e:
        logging.error(f"dump_late_tables: {e}. Nothing was changed.")
        return None


def read_db_settings(config, configphppath, non_interactive):
    """Return (dbname, dbuser, dbpass, dbhost) from config.php or config.ini,
    asking for the password when needed. Aborts if they are incomplete."""
    dbpass = ""
    read_db_from_config = ConfigManager.get_bool(config, 'database', 'read_db_from_config', fallback=True)

    if not read_db_from_config:
        dbname = config.get('database', 'db_name', fallback='moodle')
        dbuser = config.get('database', 'db_user', fallback='root')
        dbhost = config.get('database', 'db_host', fallback='').strip()
        if non_interactive:
            # No prompt possible: take the password from the environment,
            # which is also where the MySQL/MariaDB client tools look for it.
            dbpass = os.environ.get('MYSQL_PWD', '')
            if not dbpass:
                logging.error("read_db_from_config is False and --non-interactive is set: "
                              "provide the DB password in the MYSQL_PWD environment variable.")
                sys.exit(1)
        while not dbpass:
            dbpass = prompt_db_password("Please enter DB password: ")
    else:
        cfg = ConfigManager.read_moodle_config(configphppath)
        dbname = cfg.get('dbname')
        dbuser = cfg.get('dbuser')
        dbpass = cfg.get('dbpass')
        dbhost = cfg.get('dbhost')
        missing = [key for key in ('dbname', 'dbuser', 'dbpass') if cfg.get(key) is None]
        if missing:
            logging.error(f"Could not read {', '.join(missing)} from {configphppath}. "
                          "Set read_db_from_config = False to configure the database in config.ini instead.")
            sys.exit(1)
    return dbname, dbuser, dbpass, dbhost


def choose_rollback_record(records, args, non_interactive, here=None):
    """The run record to restore: --rollback-run, or a choice from the list. Aborts
    if there is none or the choice is unclear."""
    if args.rollback_run:
        record = select_record(records, args.rollback_run)
        if record is None:
            logging.error(f"No restorable run {args.rollback_run!r} found. Available: "
                          f"{', '.join(r['timestamp'] for r in records) or 'none'}")
            sys.exit(1)
        return record
    if non_interactive:
        logging.error("--rollback --non-interactive needs --rollback-run <timestamp|latest>.")
        sys.exit(1)
    print("Available runs to roll back to:")
    for number, record in enumerate(records, 1):
        print(f"  {number}) {describe_record(record, here=here)}")
    default = str(default_choice(records) + 1)
    try:
        answer = input(f"Choose a run [{default}]: ").strip() or default
    except EOFError:
        answer = ""
    if not answer.isdigit() or not 1 <= int(answer) <= len(records):
        logging.error(f"Invalid choice {answer!r}. Nothing was changed.")
        sys.exit(1)
    return records[int(answer) - 1]


def ask_note(args, non_interactive, question):
    """The note for this run: --note, else asked (interactive only), cleaned. None if empty."""
    if args.note is not None:
        return clean_note(args.note)
    if non_interactive:
        return None
    try:
        answer = input(f"{question} (optional, Enter to skip): ")
    except EOFError:
        answer = ""
    return clean_note(answer)


def _instance_records(folder_backup_path, moodle, full_path):
    """Run records of this Moodle instance, newest first (whether or not their files still exist)."""
    wanted = os.path.realpath(full_path)
    return [r for r in load_run_records(folder_backup_path, moodle)
            if not r.get("moodle_path") or os.path.realpath(r["moodle_path"]) == wanted]


def _file_sizes(record):
    """[(label, path, bytes)] for the files a record names; bytes is None for one
    that no longer exists."""
    sizes = []
    for key, label in (("backup_folder", "backup"), ("dump_file", "dump"), ("late_dump_file", "late dump")):
        path = record.get(key)
        if not path:
            continue
        if os.path.isdir(path) and not os.path.islink(path):
            sizes.append((label, path, tree_size(path)))
        elif os.path.isfile(path) and not os.path.islink(path):
            sizes.append((label, path, os.path.getsize(path)))
        else:
            sizes.append((label, path, None))
    return sizes


def _sizes(file_sizes):
    """'1.2 GB backup + 13.3 GB dump' from _file_sizes."""
    return " + ".join(f"{label} removed" if size is None else f"{size / 1024 ** 3:.1f} GB {label}"
                      for label, _, size in file_sizes) or "no files"


def _usage_summary(listed, locations):
    """The lines under --list-runs: what the listed runs take up (listed: (record,
    _file_sizes) pairs; a file named by several records counts once) and the free
    space where backups and dumps are written (locations: (label, path) pairs)."""
    gb = 1024 ** 3
    seen, backups, dumps, pinned = set(), 0, 0, 0
    for record, file_sizes in listed:
        for label, path, size in file_sizes:
            if size is None or os.path.realpath(path) in seen:
                continue
            seen.add(os.path.realpath(path))
            if label == "backup":
                backups += size
            else:
                dumps += size
            if record.get("pinned"):
                pinned += size
    total = (f"Total: {(backups + dumps) / gb:.1f} GB in {len(listed)} run(s): "
             f"{backups / gb:.1f} GB backups, {dumps / gb:.1f} GB dumps")
    if pinned:
        total += f"; {pinned / gb:.1f} GB of it pinned"
    lines = [total]
    # One entry per file system: backups and dumps often share one.
    devices = {}
    for label, path in locations:
        try:
            device = os.stat(path).st_dev
        except OSError:
            continue
        if device in devices:
            devices[device][1].append(label)
        else:
            devices[device] = (path, [label])
    free = []
    for path, labels in devices.values():
        try:
            available = shutil.disk_usage(path).free
        except OSError:
            continue
        free.append(f"{available / gb:.1f} GB on {path.rstrip('/') or '/'} ({' and '.join(labels)})")
    if free:
        lines.append(f"Free: {', '.join(free)}")
    return lines


def run_files(record, moodle):
    """(files to delete, problems) for a run: its backup folder, dump and late dump
    as the record names them, each only if its name is one MoodleUpdater writes and
    it is a real directory or file (never a symlink). Files already gone are left out."""
    timestamp = r"\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}"
    backup_re = re.compile(rf"^(?:{re.escape(moodle)}_bak_(?:full|partial)_|\.{re.escape(moodle)}_rolledback_)"
                           rf"{timestamp}$")
    dump_re = re.compile(rf"^.+_{timestamp}(?:_before_rollback)?(?:-\d+)?(?:\.late)?\.sql$")
    files, problems = [], []
    dump = record.get("dump_file")
    late = record.get("late_dump_file") or (late_path(dump) if dump else None)
    for key, path, pattern, is_kind in (("backup", record.get("backup_folder"), backup_re, os.path.isdir),
                                        ("dump", dump, dump_re, os.path.isfile),
                                        ("late dump", late, dump_re, os.path.isfile)):
        if not path or not os.path.lexists(path):
            continue
        if os.path.islink(path) or not is_kind(path):
            problems.append(f"the {key} {path} is a symlink or not a {'folder' if key == 'backup' else 'file'}")
        elif not pattern.match(os.path.basename(path)):
            problems.append(f"the {key} {path} does not have a name MoodleUpdater writes")
        else:
            files.append((key, path))
    return files, problems


def delete_run(record, moodle, full_path, dry_run, non_interactive):
    """--delete-run: remove a run's backup, dump and late dump, then its record.
    Returns the exit code."""
    timestamp = record["timestamp"]
    if record.get("pinned"):
        logging.error(f"Run {timestamp} is pinned. Unpin it first with --unpin-run {timestamp}.")
        return 1
    files, problems = run_files(record, moodle)
    live = os.path.realpath(full_path)
    for key, path in files:
        if is_within(live, path):  # the live code itself, or a folder containing it
            problems.append(f"the {key} {path} is the live Moodle code")
    if problems:
        logging.error(f"Not deleting run {timestamp}: {'; '.join(problems)}. Nothing was deleted.")
        return 1
    logging.info(f"Run {timestamp}: {describe_record(record, here=site_origin(os.path.join(full_path, 'config.php')))}")
    for key, path in files:
        size = tree_size(path) if os.path.isdir(path) else os.path.getsize(path)
        logging.info(f"  {'would delete' if dry_run else 'delete'} {key} {path} ({size / 1024 ** 3:.1f} GB)")
    logging.info(f"  {'would delete' if dry_run else 'delete'} record {record['record_path']}")
    if dry_run:
        logging.info("[Dry Run] Nothing was deleted.")
        return 0
    if not non_interactive and not ApplicationSetup.confirm(f"Delete run {timestamp}?", "n"):
        logging.info("Nothing was deleted.")
        return 1
    failed = False
    for _, path in files:
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
            logging.info(f"Deleted {path}")
        except OSError as e:
            logging.error(f"Could not delete {path}: {e}")
            failed = True
    if failed:
        # The record still names what is left, so it can be deleted again later.
        logging.error(f"Run {timestamp} was only partly deleted; its record is kept. Try --delete-run again.")
        return 1
    try:
        os.remove(record["record_path"])
    except OSError as e:
        logging.error(f"Could not delete the record {record['record_path']}: {e}")
        return 1
    logging.info(f"Run {timestamp} deleted.")
    return 0


def run_runs_command(args, setup, pwd):
    """--list-runs, --pin-run, --unpin-run, --note-run, --delete-run. Returns the exit code."""
    folder_backup_path, db_dump_path = resolve_output_paths(setup.config, pwd)
    records = _instance_records(folder_backup_path, setup.moodle, setup.full_path)
    here = site_origin(setup.configphppath)
    if args.list_runs:
        if not records:
            print(f"No runs of {setup.full_path} recorded in {folder_backup_path}.")
            return 0
        print(f"Runs of {setup.full_path} (newest first):")
        listed = []
        for number, record in enumerate(records, 1):
            file_sizes = _file_sizes(record)
            listed.append((record, file_sizes))
            print(f"  {number}) {describe_record(record, here=here)}")
            print(f"     {record['timestamp']}: {_sizes(file_sizes)}")
        for line in _usage_summary(listed, (("backups", folder_backup_path), ("dumps", db_dump_path))):
            print(line)
        return 0

    timestamp = args.pin_run or args.unpin_run or args.note_run or args.delete_run
    record = next((r for r in records if r["timestamp"] == timestamp), None)
    if record is None:
        logging.error(f"No run {timestamp!r} found. Available: {', '.join(r['timestamp'] for r in records) or 'none'}")
        return 1
    if args.delete_run:
        return delete_run(record, setup.moodle, setup.full_path, setup.dry_run, args.non_interactive)
    fields = {}
    if args.pin_run:
        fields["pinned"] = True
    elif args.unpin_run:
        fields["pinned"] = None
    if args.note is not None:
        fields["note"] = clean_note(args.note)
    if not update_run_record(record["record_path"], **fields):
        return 1
    (changed,) = [r for r in load_run_records(folder_backup_path, setup.moodle)
                  if r["record_path"] == record["record_path"]]
    logging.info(f"Updated run {timestamp}: {describe_record(changed, here=here)}")
    return 0


def run_rollback(args, setup, pwd):
    """Restore an earlier run's code and/or database. Returns the exit code."""
    config = setup.config
    if not ConfigManager.get_bool(config, 'settings', 'allow_rollback', fallback=False):
        logging.error("Rollback is disabled. Set allow_rollback = True in config.ini to use --rollback.")
        return 1

    non_interactive, dry_run = args.non_interactive, setup.dry_run
    moodle, path, full_path = setup.moodle, setup.path, setup.full_path
    folder_backup_path, db_dump_path = resolve_output_paths(config, pwd)
    keep_backups = read_keep_backups(config)
    # This server and site, read before anything is restored (--rollback-backup-config replaces config.php).
    here = site_origin(setup.configphppath)
    logging.info(SEPARATOR)
    logging.info("ROLLBACK")

    # What to restore: explicit files, or a recorded run.
    if args.rollback_backup or args.rollback_dump:
        record = None
        backup_folder = os.path.abspath(args.rollback_backup) if args.rollback_backup else None
        dump_file = os.path.abspath(args.rollback_dump) if args.rollback_dump else None
    else:
        restore_code_wanted, restore_db_wanted = not args.rollback_db_only, not args.rollback_code_only
        records = eligible_records(folder_backup_path, moodle, full_path, restore_code_wanted, restore_db_wanted)
        if not records:
            logging.error(f"No run with a {'backup and dump' if restore_code_wanted and restore_db_wanted else 'backup' if restore_code_wanted else 'dump'} "
                          f"of {full_path} found in {folder_backup_path}. Backups made before run records existed "
                          "can be restored with --rollback-backup <dir> and/or --rollback-dump <file>.")
            return 1
        record = choose_rollback_record(records, args, non_interactive, here)
        backup_folder = record.get("backup_folder") if restore_code_wanted else None
        dump_file = record.get("dump_file") if restore_db_wanted else None
    if bool(backup_folder) != bool(dump_file):
        logging.warning("Only the " + ("code" if backup_folder else "database") + " is restored. Code and database "
                        "of different versions usually do not work together.")

    # Check everything before anything changes.
    code_root = None
    if backup_folder:
        code_root = code_root_of_backup(backup_folder, moodle, record.get("backup_type") if record else None)
        problem = validate_code_backup(code_root)
        if problem:
            logging.error(f"Refusing to restore the code: {problem}.")
            return 1
    db = None
    configphp = None
    rename_from = None
    # Tables the dump was made without (dump_late_tables) and where their rows are
    late_tables_in_dump, late_file, late_ids, late_problem = [], None, {}, None
    if dump_file:
        configphp = os.path.join(full_path, 'config.php')
        if not os.path.isfile(configphp) and code_root:
            configphp = os.path.join(code_root, 'config.php')
        dbname, dbuser, dbpass, dbhost = read_db_settings(config, configphp, non_interactive)
        if record and record.get("dbname") and record["dbname"] != dbname and not args.rollback_rename_db:
            logging.error(f"The run's dump is of database '{record['dbname']}', but the configured database is "
                          f"'{dbname}'. Refusing to restore (--rollback-rename-db loads it into '{dbname}').")
            return 1
        problem = validate_dump(dump_file, dbname, rename=args.rollback_rename_db)
        if problem:
            logging.error(f"Refusing to restore the database: {problem}.")
            return 1
        dump_db = dump_database_name(dump_file)
        rename_from = dump_db if dump_db != dbname else None
        late_tables_in_dump = dump_late_tables(dump_file)
        problem = dump_prefix_problem(dump_file, read_table_prefix(config, configphp), late_tables_in_dump)
        if problem:
            logging.error(f"Refusing to restore the database: {problem}.")
            return 1
        if late_tables_in_dump:
            late_candidate = (record.get("late_dump_file") if record else None) or late_path(dump_file)
            late_problem = validate_late_dump(late_candidate, late_tables_in_dump)
            if late_problem is None and not args.rollback_skip_late:
                late_file, late_ids = late_candidate, read_late_ids(late_candidate)
            elif late_problem and not args.rollback_skip_late and non_interactive:
                logging.error(f"Refusing to restore the database: {late_problem}, so "
                              f"{', '.join(late_tables_in_dump)} would stay empty. Use --rollback-skip-late to "
                              "restore without their rows.")
                return 1
        if not dry_run:
            dbpass = ensure_db_connection(dbname, dbuser, dbpass, non_interactive, dbhost)
        db = (dbname, dbuser, dbpass, dbhost)
    # Which config.php the restored code gets, and whether the backup is of another site.
    live_cfg, backup_cfg, config_differs = {}, {}, False
    live_config_php = os.path.join(full_path, 'config.php')
    if code_root and os.path.isfile(live_config_php) and os.path.isfile(os.path.join(code_root, 'config.php')):
        backup_config_php = os.path.join(code_root, 'config.php')
        live_cfg = ConfigManager.read_moodle_config(live_config_php)
        backup_cfg = ConfigManager.read_moodle_config(backup_config_php)
        with open(live_config_php, 'rb') as a, open(backup_config_php, 'rb') as b:
            config_differs = a.read() != b.read()
    other_wwwroot = backup_cfg.get('wwwroot') if (
        live_cfg.get('wwwroot') and backup_cfg.get('wwwroot')
        and live_cfg['wwwroot'].rstrip('/') != backup_cfg['wwwroot'].rstrip('/')) else None
    # A recorded run of another site (also a database-only one, whose backup config.php is not read).
    other_wwwroot = other_wwwroot or (foreign_wwwroot(record, here) if record else None)
    chown = (config.get('settings', 'chown_user', fallback="www-data"),
             config.get('settings', 'chown_group', fallback="www-data"))

    safety_dump = bool(db) and not args.rollback_no_safety_dump
    # The safety dump is split like an update's dump (dump_late_tables).
    safety_late_tables = resolve_late_tables(config, configphp) if safety_dump else []
    if safety_late_tables is None:
        return 1
    import_jobs, defer_indexes = 1, False
    if db:
        defer_indexes = ConfigManager.get_bool(config, 'settings', 'rollback_defer_indexes', fallback=False)
        import_jobs = parse_import_jobs(config.get('settings', 'rollback_import_jobs', fallback=''))
        if import_jobs is None:
            logging.error(f"rollback_import_jobs must be a whole number from 1 to {MAX_JOBS}. Nothing was changed.")
            return 1
    tuning = None
    if db and ConfigManager.get_bool(config, 'settings', 'rollback_tune_db', fallback=False):
        memory_mode = parse_memory_mode(config.get('settings', 'rollback_tune_db_memory', fallback='ask'))
        if memory_mode is None:
            logging.error("rollback_tune_db_memory must be ask, True or False. Nothing was changed.")
            return 1
        tuning = ImportTuning(db[3], config.get('settings', 'rollback_tune_db_user', fallback='').strip(), dry_run)

    backup_manager = MoodleBackupManager(
        path=path, moodle=moodle, folder_backup_path=folder_backup_path, dry_run=dry_run,
        non_interactive=non_interactive, php_cli_user=config.get('settings', 'php_cli_user', fallback='').strip(),
        db_dump_path=db_dump_path)
    ignore_checks = read_ignore_checks(config)
    if ignore_checks is None:
        sys.exit(1)
    backup_manager.ignore_checks = ignore_checks

    needs = []
    if code_root:
        needs.append(("restored code", path, tree_size(code_root)))
    db_size = None
    if (safety_dump or tuning) and not dry_run:
        size_mb = SystemMonitor().get_database_size_mb(*db)
        db_size = int(size_mb * 1024 * 1024) if size_mb is not None else None
    if safety_dump and db_size is not None:
        needs.append(("safety dump", db_dump_path, db_size))
    if not check_disk_space(needs):
        if args.skip_disk_space_check:
            logging.warning("Continuing despite the low disk space because --skip-disk-space-check is set.")
        elif dry_run:
            logging.warning("[Dry Run] A real run would stop here because of the low disk space.")
        else:
            logging.error("Nothing was changed. Free up space, or use --skip-disk-space-check if the estimate is wrong.")
            return 1

    # Memory settings depend on the machine: apply them only as configured.
    memory_change = ""
    if tuning and tuning.plan(db_size) and tuning.memory:
        suggested = tuning.describe_memory()
        if memory_mode == "true":
            apply_memory = True
        elif memory_mode == "ask" and not non_interactive:
            apply_memory = bool(ApplicationSetup.confirm(
                f"Temporarily raise {suggested} for the import (put back afterwards)?", "n"))
        else:
            apply_memory = False
            logging.info(f"Not changing the memory settings ({suggested}): " + (
                "rollback_tune_db_memory = False." if memory_mode == "false" else
                "nobody can confirm in non-interactive mode; set rollback_tune_db_memory = True to apply them."))
        if apply_memory:
            tuning.include_memory()
            memory_change = suggested

    note = None
    if safety_dump or code_root:
        note = ask_note(args, non_interactive, "Note for what this rollback replaces")
    elif args.note is not None or args.pin:
        logging.warning("--note and --pin are kept with what a rollback replaces; this rollback saves nothing "
                        "(--rollback-no-safety-dump, database only), so they are ignored.")

    # Say exactly what will happen and get an explicit confirmation.
    logging.info(SEPARATOR)
    logging.info("The rollback will:")
    if record:
        logging.info(f"  - restore the run {describe_record(record, here=here)}")
    if safety_dump:
        logging.info(f"  - first save a safety dump of database '{db[0]}' in {db_dump_path}")
        logging.info("    (the site is still up while it runs: changes made meanwhile are not in it)")
    if note or (args.pin and (safety_dump or code_root)):
        logging.info("  - record what it replaces" + (f' with the note "{note}"' if note else "")
                     + (", pinned (keep_backups never removes it)" if args.pin else ""))
    logging.info("  - stop the webserver during the restore")
    if code_root:
        logging.info(f"  - replace the code in {full_path} with {code_root} (the current code is kept next to it)")
        if config_differs:
            logging.info("    the backup's config.php differs from the live one: " + (
                "the backup's is restored (--rollback-backup-config)" if args.rollback_backup_config
                else "the live one is kept"))
        logging.info(f"    owned by {chown[0]}:{chown[1]} (chown_user, chown_group)")
    if db:
        logging.info(f"  - replace ALL data in database '{db[0]}' with {dump_file}")
        logging.info("    (everything written since that dump is lost: grades, submissions, logins)")
        if rename_from:
            logging.info(f"    the dump is of database '{rename_from}': it is loaded into '{db[0]}' "
                         "(--rollback-rename-db)")
        if import_jobs > 1:
            logging.info(f"    loading it over up to {import_jobs} connections, one table each (rollback_import_jobs)")
        if defer_indexes:
            logging.info("    adding each table's secondary indexes after its data (rollback_defer_indexes)")
        if late_file:
            logging.info(f"  - then, with the site back up, load the rows of {', '.join(late_tables_in_dump)} from "
                         f"{late_file} ({os.path.getsize(late_file) / 1024 ** 3:.1f} GB); the site is usable meanwhile")
        elif late_tables_in_dump:
            logging.warning(f"  - leave {', '.join(late_tables_in_dump)} EMPTY: "
                            f"{late_problem or 'their rows are skipped (--rollback-skip-late)'}")
        skipped = dump_skipped_tables(dump_file)
        if skipped:
            logging.warning(f"  - leave {', '.join(skipped)} EMPTY: their rows were left out when the dump was "
                            "made (--dump-skip-tables)")
    if other_wwwroot or rename_from:
        source = f"another site ({other_wwwroot})" if other_wwwroot else f"database '{rename_from}'"
        logging.warning(f"  - this backup looks like it comes from {source}. Not part of any backup:")
        dataroot = live_cfg.get('dataroot') or (ConfigManager.read_moodle_config(live_config_php).get('dataroot')
                                                if os.path.isfile(live_config_php) else None)
        logging.warning(f"    moodledata: copy filedir from the other server to {dataroot or '<dataroot>'}/filedir, "
                        "or uploaded files are missing")
        logging.warning("    links in content still point to the other site: php admin/tool/replace/cli/replace.php "
                        "--search=<old url> --replace=<new url>")
    if tuning:
        logging.info("  - temporarily tune the database server for the import (rollback_tune_db); this affects "
                     "the whole server, not only this database, and is put back afterwards")
        if memory_change:
            logging.info(f"    including {memory_change}")
    logging.info(SEPARATOR)
    if not non_interactive:
        expected = db[0] if db else moodle
        what = "database" if db else "Moodle folder"
        try:
            answer = input(f"Type the {what} name to confirm ({expected}): ").strip()
        except EOFError:
            answer = ""
        if answer != expected:
            logging.warning("Confirmation did not match. Rollback canceled; nothing was changed.")
            return 1

    if dry_run:
        logging.info("[Dry Run] Not taking the instance lock.")
    else:
        _instance_lock = acquire_instance_lock(full_path)  # noqa: F841 (held until exit)

    start_time = time.time()
    child_processes.continue_after_hangup()
    version_before = MoodleVersionChecker(full_path, None, None).get_local_version()
    rollback = Rollback(path, moodle, dry_run, db, import_jobs, defer_indexes, rename_from=rename_from,
                        chown=chown, keep_live_config=not args.rollback_backup_config)
    if safety_dump:
        if not backup_manager.db_dump(*db[:3], False, db_dump_path, db[3], label="before_rollback",
                                      late_tables=safety_late_tables):
            logging.error("The safety dump failed. Nothing was changed.")
            return 1

    service_manager = ServiceManager(dry_run)
    failed_steps = []
    webserver_stopped = False
    tuning_restored = True
    db_restored = False
    late_loaded_early = False
    late_early_ok = True
    try:
        if service_manager.restart_webserver("stop"):
            webserver_stopped = True
        else:
            failed_steps.append("Stopping the webserver")
        if not failed_steps and code_root and not rollback.restore_code(code_root):
            failed_steps.append("Restoring the code")
        if not failed_steps and db:
            if tuning:
                tuning.apply()
            try:
                if not rollback.restore_database(dump_file):
                    failed_steps.append("Restoring the database")
                else:
                    db_restored = True
                    # Before the site starts: new rows must get ids above the late rows still to come.
                    if late_ids and not rollback.set_next_ids(late_ids):
                        # Rows the site writes would take the late rows' ids: load them first instead.
                        logging.warning("Loading the late tables before the site starts instead, so the site "
                                        "stays down longer.")
                        late_loaded_early = True
                        late_early_ok = rollback.load_late(late_file, site_up=False)
            finally:
                # Recorded after the restore steps: a restored database still gets its caches purged.
                tuning_restored = not tuning or tuning.restore()
        if not failed_steps:
            if not run_step("Purging caches", backup_manager.purge_caches):
                logging.warning("Purge the caches manually: php admin/cli/purge_caches.php")
            backup_manager._check_has_errors("after rollback")
    finally:
        # A half-restored database must not be served; everything else is safe to start.
        keep_stopped = webserver_stopped and rollback.db_touched and "Restoring the database" in failed_steps
        if keep_stopped:
            logging.critical("The database restore failed after the old tables were dropped. The webserver was "
                             "left stopped.")
        elif not service_manager.restart_webserver("start"):
            failed_steps.append("Starting the webserver")
        if not tuning_restored:
            failed_steps.append("Restoring the database server settings")
    if not late_early_ok:
        failed_steps.append("Loading the late tables")

    if late_file and db_restored and not late_loaded_early:
        logging.info(SEPARATOR)
        if "Starting the webserver" not in failed_steps:
            logging.info(f"The site is back up, {int(time.time() - start_time)} seconds after the rollback started.")
        if not rollback.load_late(late_file):
            failed_steps.append("Loading the late tables")

    logging.info(SEPARATOR)
    logging.info(f"Rollback finished in {int(time.time() - start_time)} seconds.")
    # What the rollback replaced, as a run of its own: listed by --rollback, restorable by its timestamp.
    record_path = None
    if not dry_run and (rollback.aside_path or backup_manager.dump_file):
        record_path = write_run_record(
            folder_backup_path, moodle, rollback.timestamp, kind=BEFORE_ROLLBACK,
            moodle_path=os.path.realpath(full_path),
            backup_folder=rollback.aside_path, backup_type="partial" if rollback.aside_path else None,
            dump_file=os.path.abspath(backup_manager.dump_file) if backup_manager.dump_file else None,
            late_dump_file=os.path.abspath(backup_manager.late_dump_file) if backup_manager.late_dump_file else None,
            dbname=db[0] if backup_manager.dump_file else None,
            release_before=version_before[0], version_before=version_before[1],
            release_after=MoodleVersionChecker(full_path, None, None).get_local_version()[0],
            rolled_back_to=record["timestamp"] if record else None,
            succeeded=not failed_steps, note=note, pinned=bool(args.pin), **here,
        )
    if record_path:
        logging.info("Undo this rollback with: sudo python3 moodle_updater.py --rollback "
                     f"--rollback-run {rollback.timestamp}")
    if rollback.aside_path:
        logging.info(f"The replaced code is kept at {rollback.aside_path}. Undo with: "
                     f"mv '{full_path}' '{full_path}.broken' && mv '{rollback.aside_path}' '{full_path}'")
    if backup_manager.dump_file:
        undo = f"mariadb -u {db[1]} -p {db[0]} < '{backup_manager.dump_file}'"
        if backup_manager.late_dump_file:
            undo += f" && mariadb -u {db[1]} -p {db[0]} < '{backup_manager.late_dump_file}'"
        logging.info(f"The database before the rollback is saved in {backup_manager.dump_file}"
                     + (f" and {backup_manager.late_dump_file}" if backup_manager.late_dump_file else "")
                     + f". Undo with: {undo}")
    elif rollback.db_touched:
        logging.warning("No safety dump was made (--rollback-no-safety-dump).")
    if keep_backups and (rollback.aside_path or backup_manager.dump_file):
        if failed_steps:
            logging.info("Not removing old rollback backups because the rollback had errors.")
        else:
            logging.info(f"Keeping the newest {keep_backups} replaced code folder(s) and safety dump(s) of "
                         "rollbacks, removing older ones.")
            backup_manager.prune_rollback_backups(keep_backups, rollback.aside_path,
                                                  db[0] if backup_manager.dump_file else None)
    if failed_steps:
        logging.error(f"FAILED STEPS: {', '.join(failed_steps)}")
    if dry_run:
        logging.info("[Dry Run] was enabled! Nothing was changed.")
    return 1 if failed_steps else 0


def main():
    # Parse arguments before anything else so --help works without config,
    # prompts or root, and --dry-run is known before the root check.
    args = parse_args()
    non_interactive = args.non_interactive
    pwd = os.path.dirname(os.path.abspath(__file__))
    child_processes.forward_interrupts()

    # Initialize Application Setup
    setup = ApplicationSetup(
        pwd=pwd,
        config_path=os.path.join(pwd, 'config.ini'),
        config_template_path=os.path.join(pwd, 'config_template.ini'),
        non_interactive=non_interactive,
        dry_run=args.dry_run,
        # A rollback, or changing a run, must never pull and run new code first.
        self_update=not (args.rollback or run_command(args)),
    )

    if run_command(args):
        sys.exit(run_runs_command(args, setup, pwd))
    if args.rollback:
        sys.exit(run_rollback(args, setup, pwd))

    config = setup.config
    dry_run = setup.dry_run
    moodle = setup.moodle
    path = setup.path
    full_path = setup.full_path
    configphppath = setup.configphppath
    chown_user = config.get('settings', 'chown_user', fallback="www-data")
    chown_group = config.get('settings', 'chown_group', fallback="www-data")
    keep_backups = read_keep_backups(config)

    # Get user confirmation for operations
    # alternatively to the confirm action, command line arguments can be used
    dir_backup = resolve_option(args.directory_backup, "Start directory backup process?", "y", non_interactive)
    db_dump = resolve_option(args.db_dump, "Start DB dump process?", "y", non_interactive)
    git_clone = resolve_option(args.git_clone, "Start git clone process?", "y", non_interactive)
    moodle_cli_upgrade = resolve_option(args.moodle_cli_upgrade, "Start moodle cli upgrade process afterwards?", "y", non_interactive)

    logging.info(SEPARATOR)
    logging.info(f"dirbackup: {dir_backup}")
    logging.info(f"dbdump: {db_dump}")
    logging.info(f"gitclone: {git_clone}")
    logging.info(f"moodlecliupgrade: {moodle_cli_upgrade}")
    logging.info(SEPARATOR)

    # Abort if no tasks were selected
    if not dir_backup and not db_dump and not git_clone and not moodle_cli_upgrade:
        logging.warning("No tasks selected. Script aborted.")
        sys.exit(1)

    # Settle the Moodle path before anything (backup manager, config.php path)
    # is derived from it.
    if dir_backup or git_clone:
        logging.info("Preparing Moodle directory path.")
        if not non_interactive and not ApplicationSetup.confirm(f"Is this the correct Moodle directory? {path}", "y"):
            path = input("Please enter a path: ").rstrip("/")
            full_path = os.path.join(path, moodle)
            configphppath = os.path.join(full_path, 'config.php')
            logging.info(f"Using Moodle directory {full_path}")

    folder_backup_path, db_dump_path = resolve_output_paths(config, pwd)

    # The git clone replaces the Moodle code directory and a partial backup copies
    # it: backups or dumps stored inside it, from this run or earlier ones, would be
    # deleted or copied into themselves.
    if dir_backup or git_clone:
        for setting, location in (("folder_backup_path", folder_backup_path), ("db_dump_path", db_dump_path)):
            if is_within(location, full_path):
                logging.error(f"{setting} ({location}) is inside the Moodle code directory {full_path}. "
                              "Choose a location outside of it.")
                sys.exit(1)

    backup_manager = MoodleBackupManager(
        path=path,
        moodle=moodle,
        folder_backup_path=folder_backup_path,
        dry_run=dry_run,
        non_interactive=non_interactive,
        php_cli_user=config.get('settings', 'php_cli_user', fallback='').strip(),
        # Always passed: earlier dumps there must stay out of full backups too.
        db_dump_path=db_dump_path,
    )
    ignore_checks = read_ignore_checks(config)
    if ignore_checks is None:
        sys.exit(1)
    backup_manager.ignore_checks = ignore_checks

    # Keep the lock object referenced for the whole run; closing it releases the lock.
    # A dry run changes nothing, so it neither needs nor creates a lock.
    if dry_run:
        logging.info("[Dry Run] Not taking the instance lock.")
    else:
        os.makedirs(folder_backup_path, exist_ok=True)
        _instance_lock = acquire_instance_lock(full_path)

    # Only new code and the upgrade need the site down; a backup or dump alone is
    # consistent while the site runs, so then the default keeps it online.
    restart_webserver_flag = resolve_option(
        args.restart_webserver, "Stop the webserver during the run (started again at the end)?",
        "y" if git_clone or moodle_cli_upgrade else "n", non_interactive)

    restart_database_flag = False
    moodle_maintenance_mode_flag = False
    restore_submodules_from_backup = False
    restore_plugins_from_backup = False
    # "auto" restores every missing plugin; "manual" prompts y/n per plugin.
    restore_plugins_mode = "auto"

    verbose = resolve_option(args.verbose, "Do you want to enable verbose mode?", "n", non_interactive)

    # Directory backup process
    full_backup = False
    without_files = False
    if dir_backup:
        full_backup = resolve_option(args.full_backup, "Backup entire folder (containing moodle, moodledata, and data)?", "n", non_interactive)
    if full_backup:
        excludes = read_full_backup_excludes(config)
        if excludes is None:
            sys.exit(1)
        path_excludes, data_excludes = excludes
        # filedir in full_backup_exclude_data only makes "leave it out" the default answer.
        files_excluded_by_default = FILEDIR in data_excludes
        data_excludes = [pattern for pattern in data_excludes if pattern != FILEDIR]
        without_files = resolve_option(
            args.full_backup_without_files,
            "Leave out the uploaded files (moodledata/filedir)? A restore from this backup then has no files.",
            "y" if files_excluded_by_default else "n", non_interactive,
            non_interactive_default=files_excluded_by_default)
        dataroot = find_dataroot(configphppath, path)
        backup_manager.configure_full_backup(dataroot, path_excludes, data_excludes, without_files=without_files)
        if without_files:
            logging.warning("The full backup leaves out the uploaded files (moodledata/filedir): a restore from it "
                            "has no files.")
    elif args.full_backup_without_files:
        if dir_backup:
            logging.error("--full-backup-without-files needs --full-backup. Nothing was changed.")
            sys.exit(1)
        logging.warning("--full-backup-without-files has no effect without a directory backup; ignoring it.")

    # Database dump process
    late_tables, skip_tables = [], []
    if db_dump:
        dbname, dbuser, dbpass, dbhost = read_db_settings(config, configphppath, non_interactive)
        late_tables = resolve_late_tables(config, configphppath)
        if late_tables is None:
            sys.exit(1)

        restart_database_flag = resolve_option(args.restart_database, "Restart database before dump?", "n", non_interactive)

        if dry_run:
            logging.info(f"[Dry Run] Would run: mysqlshow to check if DB: {dbname} is accessible with user: {dbuser} on host: {dbhost or 'localhost'}")
        else:
            dbpass = ensure_db_connection(dbname, dbuser, dbpass, non_interactive, dbhost)

        skip_tables = choose_skip_tables(args, non_interactive, dry_run, config, configphppath,
                                         (dbname, dbuser, dbpass, dbhost))
        if skip_tables is None:
            sys.exit(1)
        if skip_tables:
            logging.warning(f"The rows of {', '.join(skip_tables)} are left out of the dump: a rollback to it "
                            "leaves them empty.")
            both = [table for table in skip_tables if table in late_tables]
            if both:
                logging.info(f"{', '.join(both)}: rows skipped, so dump_late_tables does not apply to "
                             f"{'it' if len(both) == 1 else 'them'} in this run.")
    elif args.dump_skip_tables:
        logging.warning("--dump-skip-tables has no effect without a DB dump; ignoring it.")

    # Git clone process
    if git_clone:
        logging.info("Preparing git clone process.")
        repo = config.get('settings', 'repo')
        branch = config.get('settings', 'branch')

        # Settle the branch before the version check uses it.
        if not non_interactive and not ApplicationSetup.confirm(f"Do you want to git checkout {branch}?", "y"):
            branch = input("Please enter custom branch: ")

        # Early, advisory check against the remote; the checked-out tree is checked
        # again before it goes live (refusing a downgrade even if this one can't run).
        checker = MoodleVersionChecker(full_path, repo, branch)
        local_release, local_build = checker.get_local_version()
        remote_release, remote_build = checker.get_remote_version()

        if local_build != "Unknown" and remote_build != "Unknown":
            try:
                if float(remote_build) == float(local_build):
                    logging.info(f"Local Moodle version ({local_release} - (Version: {local_build})) is up-to-date.")
                elif float(remote_build) > float(local_build):
                    logging.info(f"Newer Moodle version available ({remote_release} - (Version: {remote_build}) > {local_release} - (Version: {local_build})). Proceeding with update.")
                else:
                    logging.critical(f"Local Moodle version ({local_release} - (Version: {local_build})) is newer than remote ({remote_release} - (Version: {remote_build})). Skipping update.")
                    sys.exit(1)

            except Exception as e:
                logging.error(f"Error parsing Moodle versions: local='{local_release}', remote='{remote_release}'. Exception: {e}")

        # The new code goes live before upgrade.php runs its own environment check:
        # catch a PHP or database server that is too old while nothing has changed.
        if not verify_requirements(checker, local_release, remote_release,
                                   (dbuser, dbpass, dbhost) if db_dump and not dry_run else None):
            if args.skip_requirements_check:
                logging.warning("Continuing despite unmet requirements because --skip-requirements-check is set.")
            elif dry_run:
                logging.warning("[Dry Run] A real run would stop here because of the unmet requirements.")
            else:
                logging.error("Nothing was changed. Upgrade PHP or the database server first, or use "
                              "--skip-requirements-check if the check is wrong.")
                sys.exit(1)

        # None means "do not write a config.php into the new clone".
        configphp, configphp_mode = None, DEFAULT_CONFIG_PHP_MODE
        if not non_interactive and not ApplicationSetup.confirm(f"Do you want to copy {configphppath} from the old directory?", "y"):
            customconfigphppath = input("Please enter a config.php path [press enter to skip]: ")
            if customconfigphppath:
                configphp, configphp_mode = read_config_php(customconfigphppath)
            else:
                logging.info("Restore of old config.php skipped.")
        else:
            configphp, configphp_mode = read_config_php(configphppath)

        if args.sync_submodules_off:
            sync_submodules = False
        else:
            sync_submodules = resolve_option(False, "Do you want to sync and update all submodules?", "y", non_interactive,
                                             non_interactive_default=True)

        if args.restore_submodules:
            if dir_backup:
                restore_submodules_from_backup = True
                sync_submodules = False
            else:
                logging.error("Cannot restore submodules from backup without directory backup. Please enable --directory-backup to restore submodules from backup.")
                sys.exit(1)
        elif not non_interactive and not sync_submodules and dir_backup:
            restore_submodules_from_backup = ApplicationSetup.confirm("Do you want to restore submodules from the old directory backup?", "y")
        else:
            restore_submodules_from_backup = False

        if args.restore_plugins:
            if dir_backup:
                restore_plugins_from_backup = True
            else:
                logging.error("Cannot restore plugins from backup without directory backup. Please enable --directory-backup to restore plugins from backup.")
                sys.exit(1)
        elif not non_interactive:
            restore_plugins_from_backup = ApplicationSetup.confirm("Do you want to restore third-party plugins from the old directory backup?")
            if restore_plugins_from_backup and not dir_backup:
                # Plugin restore needs a directory backup to copy from — force an explicit y/n.
                enable_dir_backup = ApplicationSetup.confirm("Restoring plugins requires a directory backup. Enable directory backup now?", "y")
                if enable_dir_backup:
                    dir_backup = True
                    full_backup = False
                    logging.info("Directory backup enabled to support plugin restore.")
                else:
                    restore_plugins_from_backup = False
                    logging.info("Plugin restore skipped because directory backup was not enabled.")
        else:
            restore_plugins_from_backup = False

        # Decide how plugins get selected: restore everything, or choose per plugin.
        if restore_plugins_from_backup:
            if args.restore_plugins_manual:
                if non_interactive:
                    logging.error("--restore-plugins-manual requires interactive input and cannot be used in non-interactive mode.")
                    sys.exit(1)
                restore_plugins_mode = "manual"
            elif not non_interactive and not args.restore_plugins:
                # Only prompt for the mode when the restore itself was chosen interactively.
                restore_all = ApplicationSetup.confirm(
                    "Restore all missing plugins automatically? (No lets you choose each one)")
                restore_plugins_mode = "auto" if restore_all else "manual"

    if not git_clone:
        for flag, enabled in (("--restore-submodules", args.restore_submodules), ("--restore-plugins", args.restore_plugins)):
            if enabled:
                logging.warning(f"{flag} has no effect without --git-clone; ignoring it.")

    if moodle_cli_upgrade:
        moodle_maintenance_mode_flag = resolve_option(args.enable_maintenance_mode, "Enable Moodle Maintenance Mode during Moodle CLI Upgrade?", "y", non_interactive)
        force_continue = resolve_option(args.force_continue, "Auto-continue even if Moodle system check reports errors?", "n", non_interactive)

    note = None
    if dir_backup or db_dump:
        note = ask_note(args, non_interactive, "Note for this backup")
    elif args.note is not None or args.pin:
        logging.warning("--note and --pin are kept with a backup or dump; this run makes neither, so they are ignored.")
    if note:
        logging.info(f'Note: "{note}"')
    if args.pin and (dir_backup or db_dump):
        logging.info("This run's backup and dump are pinned: keep_backups never removes them.")

    # Before anything is changed: a disk that fills up halfway through the backup,
    # dump or clone leaves the run failed and the server short of space.
    if dir_backup or git_clone or db_dump:
        logging.info("Estimating the disk space needed...")
        needs = estimate_space_needs(
            backup_manager, dir_backup, full_backup, git_clone, db_dump, db_dump_path,
            # A dry run never connects to the database.
            db=(dbname, dbuser, dbpass, dbhost) if db_dump and not dry_run else None)
        if not check_disk_space(needs):
            if args.skip_disk_space_check:
                logging.warning("Continuing despite the low disk space because --skip-disk-space-check is set.")
            elif dry_run:
                logging.warning("[Dry Run] A real run would stop here because of the low disk space.")
            else:
                logging.error("Nothing was changed. Free up space, or use --skip-disk-space-check if the estimate "
                              "is wrong.")
                sys.exit(1)

    if not non_interactive and not ApplicationSetup.confirm("Do you want to confirm the installation?"):
        logging.warning("User canceled the operation.")
        sys.exit(1)
    # Start operations
    start_time = time.time()
    run_timestamp = time.strftime('%Y-%m-%d-%H-%M-%S')
    logging.info(f"Started at {time.strftime('%Y-%m-%d %H:%M:%S')}")
    child_processes.continue_after_hangup()
    version_before = MoodleVersionChecker(full_path, None, None).get_local_version()

    service_manager = ServiceManager(dry_run)  # Create an instance

    # Check the current site while it still runs the old code: what fails here is a
    # known problem and does not count in the checks around the upgrade. Without a
    # clone, the check before the upgrade already sees this code.
    if moodle_cli_upgrade and git_clone:
        backup_manager.baseline_check()

    # Everything from stopping the webserver to starting it again runs inside
    # try/finally, so the site comes back even after an unexpected error, sys.exit
    # or Ctrl-C (also during the stop itself). The webserver stays down until the
    # CLI upgrade and its checks are done, so no request ever reaches new code
    # running against an old or half-upgraded database.
    failed_steps = []
    webserver_stop_attempted = webserver_stopped = False
    multithreading, lanes_runtime = False, 0
    try:
        if restart_webserver_flag:
            webserver_stop_attempted = True
            if service_manager.restart_webserver("stop"):
                webserver_stopped = True
            else:
                failed_steps.append("Stopping the webserver")

        if restart_database_flag and not failed_steps:
            if service_manager.restart_database("restart"):
                time.sleep(2)  # Pause to ensure the DB is fully ready
            else:
                failed_steps.append("Restarting the database")

        if failed_steps:
            logging.error(f"Not starting the update because a preparation step failed: {', '.join(failed_steps)}. "
                          "Nothing was changed.")
        else:
            # Build independent lanes of work. Backup and clone share a lane because
            # the clone replaces the code the backup protects; the dump runs alongside.
            # The clone is only *prepared* here: it goes live below, once every lane
            # (the dump included) has succeeded.
            lanes = []
            if dir_backup and git_clone:
                lanes.append(("Directory backup and git clone", partial(
                    backup_manager.dir_backup_and_prepare_clone, configphp, full_backup, repo, branch,
                    sync_submodules, restore_submodules_from_backup, configphp_mode)))
            elif dir_backup:
                lanes.append(("Directory backup", partial(backup_manager.dir_backup, full_backup)))
            elif git_clone:
                lanes.append(("Git clone", partial(
                    backup_manager.prepare_clone, configphp, repo, branch, sync_submodules,
                    restore_submodules_from_backup, False, configphp_mode)))
            if db_dump:
                lanes.append(("Database dump", partial(backup_manager.db_dump, dbname, dbuser, dbpass, verbose, db_dump_path,
                                                       dbhost, late_tables=late_tables,
                                                       skip_tables=skip_tables)))

            multithreading = len(lanes) > 1
            lanes_start = time.time()
            if multithreading:
                logging.info(f"Starting {' and '.join(name.lower() for name, _ in lanes)} (multithreaded).")
                results = run_steps_concurrently(lanes)
            else:
                results = {}
                for name, func in lanes:
                    logging.info(f"Starting {name.lower()}")
                    results[name] = run_step(name, func)
            lanes_runtime = int(time.time() - lanes_start)
            failed_steps.extend(name for name, ok in results.items() if not ok)

            if git_clone:
                if failed_steps:
                    logging.error(f"Not putting the new code in place because a previous step failed: {', '.join(failed_steps)}. "
                                  "The existing Moodle code was left untouched.")
                    backup_manager.discard_clone()
                elif restore_plugins_from_backup and not run_step(
                        "Plugin restore", backup_manager.restore_plugins, chown_user, chown_group,
                        full_backup=full_backup if dir_backup else False, selection_mode=restore_plugins_mode,
                        target_root=backup_manager.staged_clone):
                    failed_steps.append("Plugin restore")
                    logging.error("Not putting the new code in place because the plugin restore failed. "
                                  "The existing Moodle code was left untouched.")
                    backup_manager.discard_clone()
                elif not run_step("Putting the new code in place", backup_manager.commit_clone, chown_user, chown_group):
                    failed_steps.append("Putting the new code in place")

            if moodle_cli_upgrade:
                if failed_steps:
                    # The upgrade changes the database schema and cannot be undone; never
                    # run it without the backups and code it depends on.
                    logging.error(f"Skipping Moodle CLI upgrade because a previous step failed: {', '.join(failed_steps)}. "
                                  "Fix the problem and re-run with --moodle-cli-upgrade.")
                    failed_steps.append("Moodle CLI upgrade (skipped)")
                elif not run_step("Moodle CLI upgrade", backup_manager.moodle_cli_upgrade, moodle_maintenance_mode_flag, force_continue):
                    failed_steps.append("Moodle CLI upgrade")
    finally:
        # A clone that was prepared but never put in place (failure, Ctrl-C) holds a
        # copy of config.php: remove it.
        backup_manager.discard_clone()
        # A failed stop means the webserver may still be up: start it without asking.
        start_webserver = webserver_stop_attempted and (
            not webserver_stopped or confirm_webserver_start(failed_steps, non_interactive))
        if start_webserver and not service_manager.restart_webserver("start"):
            failed_steps.append("Starting the webserver")
        if backup_manager.live_tree_missing:
            logging.critical(f"{full_path} is missing; see the CRITICAL message above for how to restore the previous code.")

    # Ties this run's backup and dump together for a later --rollback.
    if not dry_run and (backup_manager.backup_folder or backup_manager.dump_file):
        write_run_record(
            folder_backup_path, moodle, run_timestamp,
            moodle_path=os.path.realpath(full_path),
            backup_folder=os.path.abspath(backup_manager.backup_folder) if backup_manager.backup_folder else None,
            backup_type=("full" if full_backup else "partial") if backup_manager.backup_folder else None,
            dump_file=os.path.abspath(backup_manager.dump_file) if backup_manager.dump_file else None,
            late_dump_file=os.path.abspath(backup_manager.late_dump_file) if backup_manager.late_dump_file else None,
            dbname=dbname if db_dump else None,
            release_before=version_before[0], version_before=version_before[1],
            release_after=MoodleVersionChecker(full_path, None, None).get_local_version()[0],
            repo=repo if git_clone else None, branch=branch if git_clone else None,
            succeeded=not failed_steps, note=note, pinned=bool(args.pin),
            skipped_tables=skip_tables if backup_manager.dump_file and skip_tables else None,
            without_files=True if backup_manager.backup_folder and full_backup and without_files else None,
            data_source=backup_manager.data_source,
            **site_origin(configphppath),
        )
        if note:
            logging.info(f'Note of this run: "{note}"')

    if keep_backups and (backup_manager.backup_folder or backup_manager.dump_file):
        if failed_steps:
            logging.info("Not removing old backups because the run had errors.")
        else:
            logging.info(f"Keeping the newest {keep_backups} backup(s) of each kind, removing older ones.")
            backup_manager.prune_old_backups(keep_backups, dbname if db_dump else None)

    runtime = int(time.time() - start_time)  # Convert to integer seconds
    log_run_summary(backup_manager, runtime, lanes_runtime if multithreading else None)
    if backup_manager.maintenance_disable_failed:
        logging.critical("Moodle maintenance mode is still enabled; see the CRITICAL message above.")
    if webserver_stop_attempted and not start_webserver:
        logging.warning("The webserver was left stopped as requested.")

    if failed_steps:
        logging.info(SEPARATOR)
        logging.error(f"FAILED STEPS: {', '.join(failed_steps)}")

    logging.info(SEPARATOR)
    logging.info("Finished at %s", time.strftime("%Y-%m-%d %H:%M:%S"))

    if dry_run:
        logging.info(SEPARATOR)
        logging.info("[Dry Run] was enabled!")
        logging.info(SEPARATOR)

    sys.exit(1 if failed_steps else 0)

if __name__ == "__main__":
    main()
