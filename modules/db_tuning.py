"""Temporarily tune the database server for a large dump import (--rollback).

Opt-in with rollback_tune_db = True. Changing global settings needs an admin
account, not the Moodle user: by default the client connects as the user running
the script (root) without a password, which works with MariaDB's unix_socket login
and with credentials in /root/.my.cnf. Every changed value is put back afterwards,
and the commands to put them back by hand are logged before anything changes.

Memory-related settings (buffer pool, redo log) depend on the machine. They are
only suggested for a database server on this machine, sized from its free memory,
disk and the database size, and applied according to rollback_tune_db_memory
(ask / True / False). Permanent values for my.cnf are only recommended in the log.
"""
import logging
import os
import shutil
import subprocess

from modules.db_tools import db_host_args, resolve_db_tool, sanitize_db_output
from modules.requirements import parse_version, version_at_least

MIB = 1024 * 1024
GIB = 1024 * MIB
# Buffer pool sizes are rounded to this (the default chunk size).
CHUNK = 128 * MIB
LOCAL_HOSTS = ("", "localhost", "127.0.0.1", "::1")
MEMINFO_PATH = "/proc/meminfo"
CNF_CANDIDATES = ("/etc/mysql/mariadb.conf.d/50-server.cnf", "/etc/mysql/mysql.conf.d/mysqld.cnf")
MEMORY_MODES = ("ask", "true", "false")


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _flush_log(original):
    # 1 (and MariaDB's 3) flush the redo log on every commit; 2 once per second.
    return "2" if original in ("1", "3") else None


def _sync_binlog(original):
    return "0" if original != "0" else None


def _at_least(target):
    def wanted(original):
        current = _int(original)
        return str(target) if current is None or current < target else None
    return wanted


# (variable, function from the current value to the import value, or None to leave it)
IMPORT_SETTINGS = (
    ("innodb_flush_log_at_trx_commit", _flush_log),
    ("sync_binlog", _sync_binlog),
    ("max_allowed_packet", _at_least(GIB)),
    ("net_read_timeout", _at_least(600)),
    ("net_write_timeout", _at_least(600)),
)


def set_global_sql(name, value):
    return f"SET GLOBAL {name} = {value};"


def parse_memory_mode(value):
    """'ask', 'true' or 'false' from the rollback_tune_db_memory setting, or None if invalid."""
    value = (value or "").strip().lower()
    aliases = {"": "ask", "yes": "true", "on": "true", "1": "true", "no": "false", "off": "false", "0": "false"}
    value = aliases.get(value, value)
    return value if value in MEMORY_MODES else None


def human_size(size):
    """Size in the form my.cnf accepts: 2G, 1536M."""
    return f"{size // GIB}G" if size % GIB == 0 else f"{-(-size // MIB)}M"


