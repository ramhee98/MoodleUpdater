"""Temporarily tune the database server for a large dump import (--rollback).

Opt-in with rollback_tune_db = True. Changing global settings needs an admin
account, not the Moodle user: by default the client connects as the user running
the script (root) without a password, which works with MariaDB's unix_socket login
and with credentials in /root/.my.cnf. Every changed value is put back afterwards,
and the commands to put them back by hand are logged before anything changes.
"""
import logging
import os
import subprocess

from modules.db_tools import db_host_args, resolve_db_tool, sanitize_db_output

GIB = 1024 * 1024 * 1024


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


class ImportTuning:
    """apply() before the import, restore() afterwards (also after a failure).
    A setting that cannot be changed is skipped with a warning: the import still
    works, only slower or with the server's own limits."""

    def __init__(self, dbhost=None, user=None, dry_run=False):
        self.dbhost = dbhost
        self.user = user or None
        self.dry_run = dry_run
        # {variable: original value} of what was actually changed
        self.changed = {}

    def _mysql(self, sql):
        command = [resolve_db_tool('mariadb', 'mysql')]
        if self.user:
            command += ['-u', self.user]
        command += [*db_host_args(self.dbhost), '-N', '-B', '-e', sql]
        # No password from us: the admin login comes from the socket or ~/.my.cnf,
        # never from the Moodle user's MYSQL_PWD.
        env = {k: v for k, v in os.environ.items() if k != 'MYSQL_PWD'}
        return subprocess.run(command, capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)

    def _who(self):
        return f"as {self.user}" if self.user else "as the local admin (socket or ~/.my.cnf)"

    def apply(self):
        """Change the settings for the import. Returns True if any was changed."""
        names = [name for name, _ in IMPORT_SETTINGS]
        if self.dry_run:
            logging.info(f"[Dry Run] Would temporarily set {', '.join(names)} on the database server for the import")
            return False

        result = self._mysql("SELECT " + ", ".join(f"@@GLOBAL.{name}" for name in names) + ";")
        values = result.stdout.strip().split("\t") if result.returncode == 0 else []
        if len(values) != len(names):
            logging.warning(f"Could not read the database server settings {self._who()}: "
                            f"{sanitize_db_output(result.stderr, None) or 'unexpected answer'}. "
                            "The dump is loaded without tuning.")
            return False
        original = dict(zip(names, values, strict=True))

        planned = {}
        for name, wanted in IMPORT_SETTINGS:
            value = wanted(original[name])
            if value is not None:
                planned[name] = value
        if not planned:
            logging.info("The database server settings are already suitable for the import.")
            return False

        # Logged first, so the server can be put back by hand even after a kill -9.
        revert = " ".join(set_global_sql(name, original[name]) for name in planned)
        logging.info(f"Tuning the database server for the import. To undo by hand: {revert}")
        for name, value in planned.items():
            result = self._mysql(set_global_sql(name, value))
            if result.returncode != 0:
                logging.warning(f"Could not set {name} {self._who()}: "
                                f"{sanitize_db_output(result.stderr, None)}. Continuing without it.")
                continue
            self.changed[name] = original[name]
            logging.info(f"  {name}: {original[name]} -> {value}")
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
