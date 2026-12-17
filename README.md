# MoodleUpdater

**MoodleUpdater** is a script designed to automate the process of updating a Moodle instance. It supports directory and database backups, cloning the Moodle repository, and restoring configuration files. With multithreading, the script can efficiently handle multiple tasks simultaneously.

## Features

- **Configuration Management**:
  - Centralized configuration using a `config.ini` file.
  - Easily specify repository URL, branch, Moodle path, and folder name.

- **Backup Functionality**:
  - Perform a full or partial backup of your Moodle directory with `rsync -a`, which keeps symlinks, permissions, ownership and timestamps.
  - Backup the Moodle database using `mariadb-dump` / `mysqldump`.

- **Disk Space Check**:
  - Before anything is changed, the script estimates how much space the directory backup (same exclusions as rsync), the database dump (database size from `information_schema`) and the new code (size of the current code folder, built next to it) need. Needs on the same filesystem are added up, since these run at the same time.
  - If a filesystem has less free space than that plus a 10% margin, the run stops with exit code 1 and nothing is changed. `--skip-disk-space-check` continues anyway, a dry run only warns.
  - A full backup walks the whole Moodle folder, including `moodledata` (also outside `path`), to estimate its size, skipping the same folders the backup leaves out; on very large sites this takes a while.

