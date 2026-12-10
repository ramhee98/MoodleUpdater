import argparse

from modules.application_setup import ApplicationSetup

INTERACTIVE_DEFAULT = "default: True unless non-interactive is set then default: False"


def build_parser():
    """Build the command-line parser. Every flag is a plain on-switch; anything not
    passed is asked interactively or falls back to its non-interactive default."""
    parser = argparse.ArgumentParser(
        prog="moodle_updater.py",
        description="Back up, update and upgrade a Moodle instance.",
    )
    parser.add_argument("--non-interactive", action="store_true",
                        help="Run in non-interactive mode, never prompt (default: False)")
    parser.add_argument("--directory-backup", action="store_true",
                        help=f"Start directory backup process ({INTERACTIVE_DEFAULT})")
    parser.add_argument("--db-dump", action="store_true",
                        help=f"Start DB dump process ({INTERACTIVE_DEFAULT})")
    parser.add_argument("--git-clone", action="store_true",
                        help=f"Start git clone process ({INTERACTIVE_DEFAULT})")
    parser.add_argument("--moodle-cli-upgrade", action="store_true",
                        help=f"Start Moodle CLI upgrade process afterwards ({INTERACTIVE_DEFAULT})")
    parser.add_argument("--enable-maintenance-mode", action="store_true",
                        help=f"Enable Moodle Maintenance Mode during CLI Upgrade ({INTERACTIVE_DEFAULT})")
    parser.add_argument("--force-continue", action="store_true",
                        help="Auto-continue even if system check reports errors (default: False)")
    parser.add_argument("--restart-webserver", action="store_true",
                        help="Stop the webserver for the whole update (including the CLI upgrade) and start it again at the end "
                             "(default: asked interactively, yes for a git clone or CLI upgrade, no for backup-only "
                             "runs; False when non-interactive)")
    parser.add_argument("--dump-skip-tables", metavar="NAMES",
                        help="Leave the rows of these tables out of the DB dump (names without the table prefix, "
                             "comma separated; their structure stays, so a rollback leaves them empty). Asked "
                             "interactively when not given; \"\" skips nothing")
    parser.add_argument("--restart-database", action="store_true",
                        help="Restart the MariaDB/MySQL service before the dump (default: False)")
    parser.add_argument("--verbose", action="store_true",
                        help="Enable verbose mode (default: False)")
    parser.add_argument("--full-backup", action="store_true",
                        help="Backup entire folder (containing moodle, moodledata, and data) (default: False) "
                             "(used only if --directory-backup is set)")
    parser.add_argument("--full-backup-without-files", action="store_true",
                        help="Leave the uploaded files (moodledata/filedir) out of the full backup, e.g. for a copy "
                             "to a test server (default: False) (needs --full-backup)")
    parser.add_argument("--sync-submodules-off", action="store_true",
                        help="Disable syncing and updating of all submodules (default: False)")
    parser.add_argument("--restore-submodules", action="store_true",
                        help="Restore git submodules from backup (default: False) (needs --directory-backup enabled) "
                             "(if enabled --sync-submodules-off is set to True)")
    parser.add_argument("--restore-plugins", action="store_true",
                        help="Copy third-party plugins present in the directory backup but missing from the new clone "
                             "(default: False) (needs --directory-backup and --git-clone enabled)")
    parser.add_argument("--restore-plugins-manual", action="store_true",
                        help="Prompt y/n for each plugin instead of restoring all (default: False) "
                             "(used only with --restore-plugins)")
    parser.add_argument("--skip-disk-space-check", action="store_true",
                        help="Start even if the estimated backup, dump and clone sizes do not fit on disk (default: False)")
    parser.add_argument("--skip-requirements-check", action="store_true",
                        help="Update even if PHP, the database server or the installed Moodle version is older than "
                             "the target version requires (default: False)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Run in dry run mode, no changes are made and root is not required (default: False)")
    parser.add_argument("--note", metavar="TEXT",
                        help="Why this backup is made, stored with the run and shown in the run list (asked "
                             "interactively when a backup or dump is made; one line, at most 200 characters)")
    parser.add_argument("--pin", action="store_true",
                        help="Keep this run's backup and dump: keep_backups never removes or counts them "
                             "(default: False)")
    runs = parser.add_argument_group(
        "runs", "Look at or change earlier runs without updating or rolling back.")
    runs.add_argument("--list-runs", action="store_true",
                      help="List the runs with their backups, dumps, notes, pins and sizes")
    runs.add_argument("--pin-run", metavar="TIMESTAMP",
                      help="Pin an earlier run (with --note, also set its note)")
    runs.add_argument("--unpin-run", metavar="TIMESTAMP",
                      help="Unpin an earlier run (with --note, also set its note)")
    runs.add_argument("--note-run", metavar="TIMESTAMP",
                      help="Set the note of an earlier run to --note (--note \"\" removes it)")
    runs.add_argument("--delete-run", metavar="TIMESTAMP",
                      help="Delete an earlier run: its backup, dump and record (asks first; not for pinned runs; "
                           "--dry-run shows what would go)")
    rollback = parser.add_argument_group(
        "rollback", "Restore the code and database of an earlier run. Only works if allow_rollback = True is set "
                    "in config.ini, and cannot be combined with the update options.")
    rollback.add_argument("--rollback", action="store_true",
                          help="Restore an earlier run's directory backup and DB dump (asks which one)")
    rollback.add_argument("--rollback-run", metavar="TIMESTAMP|latest",
                          help="The run to restore, by the timestamp of its run record or 'latest' "
                               "(required with --non-interactive)")
    rollback.add_argument("--rollback-backup", metavar="DIR",
                          help="Restore the code from this directory backup instead of a recorded run")
    rollback.add_argument("--rollback-dump", metavar="FILE",
                          help="Restore the database from this dump instead of a recorded run")
    rollback.add_argument("--rollback-code-only", action="store_true",
                          help="Restore only the code of the chosen run, not its database")
    rollback.add_argument("--rollback-db-only", action="store_true",
                          help="Restore only the database of the chosen run, not its code")
    rollback.add_argument("--rollback-no-safety-dump", action="store_true",
                          help="Do not dump the current database before replacing it (default: False)")
    rollback.add_argument("--rollback-skip-late", action="store_true",
                          help="Do not load the rows of the dump's late tables (dump_late_tables) after the site is "
                               "back up: they stay empty (default: False)")
    rollback.add_argument("--rollback-rename-db", action="store_true",
                          help="Load a dump of a database with another name (e.g. from another server) into the "
                               "configured database (default: False)")
    rollback.add_argument("--rollback-backup-config", action="store_true",
                          help="Restore the backup's config.php instead of keeping the live one (default: False)")
    return parser