def _round_up(size, step):
    return -(-size // step) * step


def _round_down(size, step):
    return size // step * step


def read_meminfo(path=None):
    """{'MemTotal': bytes, 'MemAvailable': bytes} from /proc/meminfo, or None (not Linux)."""
    try:
        with open(path or MEMINFO_PATH) as f:
            info = {}
            for line in f:
                key, _, rest = line.partition(":")
                parts = rest.split()
                if parts and parts[0].isdigit():
                    info[key] = int(parts[0]) * 1024  # the values are in kB
    except OSError:
        return None
    return info if "MemTotal" in info and "MemAvailable" in info else None


def plan_memory(db_size, buffer_pool, redo, redo_dynamic, meminfo, datadir_free):
    """Decide memory settings from what is known. Returns (temporary, permanent, notes):
    temporary {variable: bytes} to set for the import, permanent {variable: bytes} to
    recommend for my.cnf, and notes explaining what was left out. redo is
    (variable, current bytes). Any of the measurements may be None (unknown)."""
    temporary, permanent, notes = {}, {}, []
    if not db_size:
        return temporary, permanent, ["the database size is unknown"]

    # Buffer pool: room for the whole database plus its indexes while loading.
    need = _round_up(int(db_size * 1.25), CHUNK)
    if buffer_pool is not None and need > buffer_pool:
        def worth_it(size):
            return size >= buffer_pool * 1.25 and size - buffer_pool >= 256 * MIB
        recommended = need if meminfo is None else min(need, _round_down(meminfo["MemTotal"] // 2, CHUNK))
        if worth_it(recommended):
            permanent["innodb_buffer_pool_size"] = recommended
        if meminfo is None:
            notes.append("the free memory of the database server is unknown, so the buffer pool is not changed")
        else:
            # At most half of the memory that is free right now.
            target = min(need, _round_down(buffer_pool + meminfo["MemAvailable"] // 2, CHUNK))
            if worth_it(target):
                temporary["innodb_buffer_pool_size"] = target
            else:
                notes.append("not enough free memory to enlarge the buffer pool")

    # Redo log: a larger one means fewer checkpoints during a large import.
    name, current = redo
    target = 2 * GIB if db_size >= 20 * GIB else GIB if db_size >= GIB else None
    if target and current is not None and current < target:
        permanent[name] = target
        if not redo_dynamic:
            notes.append(f"{name} can only be changed with a restart on this server version")
        elif datadir_free is None:
            notes.append("the free disk space of the database server is unknown, so the redo log is not changed")
        elif datadir_free < 2 * target:
            notes.append("not enough free disk space to enlarge the redo log")
        else:
            temporary[name] = target
    return temporary, permanent, notes


class ImportTuning:
    """plan() before the confirmation, apply() before the import, restore() afterwards
    (also after a failure). A setting that cannot be changed is skipped with a
    warning: the import still works, only slower or with the server's own limits."""

    def __init__(self, dbhost=None, user=None, dry_run=False):
        self.dbhost = dbhost
        self.user = user or None
        self.dry_run = dry_run
        # {variable: (original, import value)} that apply() will set; None until plan() read the server
        self.planned = None
        # Memory settings suggested by plan(); only applied after include_memory()
        self.memory = {}
        # {variable: original value} of what was actually changed
        self.changed = {}

    @property
    def local(self):
        return (self.dbhost or "").strip().lower() in LOCAL_HOSTS

    def _mysql(self, sql):
        command = [resolve_db_tool('mariadb', 'mysql')]
        if self.user:
            command += ['-u', self.user]
        command += [*db_host_args(self.dbhost), '-N', '-B', '-e', sql]
        # No password from us: the admin login comes from the socket or ~/.my.cnf,
        # never from the Moodle user's MYSQL_PWD.
        env = {k: v for k, v in os.environ.items() if k != 'MYSQL_PWD'}
        return subprocess.run(command, capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)

    def _select(self, *expressions):
        """Values of the expressions as strings, or (None, error)."""
        result = self._mysql("SELECT " + ", ".join(expressions) + ";")
        values = result.stdout.rstrip("\n").split("\t") if result.returncode == 0 else []
        if len(values) != len(expressions):
            return None, sanitize_db_output(result.stderr, None) or "unexpected answer"
        return values, None

    def _who(self):
        return f"as {self.user}" if self.user else "as the local admin (socket or ~/.my.cnf)"

    def plan(self, db_size=None):
        """Read the server's settings and decide what to change. Returns False if they
        could not be read (the import then runs untuned)."""
        names = [name for name, _ in IMPORT_SETTINGS]
        if self.dry_run:
            logging.info(f"[Dry Run] Would temporarily set {', '.join(names)} on the database server for the import, "
                         "and check its memory settings")
            return False

        values, error = self._select(*(f"@@GLOBAL.{name}" for name in names))
        if values is None:
            logging.warning(f"Could not read the database server settings {self._who()}: {error}. "
                            "The dump will be loaded without tuning.")
            return False
        self.planned = {}
        for (name, wanted), original in zip(IMPORT_SETTINGS, values, strict=True):
            value = wanted(original)
            if value is not None:
                self.planned[name] = (original, value)
        self._plan_memory(db_size)
        return True

    def _plan_memory(self, db_size):
        values, error = self._select("@@version", "@@GLOBAL.innodb_buffer_pool_size",
                                     "@@GLOBAL.innodb_log_file_size", "@@datadir")
        if values is None:
            logging.warning(f"Could not read the memory settings of the database server: {error}")
            return
        version, buffer_pool, log_file_size, datadir = values
        mariadb = "mariadb" in version.lower()
        parsed = parse_version(version) or (0,)
        if not mariadb and version_at_least(parsed, (8, 0, 30)):
            capacity, _ = self._select("@@GLOBAL.innodb_redo_log_capacity")
            redo = ("innodb_redo_log_capacity", _int(capacity[0]) if capacity else None)
            redo_dynamic = True
        else:
            redo = ("innodb_log_file_size", _int(log_file_size))
            redo_dynamic = mariadb and version_at_least(parsed, (10, 9))

        meminfo = datadir_free = None
        if self.local:
            meminfo = read_meminfo()
            try:
                datadir_free = shutil.disk_usage(datadir).free
            except OSError:
                datadir_free = None
        temporary, permanent, notes = plan_memory(db_size, _int(buffer_pool), redo, redo_dynamic,
                                                  meminfo, datadir_free)
        if not self.local and (temporary or permanent):
            notes.append("the database server is not on this machine, so its memory settings are not changed")
            temporary = {}
        current = {"innodb_buffer_pool_size": buffer_pool, redo[0]: str(redo[1])}
        self.memory = {name: (current[name], str(size)) for name, size in temporary.items()}

        if permanent:
            where = next((path for path in CNF_CANDIDATES if self.local and os.path.isfile(path)), None)
            logging.info(f"The database is {db_size / GIB:.1f} GB; " + ", ".join(
                f"{name} is {human_size(int(current[name]))}" for name in permanent) +
                (f", and this machine has {meminfo['MemTotal'] / GIB:.0f} GB RAM" if meminfo else "") + ".")
            logging.info("For faster imports (and daily use) consider adding to the [mysqld] section of "
                         f"{where or 'the database server my.cnf'} and restarting the database server:")
            for name, size in permanent.items():
                logging.info(f"  {name} = {human_size(size)}")
        for note in notes:
            logging.info(f"Memory tuning: {note}.")

    def describe_memory(self):
        return ", ".join(f"{name} {human_size(int(original))} -> {human_size(int(value))}"
                         for name, (original, value) in self.memory.items())

    def include_memory(self):
        """Also apply the suggested memory settings."""
        if self.planned is not None:
            self.planned.update(self.memory)

    def apply(self):
        """Change the planned settings. Returns True if any was changed."""
        if self.dry_run or self.planned is None:
            return False
        if not self.planned:
            logging.info("The database server settings are already suitable for the import.")
            return False

        # Logged first, so the server can be put back by hand even after a kill -9.
        revert = " ".join(set_global_sql(name, original) for name, (original, _) in self.planned.items())
        logging.info(f"Tuning the database server for the import. To undo by hand: {revert}")
        for name, (original, value) in self.planned.items():
            result = self._mysql(set_global_sql(name, value))
            if result.returncode != 0:
                logging.warning(f"Could not set {name} {self._who()}: "
                                f"{sanitize_db_output(result.stderr, None)}. Continuing without it.")
                continue
            if name in self.memory:
                # The server may round or cap the value (e.g. innodb_buffer_pool_size_max).
                actual, _ = self._select(f"@@GLOBAL.{name}")
                if actual and actual[0] == original:
                    logging.warning(f"The database server kept {name} at {human_size(int(original))}.")
                    continue
                if actual:
                    value = actual[0]
            self.changed[name] = original
            shown = (lambda v: human_size(int(v))) if name in self.memory else str
            logging.info(f"  {name}: {shown(original)} -> {shown(value)}")
        return bool(self.changed)

    def restore(self):
        """Put every changed setting back. Returns False if any could not be."""
        if not self.changed:
            return True
        failed = []
        for name, value in list(self.changed.items()):
            result = self._mysql(set_global_sql(name, value))
            if result.returncode != 0:
                failed.append(name)
                logging.error(f"Could not restore {name}: {sanitize_db_output(result.stderr, None)}")
            else:
                del self.changed[name]
        if failed:
            logging.critical("The database server is still tuned for the import. Restore it by hand (or restart "
                             "the database server): " + " ".join(
                                 set_global_sql(name, self.changed[name]) for name in failed))
            return False
        logging.info("Database server settings restored.")
        return True