- **Server Requirements Check**:
  - With `--git-clone`, the script reads `admin/environment.xml` of the target branch (the file Moodle's own environment check uses) and checks the PHP CLI version, the MariaDB/MySQL server version and the installed Moodle version against the target release's hard requirements (for Moodle 5.2: PHP 8.3, MariaDB 10.11 or MySQL 8.4, upgrading from Moodle 4.4 or newer).
  - If a requirement is not met, the run stops with exit code 1 before anything is changed, instead of failing in `upgrade.php` after the new code is already live. `--skip-requirements-check` continues anyway, a dry run only warns.
  - The database server is only checked when the DB dump is enabled (its credentials are needed) and not in a dry run. If `environment.xml` cannot be fetched (like the version check, this works for GitHub and GitLab style raw URLs) or a version cannot be determined, that part is skipped with a warning. PHP extensions and other settings are still checked by Moodle itself.

- **Git Integration**:
  - Clone the configured Moodle repository (for example from GitHub).
  - Checkout specific branches and sync submodules.
  - Submodules are updated individually and every failure is logged. If any submodule fails to sync or update, the new clone is not used: the existing code stays live and the run exits with code 1. A missing submodule usually means a missing plugin.
  - A summary of failed submodule updates is displayed at the end of the process.
  - Before updating Moodle, MoodleUpdater compares the local Moodle version with the version in the configured Git repository and branch. It refuses to "update" to an older version.

- **Automation**:
  - Multithreaded execution for combined tasks.
  - Prompts to confirm actions with optional default responses.
  - Optionally stop Apache or Nginx for the whole update, including the Moodle CLI upgrade and its checks, and start it again at the end.
  - Optionally perform a Moodle CLI upgrade via `admin/cli/upgrade.php`, with pre-upgrade and post-upgrade system checks.
  - The script runs `admin/cli/checks.php` before and after the upgrade to detect potential issues. Its exit code decides: 0 (OK) and 1 (warnings) are fine. With 2 (error/critical) or 3 (unknown), the failing checks are read from its table by their id (e.g. `core_router`, the same in every language): before the upgrade, `core_upgradecheck` does not count, because the new code is already in place and an upgrade is always pending; after the upgrade, only checks that did **not** already fail before it count, so an old problem does not mark every update as failed. When the run also clones new code, `checks.php` first runs against the current site, before the webserver stops or anything changes: checks failing there are known problems and count neither before nor after the upgrade, so old problems need no `--force-continue`, while a new one still stops the update. This first check never stops the run itself. Checks listed in `ignore_checks` never count (after a rollback too). The log names the checks that were not counted and why. Any other exit code, an error without a readable check id, or a missing script counts as a failed check.
  - Optionally enable Moodle Maintenance Mode during Moodle CLI upgrade.
  - Optionally restart the MariaDB/MySQL service before a database dump.

- **User and Group Ownership**:
  - Optionally set the user and group ownership for Moodle files and directories after cloning or updating Moodle.
  - Configure the ownership settings through the `chown_user` and `chown_group` options in `config.ini` to ensure proper file permissions (e.g., `www-data`).

- **User-Friendly**:
  - Guided prompts for paths, database credentials, and other configurations.
  - Default values and skip options for most steps.

- **Update MoodleUpdater with Git Pull**:
  - Optionally pull the latest version of the script from the Git repository on start.
  - Configurable through the `auto_update_script` setting in `config.ini`. When enabled, the script automatically checks for updates and pulls them if no local changes are detected.
  - If `auto_update_script` is disabled, the user is asked whether to pull MoodleUpdater from GitHub (not in `--non-interactive` mode).
  - Compares `config.ini` with `config_template.ini` and reports settings that are missing from `config.ini` (for example new options) or unknown to the template.
  - Retrieve and display detailed information about the current commit (time, author, summary).
  - Automatically checks and reports the branch name, current commit details, and updated commit details after pulling changes.
  - After successfully pulling updates from the Git repository, the script automatically restarts itself. This ensures that the latest changes take effect immediately, eliminating the need for manual restarts.
  - Updates are detected by comparing the commit before and after the pull, so this works with any system language.
  - If the checkout is owned by another user (for example a developer checkout run with `sudo`), git runs as that user, so the pulled files stay theirs and their git hooks and settings never run as root. A checkout owned by a user id without an account is not updated.
  - **Security note**: self-update runs `git pull` (as root for a root-owned checkout) and then executes the pulled code as root without verifying it. Anyone who can push to the configured remote, or who can write to the MoodleUpdater directory, can run code as root on your server. Keep the checkout owned by root and not writable by other users (`chown -R root:root /path/to/MoodleUpdater && chmod -R go-w /path/to/MoodleUpdater`), and only enable `auto_update_script` if you trust the remote. The script logs a `SECURITY` warning when it runs as root from a directory other users can modify.

- **Progress and Memory Monitoring**:
  - During a database dump, the script actively monitors the dump file progress and system memory usage in real-time. One monitoring thread checks if the dump file is increasing in size (and warns if progress stalls), while another thread tracks available and free memory. This dual monitoring ensures that any potential stalls or memory issues are detected early, helping to maintain system stability during the update process.

- **Enhanced Logging**:
  - Configurable logging with options for console and file output.
  - Supports log rotation and adjustable logging levels for better debugging and monitoring.
  - The script measures and logs the execution time for key operations—directory backup, database dump, and Git clone. It also records the total runtime and calculates the time saved through multithreading when multiple tasks run concurrently. These detailed statistics provide valuable insights into the performance and efficiency of the update process.

- **Modular Architecture**:
  - Built with a modular design using separate components for different functionalities:
    - `application_setup.py` - Handles initial configuration and setup
    - `cli.py` - Command-line options and the "flag or prompt" logic
    - `config_manager.py` - Manages configuration file operations
    - `db_tools.py` - MySQL/MariaDB client helpers (tool detection, connection check)
    - `disk_space.py` - Free disk space check before the update starts
    - `git_manager.py` - Handles all Git-related operations
    - `moodle_backup.py` - Manages backup operations
    - `moodle_version.py` - Version checking and comparison
    - `requirements.py` - Checks PHP, database and Moodle versions against the target's environment.xml
    - `rollback.py` - Opt-in rollback of an earlier run's code and database
    - `db_tuning.py` - Optional temporary database server tuning for the rollback import
    - `parallel_import.py` - Load a single-file dump over several connections, one table each (`rollback_import_jobs`)
    - `run_records.py` - Run records that tie a run's backup and dump together
    - `service_manager.py` - Web server and database service management
    - `steps.py` - Runs update steps (also in parallel) and records failures
    - `system_monitor.py` - System resource monitoring during operations

## Requirements

- **Operating System**: Debian-based Linux (e.g., Debian, Ubuntu)
- **Dependencies**:
  - `python3` (3.10 or newer)
  - `python3-requests` (remote version check)
  - `python3-apt` (detecting the installed webserver and database, only needed with `--restart-webserver` / `--restart-database`)
  - `rsync`
  - `git`
  - MariaDB or MySQL client tools (`mariadb-client` or `default-mysql-client` on Debian)
  - `systemctl`, `runuser` and `free`, which are part of a standard Debian/Ubuntu system
  - Root or sudo permissions for real runs. `--dry-run` works without root.

## Installation

1. Clone this repository:
   ```bash
   git clone https://github.com/ramhee98/MoodleUpdater.git
   cd MoodleUpdater
   ```

2. Ensure required dependencies are installed:
   ```bash
   sudo apt update
   sudo apt install python3 python3-requests python3-apt rsync git mariadb-client
   ```

3. Set up the configuration file:

   Copy `config_template.ini` to `config.ini` (or let the script auto-create it on first startup) and adjust it to your needs. The `config.ini` file contains the following settings:
   - **dry_run**: Enable dry run mode to simulate operations without making any changes (see [Dry Run](#dry-run)).
   - **auto_update_script**: Automatically check and pull updates for MoodleUpdater from the Git repository at the start. Default is False.
   - **repo**: URL of the Moodle repository to clone.
   - **branch**: Branch of the Moodle repository to checkout.
   - **path**: Path to the directory where Moodle is installed.
   - **moodle**: Name of the Moodle folder within the specified path.
   - **chown_user**: Specifies the user to set as the owner for Moodle files and directories, useful for setting file ownership after cloning or updating Moodle (e.g., www-data).
   - **chown_group**: Specifies the group to set as the owner for Moodle files and directories, ensuring correct group ownership and permissions (e.g., www-data).
   - **ignore_checks**: Optional. Moodle system check ids (as shown in brackets in the `checks.php` output, e.g. `core_router`), comma separated, whose errors never fail a run. Usually not needed: errors that already show before an update (in the check of the current site, or before the upgrade) are not counted. `core_upgradecheck` cannot be listed. An invalid id stops the run before anything changes.
   - **php_cli_user**: Optional. When set (e.g. `www-data`) and the script runs as root, Moodle's PHP CLI scripts (`upgrade.php`, `checks.php`, `maintenance.php`) run as this user through `runuser`, as Moodle recommends, so core and plugin upgrade code does not run with root privileges. Leave it empty to keep running them as root. Before you switch, make sure `moodledata` is writable by that user.
   - **folder_backup_path**: Directory where backup folders are stored. `pwd` or an empty value means the MoodleUpdater directory itself (not the current working directory).
   - **db_dump_path**: Directory where DB dumps are stored. `pwd` or an empty value means the MoodleUpdater directory itself.
   - **allow_rollback**: Allow `--rollback` (see [Rollback](#rollback)). Default is False, and `--rollback` refuses to run while it is. There is no command-line override.
   - **dump_late_tables**: Big tables, usually logs such as `logstore_standard_log`, to dump to their own file (names without the table prefix, comma separated). The main dump `<db>_<timestamp>.sql` then keeps their structure but not their rows, and `<db>_<timestamp>.late.sql` holds only their rows (`INSERT IGNORE`, no `CREATE`/`DROP`/`LOCK TABLES`). Both dumps run at the same time. The late file ends with each table's next id. `--rollback` loads the main dump, sets each late table's `AUTO_INCREMENT` to that id, starts the site and only then loads the late rows, so the site is down only for the rest of the database. Rows the site writes meanwhile get new ids and are kept. The late load runs in the foreground: the rollback ends when it is done. If it fails or is interrupted, the site stays up and the log shows the command to load the file again (safe to repeat). The tables must have an `id` column, as every Moodle table does. Needs `mariadb-dump`: with MySQL's `mysqldump` (no `--ignore-table-data`), or if a table does not exist, the dump is made as usual and the log says why. Empty (the default) dumps everything into one file. The safety dump before a rollback is split the same way. `keep_backups` removes a late file together with its main dump.
   - **rollback_tune_db**: While `--rollback` loads a dump, temporarily set `innodb_flush_log_at_trx_commit = 2`, `sync_binlog = 0`, `max_allowed_packet = 1G` and `net_read_timeout`/`net_write_timeout = 600` on the database server for a faster import that does not fail on large rows. Values that are already as good are left alone. The original values are put back afterwards (also after a failure), and the commands to put them back by hand are logged before anything changes. It affects the whole database server, not only Moodle's database. Default is False. If a setting cannot be changed, the import runs without it.
   - **rollback_tune_db_user**: Database account for that tuning. It needs the right to change global settings (`SUPER`, or `SYSTEM_VARIABLES_ADMIN` on MySQL 8), which the Moodle user normally lacks. Empty means root without a password, which works with MariaDB's local `unix_socket` login or with credentials in `/root/.my.cnf`. No password is stored in `config.ini`; for a remote `db_host`, put the admin credentials in `/root/.my.cnf`.
   - **rollback_tune_db_memory**: `ask` (default), `True` or `False`. With `rollback_tune_db`, also raise `innodb_buffer_pool_size` and the redo log (`innodb_log_file_size` on MariaDB 10.9+, `innodb_redo_log_capacity` on MySQL 8.0.30+) for the import, and put them back afterwards. This is only offered when the database server runs on this machine. The buffer pool is sized for the database (1.25 × its size) but never takes more than half of the memory free right now; the redo log goes to 1 GB (2 GB for databases over 20 GB) if there is twice that much free disk space. `ask` asks before the rollback starts, with No as default, and never applies them with `--non-interactive`; `True` applies them without asking; `False` never does. In every case, if the permanent settings are small for the database, the log recommends values for the `[mysqld]` section of `my.cnf`: the tool never edits `my.cnf` or restarts the database server.
   - **rollback_import_jobs**: Number of connections `--rollback` loads the dump over, one table at a time each (default 4, at most 32). Each connection gets the dump's session settings first; view definitions, routines and anything else that refers to the tables are loaded afterwards over one connection. It helps when the dump has several large tables: the largest table still loads over one connection, so it sets the minimum time. Half the CPU cores is a good upper limit. `1` loads the dump over a single connection.
   - **rollback_defer_indexes**: While `--rollback` loads the dump, create each table with only its primary key and add its other indexes (`KEY`, `UNIQUE KEY`) with one `ALTER TABLE` after its data. Building an index once from sorted keys is faster than inserting every row into it, the more so the less of a large table fits in the buffer pool. The database server sorts the keys in `innodb_tmpdir` (else `tmpdir`), which needs space there for a large table; if that is in memory (tmpfs) it also takes RAM, and the log warns about it. Tables without a primary key or with foreign keys are loaded unchanged. Default is False.
   - **keep_backups**: Number of directory backups and DB dumps to keep. After a run without errors, older backups of the same kind are deleted: full and partial backups are counted separately, dumps per database. Only kinds the run produced are cleaned up, so the newest copy kept is always the fresh one. A `--rollback` without errors does the same for what rollbacks leave behind: the replaced code (`.<moodle>_rolledback_<timestamp>`) and the safety dumps (`<db>_<timestamp>_before_rollback.sql`, with their `.late.sql`), each counted on its own; updates never remove these. Empty or `0` keeps everything (the default). Backups are recognized by name (`<moodle>_bak_<type>_<timestamp>`), so don't let two Moodle instances with the same folder name share `folder_backup_path` when this is set. Nothing is deleted after a failed run. Pinned runs (`--pin`, `--pin-run`) are never deleted and not counted: `3` keeps the 3 newest unpinned backups of each kind plus every pinned one, and the log shows how much space the pinned ones take.
   - Each run that makes a directory backup or DB dump also writes a small run record, `<moodle>_run_<timestamp>.json`, to `folder_backup_path` (mode 0600). It names that run's backup folder and dump, the Moodle version before and after, whether the run succeeded and where it was made (the machine's hostname and the site's `$CFG->wwwroot`), so `--rollback` can restore code and database that belong together. `keep_backups` removes a record once both its backup and its dump are gone.
   - **Notes**: a run that makes a backup or dump asks for a note (`Note for this backup (optional, Enter to skip)`), or takes it from `--note "…"`; `--non-interactive` runs never ask. The note is stored in the run record and shown in the run list, for example `2026-12-09 14:00  4.5.3 -> 5.2+  partial backup + dump  (2 h ago)  "before the upgrade to 5.0"`. It is kept to one line of at most 200 characters without control characters. `--list-runs` lists the runs with their notes, pins and sizes; `--pin-run`, `--unpin-run` and `--note-run` (each with a timestamp from that list, optionally with `--note`) change an earlier run, and `--delete-run` removes it.
   - Neither location may be inside the Moodle code folder (`path`/`moodle`), because the git clone replaces that folder. The script refuses to start if it is. If they are inside `path`, a full backup skips earlier backups, dumps and the lock file instead of copying them again. A full backup also never copies MoodleUpdater's hidden folders next to the live code: code a rollback replaced (`.<moodle>_rolledback_<timestamp>`) and what a crashed run left behind (`.<moodle>_rollback_*`, `.<moodle>_new_*`, `.<moodle>_old_*`).
   - **read_db_from_config**: Read the database host, name, username and password from `config.php`. Default is True. Plain single- or double-quoted strings are supported. Comments are ignored and the last assignment wins, as in PHP. If a value is computed (for example `getenv()` or variable interpolation), the run stops instead of guessing.
   - **db_name**: Name of the Moodle database, ignored if read_db_from_config is True.
   - **db_user**: Database username used for DB dump, ignored if read_db_from_config is True.
   - **db_host**: Database host, ignored if read_db_from_config is True. Leave it empty to use the local server.
   - **db_prefix**: Table prefix (default `mdl_`), only used by `dump_late_tables`, ignored if read_db_from_config is True (then `$CFG->prefix` from `config.php` is used).
   - **Note**: When `read_db_from_config` is set to False, the script uses the credentials in `config.ini` and asks for the database password while it runs (the input is not shown). In `--non-interactive` mode it reads the password from the `MYSQL_PWD` environment variable instead.
   - The database connection is checked before any work starts. If the check fails in interactive mode, you can enter the password again, up to 3 attempts in total. The password is passed to the MySQL/MariaDB tools through the `MYSQL_PWD` environment variable, never on the command line.
   - **`log_to_console`**: Enable or disable logging to the console.
   - **`log_to_file`**: Enable or disable logging to a file.
   - **`log_file_path`**: Specify the file path where logs should be saved (only if `log_to_file` is enabled).
   - **`log_level`**: Define the level of detail for logging. Available levels:
      - `DEBUG`: Detailed information for debugging.
      - `INFO`: General informational messages (default).
      - `WARNING`: Indicates potential issues.
      - `ERROR`: Errors that need immediate attention.
      - `CRITICAL`: Severe errors causing program termination.

   Boolean settings accept `True`/`False`, `yes`/`no`, `on`/`off` or `1`/`0`, in any case. Any other value is an error, so a typo can't quietly switch off `dry_run`.

   `config.ini` will be created on startup if not existing.
   Edit `config.ini` to match your Moodle setup:
   ```ini
   [settings]
   dry_run = False
   auto_update_script = False
   repo = https://github.com/BLC-FHGR/moodle
   branch = MOODLE_502_STABLE
   path = /var/www/moodle
   moodle = moodle
   chown_user = www-data
   chown_group = www-data
   php_cli_user =
   folder_backup_path = /var/www/moodle
   db_dump_path = /var/www/moodle/db_dump
   [database]
   read_db_from_config = True
   db_name = moodle
   db_user = root
   db_host =
   [logging]
   log_to_console = True
   log_to_file = True
   log_file_path = moodle_updater.log
   log_level = INFO
   ```

4. Make the script executable (optional):
   ```bash
   chmod +x moodle_updater.py
   ```

## Usage

Run the script from the terminal:
```bash
python3 moodle_updater.py
```

### Command-Line Options

The script supports various command-line arguments to control its behavior:

```bash
python3 moodle_updater.py [options]
```

**Available Options:**

- `--help`, `-h` - Show help message and exit
- `--non-interactive` - Run in non-interactive mode (default: False)
- `--directory-backup` - Start directory backup process (default: True unless non-interactive is set, then default: False)
- `--db-dump` - Start database dump process (default: True unless non-interactive is set, then default: False)
- `--git-clone` - Start git clone process (default: True unless non-interactive is set, then default: False)
- `--moodle-cli-upgrade` - Start Moodle CLI upgrade process afterwards (default: True unless non-interactive is set, then default: False)
- `--enable-maintenance-mode` - Enable Moodle Maintenance Mode during CLI upgrade (default: True unless non-interactive is set, then default: False)
- `--force-continue` - Auto-continue even if system check reports errors (default: False)
- `--restart-webserver` - Stop the webserver (Apache or Nginx) before the backup/dump/clone and keep it stopped through the CLI upgrade and its checks; start it again at the end, also after a failure (interactive default: yes when the run does a git clone or CLI upgrade, no for backup-only runs, which then stay online; non-interactive default: False). If the webserver can't be stopped (or isn't installed), nothing is changed and the run exits with code 1.
- `--dump-skip-tables <names>` - Leave the rows of these tables out of the DB dump (names without the table prefix, comma separated, e.g. `logstore_standard_log,task_log`). Their structure stays in the dump, so after a rollback they exist but are **empty**. Interactive runs that make a dump list the largest tables with their sizes and ask instead (Enter skips nothing); `--dump-skip-tables ""` skips nothing without asking. Unknown names stop the run before anything changes. Needs `mariadb-dump` (`--ignore-table-data`). A skipped table is not put into the late dump either (`dump_late_tables`). The dump's first lines and the run record name the skipped tables, so `--list-runs` shows them and a rollback summary warns that they will be empty.
- `--restart-database` - Restart the MariaDB/MySQL service before the dump (default: False). Other services such as PostgreSQL or Redis are never restarted.
- `--verbose` - Enable verbose mode (default: False)
- `--full-backup` - Backup entire folder (containing moodle, moodledata, and data) (default: False) (used only if --directory-backup is set). moodledata is taken from `$CFG->dataroot`: if it lies outside `path`, it is copied into the backup's `moodledata` folder as well. Folders a restore does not need are left out (`full_backup_exclude_data`, by default `cache, localcache, sessions, temp, trashdir, lock, antivirus_quarantine`; `full_backup_exclude` for paths below `path`, e.g. `moodle/.git`). The disk-space estimate leaves out the same folders.
- `--full-backup-without-files` - Leave the uploaded files (`moodledata/filedir`) out of the full backup, e.g. to copy an instance to a test server; asked interactively after a full backup is chosen. The default is no, or yes if `filedir` is listed in `full_backup_exclude_data` (then `--non-interactive` runs leave the files out too). A site restored from such a backup runs, but every uploaded file is missing. Needs `--full-backup`. The run record and `--list-runs` show it as `full backup without files`.
- `--sync-submodules-off` - Disable syncing and updating of all submodules (default: False)
- `--restore-submodules` - Restore git submodules from backup (default: False) (requires --directory-backup enabled) (automatically sets --sync-submodules-off to True)
- `--restore-plugins` - Copy third-party plugins present in the directory backup but missing from the new clone (requires --directory-backup and --git-clone enabled)
- `--restore-plugins-manual` - Prompt y/n for each plugin instead of restoring all of them (default: False) (used only with --restore-plugins; requires interactive mode)
- `--skip-disk-space-check` - Start even if the disk space check fails (default: False). See Disk Space Check under Features.
- `--skip-requirements-check` - Update even if the server requirements check fails (default: False). See Server Requirements Check under Features.
- `--note "text"` - Why this backup is made (or, with `--rollback`, why the current state is replaced). Stored with the run and shown in the run list. Asked interactively when not given.
- `--pin` - Keep this run's backup and dump: `keep_backups` never removes or counts them.
- `--list-runs` - List the recorded runs of this Moodle instance with notes, pins and sizes. Changes nothing. It ends with the total size of the listed runs (backups and dumps, and how much of it is pinned) and the free space where backups and dumps are written. Only the files of recorded runs are counted, not other files in those folders. A run made on another server or of another site, for example a backup copied over or a `folder_backup_path` shared between servers, is marked `[from <hostname>, <wwwroot>]` (only the parts that differ from this server and site; runs recorded before this was stored show nothing).
- `--pin-run <timestamp>` / `--unpin-run <timestamp>` - Pin or unpin an earlier run; with `--note`, also set its note.
- `--note-run <timestamp> --note "text"` - Set the note of an earlier run (`--note ""` removes it).
- `--delete-run <timestamp>` - Delete an earlier run: its directory backup (or the code a rollback replaced), its dump and `.late.sql`, then its record. Shows what goes, with sizes, and asks first (default no; `--non-interactive` does not ask). Pinned runs are refused (unpin first). Only paths with names MoodleUpdater writes are deleted, never through a symlink and never the live code. `--dry-run` only shows what would be deleted.
- `--rollback` - Restore the code and database of an earlier run instead of updating. Needs `allow_rollback = True`. See [Rollback](#rollback).
- `--rollback-run <timestamp|latest>` - The run to restore (required with `--non-interactive`).
- `--rollback-backup <dir>` / `--rollback-dump <file>` - Restore this directory backup and/or dump instead of a recorded run.
- `--rollback-code-only` / `--rollback-db-only` - Restore only the code or only the database of the chosen run.
- `--rollback-no-safety-dump` - Do not dump the current database before replacing it.
- `--rollback-skip-late` - Restore a dump made with `dump_late_tables` even though its late file is missing or incomplete; the late tables then stay empty. Without it, `--non-interactive` refuses such a dump, and interactively the summary warns about it.
- `--rollback-rename-db` - Load a dump of a database with another name (for example made on another server) into the configured database. Its `CREATE DATABASE` and `USE` lines are rewritten while loading; the file is not changed.
- `--rollback-backup-config` - Restore the backup's `config.php` instead of keeping the live one.
- `--dry-run` - Run in dry run mode without making any changes (default: False). Does not require root. See [Dry Run](#dry-run).

`--restore-submodules` and `--restore-plugins` always restore from the directory backup made in the same run, never from an older backup that happens to be on disk.

Unknown or misspelled options are rejected with an error, so a typo such as `--dryrun` can never turn a simulation into a real run.

**Example Commands:**

```bash
# Run with all default prompts
python3 moodle_updater.py

# Non-interactive mode with specific operations
python3 moodle_updater.py --non-interactive --directory-backup --db-dump --git-clone --moodle-cli-upgrade

# Dry run to test without making changes
python3 moodle_updater.py --dry-run

# Full backup with verbose output
python3 moodle_updater.py --directory-backup --full-backup --verbose

# Update with CLI upgrade and maintenance mode
python3 moodle_updater.py --git-clone --moodle-cli-upgrade --enable-maintenance-mode

# Restore submodules from backup instead of syncing from remote
python3 moodle_updater.py --directory-backup --git-clone --restore-submodules

# Carry third-party plugins from the old install across the upgrade
python3 moodle_updater.py --directory-backup --git-clone --restore-plugins --moodle-cli-upgrade

# Same, but choose interactively which plugins to restore
python3 moodle_updater.py --directory-backup --git-clone --restore-plugins --restore-plugins-manual --moodle-cli-upgrade
```

### Example Workflow

1. **Directory Backup**:
   - Choose to back up the entire Moodle directory or specific components.
   - Backups are stored with timestamps in a folder defined in `config.ini` for easy identification.

2. **Database Backup**:
   - Dump the Moodle database to a `.sql` file in the directory specified in `config.ini` (the directory is created if needed). If the dump fails, the incomplete file is deleted so it can't be mistaken for a valid backup.
   - Database credentials are read from the `config.php` file if `read_db_from_config` is enabled in `config.ini`. Otherwise the credentials in `config.ini` are used and the password is requested from the user (or read from `MYSQL_PWD` in non-interactive mode).
   - Before dumping, the script asks if the database should be restarted.
   - If restarted, a **2-second pause** is added to ensure the database is fully initialized before proceeding.

3. **Git Operations**:
   - Clone the Moodle repository and check out the configured branch.
   - Copy `config.php` from the old installation into the new clone (or from another path you enter, or skip it). The copy keeps the original's permissions, minus any group/world write bit (default `0640` when unknown). A `config.php` that the cloned repository itself contains (even a symlink) is replaced, never written through.
   - Sync submodules, or restore them from the directory backup with `--restore-submodules`.

4. **Multithreading**:
   - The database dump runs in parallel with the directory backup and git clone. The backup and the clone run one after the other, because the clone replaces the code the backup protects. The new code is only *prepared* in parallel: it is put in place after the dump (and every other step) has succeeded.

5. **Moodle CLI Upgrade**:
   - After updating Moodle, you can run the Moodle upgrade script (`admin/cli/upgrade.php`) automatically.
   - The script asks for confirmation before proceeding.
   - You will be asked whether to enable Maintenance Mode before upgrading.
   - If enabled, Maintenance Mode will be automatically disabled once the upgrade is complete.
   - Any errors encountered during the CLI upgrade are logged.
   - If the web server was stopped for the update, it stays stopped during the upgrade and its checks and is started again at the end.
   - Maintenance mode is required to work when requested: if it can't be enabled, the upgrade is not started; if it can't be disabled afterwards, the run exits with code 1 and logs the command to disable it by hand.
   - The upgrade is skipped if any earlier step failed (see [Failure Handling and Exit Codes](#failure-handling-and-exit-codes)).

### Key Prompts

- **Path**: Confirm the default Moodle installation path or provide a custom path.
- **Database Credentials**: Enter the Moodle database name, user, and password when prompted.
- **Git Branch**: Confirm the branch from `config.ini` (the template uses `MOODLE_502_STABLE`) or enter another one.

### Logs and Outputs

- Backups and dumps are timestamped for easy tracking.
- Backup folders are created with mode `0700` and dumps with `0600`, because they contain `config.php` (with the DB password) and all user data. Only root can read them. The backup is copied inside a private `<moodle>_bak_inprogress_<timestamp>` folder and moved into place when complete. Dumps are written to a hidden `.<db>_<timestamp>.partial.sql` file and renamed when complete. A failed backup or dump is deleted, and an existing file is never overwritten.
- All errors are reported to the terminal and the log file, including failed database connections or file operations.

### Non-Interactive Mode

For automated deployments and scripting, MoodleUpdater supports a non-interactive mode:

- Use `--non-interactive` to run without user prompts
- The "Pull MoodleUpdater from GitHub?" prompt is skipped; self-update only runs when `auto_update_script = True`
- The script never waits for input. If the Moodle system check before the upgrade fails, the upgrade is skipped unless `--force-continue` is set. A failed check after the upgrade makes the run exit with code 1
- Git and SSH never prompt for credentials (`GIT_TERMINAL_PROMPT=0`, SSH batch mode, stdin closed). Credentials that are already set up (credential helpers, SSH keys or agents, deploy tokens) keep working. An explicitly set `GIT_SSH_COMMAND` is respected
- With `read_db_from_config = False`, the DB password is read from the `MYSQL_PWD` environment variable
- In non-interactive mode, all operations default to `False` unless explicitly enabled with command-line flags
- Combine with specific operation flags to control which tasks to execute
- Perfect for CI/CD pipelines, cron jobs, and automated update scripts

Example for automated updates:
```bash
# Automated nightly backup and update
python3 moodle_updater.py --non-interactive --directory-backup --db-dump --git-clone --moodle-cli-upgrade --restart-webserver
```

### Failure Handling and Exit Codes

Each step reports whether it succeeded, and steps that depend on a failed step are skipped:

- If the directory backup fails, the git clone does not run, so the existing Moodle code is left untouched.
- The git clone is built in a private, hidden staging directory next to the Moodle folder (`.<moodle>_new_<timestamp>`). It contains clone, checkout, submodules, `config.php`, restored plugins and ownership. The existing code is replaced only after all of these **and the directory backup and database dump** have succeeded, so a failed step (for example a network error or a failed dump) leaves the site unchanged. During the clone you need enough free disk space for a second copy of the code. The Moodle code folder must not be a mount point, because the swap renames it.
- The checked-out tree's `version.php` is compared with the installed one before the swap, and an older clone is refused. If either version can't be read, a warning is logged and the update proceeds.
- If moving the new code into place fails, the previous code is moved back. If even that fails, the log names the exact `mv` command that restores the previous code, which is kept intact.
- If the directory backup, database dump, git clone or plugin restore fails, the Moodle CLI upgrade is skipped, because the upgrade changes the database schema and cannot be undone.
- Stopping or starting the webserver, restarting the database, and enabling or disabling maintenance mode all count as steps: a failure makes the run exit with code 1.
- Unexpected errors in background threads are written to the log with a traceback and count as failures.
- A dropped SSH connection does not end a run once it has started (after the last question): the script keeps going, questions it still asks get their default answer (e.g. the webserver is started again at the end), and the rest goes only to the log file. The programs it starts (rsync, mariadb-dump, php, …) run in their own process group, so the hangup does not reach them either; Ctrl-C still stops them. Exception: in interactive mode git keeps the terminal, because it may ask for a password, so a drop during the clone can end the clone; then the old code stays live. A drop while the questions are still being asked ends the script before anything changes. Needs Python 3.11 or newer; with 3.10 use `tmux` or `screen`. To watch the run again after a drop, `tail -f` the log file.
- With `--restart-webserver`, the webserver is always started again, also after an error or Ctrl-C (even one during the stop). Maintenance mode is always disabled again after the CLI upgrade, even if the upgrade crashes.
- In interactive mode, if a step failed, you are asked whether to start the webserver anyway. Answer `n` to keep the site offline while you investigate, then start it yourself with `systemctl start apache2` (or `nginx`). Any other answer, no answer within 5 minutes, Cancel or Ctrl-C starts it. Non-interactive runs always start it without asking.
- If the pre-check or the CLI upgrade fails after the new code is already in place, maintenance mode is disabled and the webserver is started again. The site then runs the new code against the old or partially upgraded database until you fix the problem and re-run with `--moodle-cli-upgrade`, or restore the backup and dump.
- Only one run per Moodle instance at a time: a lock keyed by the canonical path of the Moodle code folder is taken in `/run/moodle_updater` (root-only; override with the `MOODLE_UPDATER_LOCK_DIR` environment variable).
- A `FAILED STEPS` summary is logged at the end of the run.

Exit codes:

- `0`: every selected step succeeded, including the service and maintenance-mode actions and the system check after the upgrade
- `1`: at least one step failed or was skipped because of an earlier failure, or the run was aborted
- `2`: invalid command-line options

### Dry Run

`--dry-run` (or `dry_run = True`) logs what would happen without changing anything:

- no self-update (`git pull`), even when `auto_update_script = True`
- no backup, dump, clone, lock file, `config.ini` creation, service, maintenance-mode or PHP command
- no database connection: neither the connection check nor the dump-size query runs

The only things a dry run writes are its log output. If `log_to_file` is enabled, that includes the log file. It does read the live installation and, for the remote version check, fetches `version.php` from the configured repository over HTTP.

### Rollback

`--rollback` puts an earlier run's directory backup and DB dump back in place, for example after an upgrade that broke the site. It is **disabled by default**: set `allow_rollback = True` in `config.ini` to use it. It replaces all data written to the database since that dump (grades, submissions, logins), so it is meant for going back shortly after a failed update, not for disaster recovery.

```bash
sudo python3 moodle_updater.py --rollback                       # choose a run from a list
sudo python3 moodle_updater.py --rollback --dry-run             # show what would happen
sudo python3 moodle_updater.py --rollback --non-interactive --rollback-run latest
```

- **Which run**: runs are found through their run records, so only runs made with a version that writes them can be chosen, and only those of the configured Moodle folder. Interactively you pick one from a list (date, version before and after, backup type, failed or not); with `--non-interactive`, `--rollback-run` is required. Older backups can be restored with `--rollback-backup` and `--rollback-dump`.
- **Checks first**: the code backup must contain `config.php` and `version.php`, and the dump must be complete (end with `-- Dump completed`) and belong to the configured database (any database with `--rollback-rename-db`). Its first table must start with the table prefix of `config.php` (`$CFG->prefix`). Disk space is checked too. Interactively you then confirm by typing the database name (or the Moodle folder name for a code-only rollback). Nothing is changed before that.
- **Steps**: dump the current database as `<db>_<timestamp>_before_rollback.sql` (while the site is still up, so changes made during the dump are not in it; skip with `--rollback-no-safety-dump`), stop the webserver, copy the backup next to the live code, put the live `config.php` into the copy (unless `--rollback-backup-config`), give it to `chown_user`:`chown_group` and swap it in (the replaced code is kept, private, as `.<moodle>_rolledback_<timestamp>`), drop all tables and views of the database and load the dump (over `rollback_import_jobs` connections; with `rollback_tune_db`, the database server is tuned for the import and put back right after), purge caches, run `checks.php`, start the webserver.
- **Late tables**: if the dump was made with `dump_late_tables`, its `.late.sql` file is checked first (complete, the same tables, no `CREATE`/`DROP`/`LOCK`/`USE` statements). After the main dump is loaded, each late table's `AUTO_INCREMENT` is set to the id stored in the late file, the webserver is started and then the late rows are loaded with the site up. The summary shows the size of the late file. If the late load fails, the site stays up, the run exits with code 1 and the log shows the command to finish it by hand.
- **Code and database together**: by default both are restored, because code and database of different versions usually do not work together. `--rollback-code-only` and `--rollback-db-only` restore one of them with a warning.
- **A backup from another server**: copy the backup folder and the dump (with its `.late.sql`, if any) to this server and restore them with `--rollback-backup <dir> --rollback-dump <file>`, adding `--rollback-rename-db` if the database name differs. The live `config.php` stays, so the site keeps this server's `wwwroot`, `dataroot` and database login. If the backup's `wwwroot`, the `wwwroot` stored in the run record (also for `--rollback-db-only`) or the dump's database name differs, the summary reminds you of what no backup contains: the files in moodledata (copy `filedir` from the other server) and links in content to the other site (`admin/tool/replace`).
- **If it fails**: when copying or swapping the code fails, the current code stays in place and the database is not touched. When loading the dump fails after the old tables were dropped, the webserver is **left stopped** and the log shows the command to load the safety dump.
- **Undo**: each rollback writes a run record of what it replaced (the replaced code and the safety dump). It appears in the `--rollback` list as `[before rollback to <date>]`, and the log ends with the command to undo the rollback: `--rollback --rollback-run <timestamp>`. `--rollback-run latest` and the default choice of the list always mean the newest *update* run, so retrying a rollback never undoes the previous one. The log also shows the commands to move the replaced code back and to load the safety dump by hand.
- `moodledata` is not restored, also not from a full backup. Self-update never runs during a rollback.
- **Is `rollback_tune_db` worth it here?** `sudo python3 tools/benchmark_import.py` generates a 1 GB mock dump (Moodle-like tables, mariadb-dump format) and loads it into a scratch database `moodle_import_bench`, once untuned and once with the same tuning `--rollback` applies, then reports the speedup. It never touches the Moodle database and puts every setting back after each run. Options: `--runs 2` (alternate more runs), `--memory` (also buffer pool and redo log), `--variants tuned,parallel --jobs 4` (also load the dump over 4 connections, one table each; speedups are against the first variant), `--variants parallel,deferred` (also add secondary indexes after each table's data, as `rollback_defer_indexes` does), `--size 10G` (a dump closer to a real Moodle database; generating it takes a few minutes, so keep it with `--dump`/`--keep-dump` and reuse it), `--drop-caches`, `--dump <file>` with `--keep-dump` to reuse a dump. The tuning affects the whole database server while it runs, so use a quiet time.

## Multithreading Efficiency

The script runs the database dump in its own thread alongside the directory backup and git clone, which can significantly reduce the total runtime. The log reports how much time this saved.

## Development

The tests use pytest and need `git` and `rsync`; they never touch a real Moodle install, database or service.

```bash
pip install pytest ruff requests
ruff check .
pytest tests
```

GitHub Actions runs both on every push and pull request (`.github/workflows/ci.yml`).

## Contribution

Contributions are welcome! Please fork the repository, create a new branch for your changes, and submit a pull request.

## License

This project is licensed under the [MIT License](LICENSE).

## Disclaimer

Use this tool at your own risk. Ensure you have proper backups and permissions before running the script in a production environment.

## Author

Developed by [ramhee98](https://github.com/ramhee98). For questions or suggestions, feel free to open an issue in the repository.