# Options that belong to an update run and make no sense together with --rollback.
UPDATE_OPTIONS = ("directory_backup", "db_dump", "git_clone", "moodle_cli_upgrade", "enable_maintenance_mode",
                  "force_continue", "restart_webserver", "restart_database", "full_backup", "sync_submodules_off",
                  "restore_submodules", "restore_plugins", "restore_plugins_manual", "skip_requirements_check",
                  "dump_skip_tables", "full_backup_without_files")
RUN_COMMANDS = ("list_runs", "pin_run", "unpin_run", "note_run", "delete_run")
ROLLBACK_OPTIONS = ("rollback_run", "rollback_backup", "rollback_dump", "rollback_code_only", "rollback_db_only",
                    "rollback_no_safety_dump", "rollback_skip_late", "rollback_rename_db",
                    "rollback_backup_config")


def _flag(name):
    return "--" + name.replace("_", "-")


def run_command(args):
    """The runs command given (--list-runs, --pin-run, --unpin-run, --note-run), or None."""
    for name in RUN_COMMANDS:
        if getattr(args, name):
            return name
    return None


def validate_args(args, parser):
    """Reject option combinations that are contradictory (exits with code 2)."""
    commands = [_flag(name) for name in RUN_COMMANDS if getattr(args, name)]
    if commands:
        if len(commands) > 1:
            parser.error(f"{', '.join(commands)} exclude each other")
        # --dry-run only makes sense for the one command that changes files on disk.
        excluded = ("rollback", "pin") + (() if args.delete_run else ("dry_run",))
        others = [_flag(name) for name in UPDATE_OPTIONS + ROLLBACK_OPTIONS + excluded if getattr(args, name)]
        if others:
            parser.error(f"{commands[0]} cannot be combined with {', '.join(others)}")
        if args.note is not None and (args.list_runs or args.delete_run):
            parser.error(f"{commands[0]} does not take --note")
        if args.note_run and args.note is None:
            parser.error("--note-run needs --note \"text\" (--note \"\" removes the note)")
        return args
    if args.rollback:
        update = [_flag(name) for name in UPDATE_OPTIONS if getattr(args, name)]
        if update:
            parser.error(f"--rollback cannot be combined with update options: {', '.join(update)}")
        if args.rollback_code_only and args.rollback_db_only:
            parser.error("--rollback-code-only and --rollback-db-only exclude each other")
        manual = args.rollback_backup or args.rollback_dump
        if manual and args.rollback_run:
            parser.error("--rollback-run cannot be combined with --rollback-backup / --rollback-dump")
        if manual and (args.rollback_code_only or args.rollback_db_only):
            parser.error("--rollback-backup / --rollback-dump already say what to restore; "
                         "drop --rollback-code-only / --rollback-db-only")
        if args.rollback_backup_config and (args.rollback_db_only or (args.rollback_dump and not args.rollback_backup)):
            parser.error("--rollback-backup-config needs a code restore")
        if args.rollback_rename_db and (args.rollback_code_only or (args.rollback_backup and not args.rollback_dump)):
            parser.error("--rollback-rename-db needs a database restore")
    else:
        used = [_flag(name) for name in ROLLBACK_OPTIONS if getattr(args, name)]
        if used:
            parser.error(f"{', '.join(used)} only work together with --rollback")
    return args


def parse_args(argv=None):
    """Parse command-line arguments. Unknown flags are an error, so a typo such as
    --dryrun can never silently turn into a real run."""
    parser = build_parser()
    return validate_args(parser.parse_args(argv), parser)


def resolve_option(flag, question, default, non_interactive, non_interactive_default=False, confirm=None):
    """Decide one yes/no option: an explicit flag wins, otherwise ask the user,
    otherwise (non-interactive) use non_interactive_default."""
    if flag:
        return True
    if non_interactive:
        return non_interactive_default
    confirm = confirm or ApplicationSetup.confirm
    return confirm(question, default)
