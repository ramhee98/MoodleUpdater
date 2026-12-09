"""--rollback: opt-in restore of an earlier run's code and database."""
import datetime
import os

import pytest
from helpers import NEW_VERSION, OLD_VERSION, Site

from modules.cli import parse_args
from modules.rollback import describe_record, eligible_records, select_record, validate_dump
from modules.run_records import load_run_records, write_run_record

UPDATE = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
          "--moodle-cli-upgrade", "--restart-webserver"]
ROLLBACK = ["--rollback", "--non-interactive", "--rollback-run", "latest"]


def _out(result):
    return result.stdout + result.stderr


# --- options ---------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    ["--rollback", "--git-clone"],
    ["--rollback", "--db-dump"],
    ["--rollback", "--restart-webserver"],
    ["--rollback-run", "latest"],
    ["--rollback-no-safety-dump"],
    ["--rollback", "--rollback-code-only", "--rollback-db-only"],
    ["--rollback", "--rollback-run", "latest", "--rollback-dump", "x.sql"],
    ["--rollback", "--rollback-backup", "dir", "--rollback-code-only"],
])
def test_contradictory_options_are_rejected(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        parse_args(argv)
    assert exc.value.code == 2


def test_valid_rollback_options():
    args = parse_args(["--rollback", "--non-interactive", "--dry-run", "--rollback-run", "latest",
                       "--rollback-db-only", "--rollback-no-safety-dump", "--skip-disk-space-check"])
    assert args.rollback and args.rollback_run == "latest"


# --- dump and record checks ------------------------------------------------------------

def _dump(path, db="moodle", complete=True):
    lines = ["-- MariaDB dump", f"USE `{db}`;", "CREATE TABLE mdl_user (id int);"]
    if complete:
        lines.append("-- Dump completed on 2026-01-01  0:00:00")
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def test_validate_dump(tmp_path):
    assert validate_dump(_dump(tmp_path / "ok.sql"), "moodle") is None
    assert "incomplete" in validate_dump(_dump(tmp_path / "cut.sql", complete=False), "moodle")
    assert "database 'other'" in validate_dump(_dump(tmp_path / "other.sql", db="other"), "moodle")
    (tmp_path / "nouse.sql").write_text("-- Dump completed\n")
    assert "no USE statement" in validate_dump(str(tmp_path / "nouse.sql"), "moodle")
    os.symlink(tmp_path / "ok.sql", tmp_path / "link.sql")
    assert "not a regular file" in validate_dump(str(tmp_path / "link.sql"), "moodle")
    assert "cannot read" in validate_dump(str(tmp_path / "missing.sql"), "moodle")


def test_eligible_records_filter_by_instance_and_existing_files(tmp_path):
    backup = tmp_path / "moodle_bak_partial_2026-01-01-00-00-00"
    backup.mkdir()
    dump = _dump(tmp_path / "moodle_2026-01-01-00-00-00.sql")
    live = str(tmp_path / "www" / "moodle")
    write_run_record(str(tmp_path), "moodle", "2026-01-01-00-00-00", moodle_path=live,
                     backup_folder=str(backup), dump_file=dump)
    write_run_record(str(tmp_path), "moodle", "2026-02-01-00-00-00", moodle_path="/other/site/moodle",
                     backup_folder=str(backup), dump_file=dump)
    write_run_record(str(tmp_path), "moodle", "2026-03-01-00-00-00", moodle_path=live,
                     backup_folder=str(backup), dump_file=str(tmp_path / "pruned.sql"))
    both = eligible_records(str(tmp_path), "moodle", live, True, True)
    assert [r["timestamp"] for r in both] == ["2026-01-01-00-00-00"]
    code = eligible_records(str(tmp_path), "moodle", live, True, False)
    assert [r["timestamp"] for r in code] == ["2026-03-01-00-00-00", "2026-01-01-00-00-00"]
    assert select_record(code, "latest")["timestamp"] == "2026-03-01-00-00-00"
    assert select_record(code, "2026-01-01-00-00-00")["timestamp"] == "2026-01-01-00-00-00"
    assert select_record(code, "2020-01-01-00-00-00") is None


def test_describe_record():
    record = {"timestamp": "2026-12-03-14-02-00", "release_before": "4.5.3", "release_after": "5.2+",
              "backup_folder": "/b", "backup_type": "partial", "dump_file": "/d", "succeeded": False}
    line = describe_record(record, now=datetime.datetime(2026, 12, 4, 15, 0))
    assert line == "2026-12-03 14:02  4.5.3 -> 5.2+  partial backup + dump  (1 day ago)  [update failed]"


# --- end to end ------------------------------------------------------------------------

@pytest.fixture
def updated_site(tmp_path):
    """A site that was updated from OLD_VERSION to NEW_VERSION with backup, dump and record."""
    site = Site(tmp_path)
    result = site.run(*UPDATE)
    assert result.returncode == 0, _out(result)
    assert site.live_version() == NEW_VERSION
    site.write_config(allow_rollback="True")
    open(site.fake_log, "w").close()
    return site


def _aside_dirs(site):
    return [n for n in os.listdir(site.www) if n.startswith(".moodle_rolledback_")]


def _safety_dumps(site):
    return [n for n in os.listdir(site.dumps) if n.endswith("_before_rollback.sql")]


def test_denied_by_default(tmp_path):
    site = Site(tmp_path)
    site.run(*UPDATE)
    open(site.fake_log, "w").close()
    result = site.run("--rollback")
    assert result.returncode == 1
    assert "Rollback is disabled. Set allow_rollback = True" in _out(result)
    assert site.live_version() == NEW_VERSION
    assert site.calls() == []
    assert "Pull MoodleUpdater" not in _out(result)


def test_full_rollback(updated_site):
    site = updated_site
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert site.live_version() == OLD_VERSION
    assert os.path.isfile(os.path.join(site.live, "config.php"))
    # The replaced code is kept, privately.
    (aside,) = _aside_dirs(site)
    assert NEW_VERSION in open(os.path.join(site.www, aside, "version.php")).read()
    assert os.stat(os.path.join(site.www, aside)).st_mode & 0o777 == 0o700
    # Safety dump first, then drop and import, all with the webserver down.
    assert len(_safety_dumps(site)) == 1
    names = [c[0] for c in site.calls()]
    assert names.index("mariadb-dump") < names.index("mariadb-drop") < names.index("mariadb-import")
    (drop,) = site.calls("mariadb-drop")
    assert "DROP VIEW IF EXISTS `mdl_report`;" in drop[1]
    assert "DROP TABLE IF EXISTS `mdl_config`, `mdl_user`;" in drop[1]
    assert [c[1] for c in site.calls("systemctl")] == ["stop", "start"]
    assert ["php", "purge_caches.php"] in site.calls("php")
    assert "Undo with" in out


def test_interactive_rollback_needs_the_database_name(updated_site):
    site = updated_site
    result = site.run("--rollback", input="1\n\nwrong\n")
    assert result.returncode == 1
    assert "Rollback canceled; nothing was changed" in _out(result)
    assert site.live_version() == NEW_VERSION
    assert site.calls("systemctl") == [] and site.calls("mariadb-drop") == []

    result = site.run("--rollback", input="1\n\nmoodle\n")
    assert result.returncode == 0, _out(result)
    assert "Available runs to roll back to:" in result.stdout
    assert site.live_version() == OLD_VERSION


def test_non_interactive_needs_rollback_run(updated_site):
    result = updated_site.run("--rollback", "--non-interactive")
    assert result.returncode == 1
    assert "needs --rollback-run <timestamp|latest>" in _out(result)
    assert updated_site.live_version() == NEW_VERSION


def test_unknown_run_is_refused(updated_site):
    result = updated_site.run("--rollback", "--non-interactive", "--rollback-run", "2020-01-01-00-00-00")
    assert result.returncode == 1
    assert "No restorable run" in _out(result)


def test_truncated_dump_is_refused(updated_site):
    site = updated_site
    (record,) = load_run_records(site.backups, "moodle")
    with open(record["dump_file"]) as f:
        lines = f.read().splitlines()
    with open(record["dump_file"], "w") as f:
        f.write("\n".join(lines[:-1]) + "\n")
    result = site.run(*ROLLBACK)
    assert result.returncode == 1
    assert "incomplete" in _out(result)
    assert site.live_version() == NEW_VERSION
    assert site.calls("systemctl") == []


def test_failed_import_keeps_webserver_stopped_and_safety_dump(updated_site):
    site = updated_site
    result = site.run(*ROLLBACK, FAKE_IMPORT_RC=1)
    out = _out(result)
    assert result.returncode == 1
    assert [c[1] for c in site.calls("systemctl")] == ["stop"]
    assert "left stopped" in out
    (safety,) = _safety_dumps(site)
    assert f"mariadb -u moodleuser -p moodle < '{os.path.join(site.dumps, safety)}'" in out


def test_failed_code_copy_changes_nothing(updated_site):
    site = updated_site
    (record,) = load_run_records(site.backups, "moodle")
    os.remove(os.path.join(record["backup_folder"], "config.php"))
    result = site.run(*ROLLBACK)
    assert result.returncode == 1
    assert "has no config.php" in _out(result)
    assert site.live_version() == NEW_VERSION
    assert site.calls("mariadb-dump") == []


def test_dry_run_changes_nothing(updated_site):
    site = updated_site
    result = site.run(*ROLLBACK, "--dry-run")
    out = _out(result)
    assert result.returncode == 0, out
    assert site.live_version() == NEW_VERSION
    assert _aside_dirs(site) == [] and _safety_dumps(site) == []
    assert site.calls("systemctl") == [] and site.calls("mariadb-drop") == [] and site.calls("mariadb-import") == []
    assert "[Dry Run] Would load" in out


def test_code_only(updated_site):
    site = updated_site
    result = site.run(*ROLLBACK, "--rollback-code-only")
    assert result.returncode == 0, _out(result)
    assert site.live_version() == OLD_VERSION
    assert site.calls("mariadb-drop") == [] and _safety_dumps(site) == []
    assert "Only the code is restored" in _out(result)


def test_db_only_without_safety_dump(updated_site):
    site = updated_site
    result = site.run(*ROLLBACK, "--rollback-db-only", "--rollback-no-safety-dump")
    assert result.returncode == 0, _out(result)
    assert site.live_version() == NEW_VERSION
    assert site.calls("mariadb-import") and _safety_dumps(site) == []
    assert "No safety dump was made" in _out(result)


def test_manual_paths_without_record(updated_site):
    site = updated_site
    (record,) = load_run_records(site.backups, "moodle")
    os.remove(record["record_path"])
    result = site.run(*ROLLBACK[:2])
    assert result.returncode == 1
    assert "--rollback-backup <dir>" in _out(result)
    result = site.run("--rollback", "--non-interactive", "--rollback-backup", record["backup_folder"],
                      "--rollback-dump", record["dump_file"])
    assert result.returncode == 0, _out(result)
    assert site.live_version() == OLD_VERSION
    assert site.calls("mariadb-import")


def test_code_root_of_backup(tmp_path):
    from modules.rollback import code_root_of_backup
    full = tmp_path / "moodle_bak_full_x"
    (full / "moodle").mkdir(parents=True)
    partial = tmp_path / "moodle_bak_partial_x"
    partial.mkdir()
    assert code_root_of_backup(str(full), "moodle") == str(full / "moodle")
    assert code_root_of_backup(str(partial), "moodle") == str(partial)
    assert code_root_of_backup(str(partial), "moodle", "full") == str(partial / "moodle")
    assert code_root_of_backup(str(full), "moodle", "partial") == str(full)


def test_rollback_from_full_backup(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE, "--full-backup")
    assert result.returncode == 0, _out(result)
    site.write_config(allow_rollback="True")
    result = site.run(*ROLLBACK)
    assert result.returncode == 0, _out(result)
    assert site.live_version() == OLD_VERSION
    assert os.path.isfile(os.path.join(site.live, "config.php"))


# --- database server tuning (rollback_tune_db) -----------------------------------------

def _tuned(site, **config):
    site.write_config(allow_rollback="True", rollback_tune_db="True", **config)
    return site


def test_tuning_is_off_by_default(updated_site):
    result = updated_site.run(*ROLLBACK)
    assert result.returncode == 0, _out(result)
    assert updated_site.calls("mariadb-globals") == [] and updated_site.calls("mariadb-set") == []


def test_tuning_wraps_only_the_import_and_is_put_back(updated_site):
    site = _tuned(updated_site)
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert site.live_version() == OLD_VERSION
    sets = [c[1] for c in site.calls("mariadb-set")]
    assert sets == [
        "SET GLOBAL innodb_flush_log_at_trx_commit = 2;", "SET GLOBAL sync_binlog = 0;",
        f"SET GLOBAL max_allowed_packet = {1024 ** 3};", "SET GLOBAL net_read_timeout = 600;",
        "SET GLOBAL net_write_timeout = 600;",
        "SET GLOBAL innodb_flush_log_at_trx_commit = 1;", "SET GLOBAL sync_binlog = 1;",
        "SET GLOBAL max_allowed_packet = 16777216;", "SET GLOBAL net_read_timeout = 30;",
        "SET GLOBAL net_write_timeout = 60;",
    ]
    # Tuned after the safety dump and the drop's table listing, put back right after the import.
    names = [c[0] for c in site.calls()]
    first_set = names.index("mariadb-set")
    last_set = len(names) - 1 - names[::-1].index("mariadb-set")
    assert names.index("mariadb-dump") < first_set < names.index("mariadb-drop")
    assert names.index("mariadb-import") < last_set < names.index("php")
    # As local root through the socket: no user, and never the Moodle user's password.
    assert site.calls("mariadb-globals") == [["mariadb-globals", "", ""]]
    # The manual undo is logged before anything changes.
    assert "To undo by hand: SET GLOBAL innodb_flush_log_at_trx_commit = 1;" in out
    assert "Database server settings restored." in out
    assert "temporarily tune the database server" in out


def test_tuning_user_from_config(updated_site):
    site = _tuned(updated_site, rollback_tune_db_user="dbadmin")
    result = site.run(*ROLLBACK)
    assert result.returncode == 0, _out(result)
    assert site.calls("mariadb-globals") == [["mariadb-globals", "dbadmin", ""]]


def test_settings_already_suitable_are_left_alone(updated_site):
    site = _tuned(updated_site)
    result = site.run(*ROLLBACK, FAKE_DB_GLOBALS=f"2\t0\t{2 * 1024 ** 3}\t600\t28800")
    assert result.returncode == 0, _out(result)
    assert site.calls("mariadb-set") == []
    assert "already suitable" in _out(result)


def test_no_admin_rights_imports_untuned(updated_site):
    site = _tuned(updated_site)
    result = site.run(*ROLLBACK, FAKE_GLOBALS_RC=1)
    out = _out(result)
    assert result.returncode == 0, out
    assert site.live_version() == OLD_VERSION and site.calls("mariadb-import")
    assert site.calls("mariadb-set") == []
    assert "loaded without tuning" in out


def test_one_refused_setting_is_skipped(updated_site):
    site = _tuned(updated_site)
    result = site.run(*ROLLBACK, FAKE_SET_GLOBAL_FAIL="sync_binlog")
    out = _out(result)
    assert result.returncode == 0, out
    assert "Could not set sync_binlog" in out
    # Only what was changed is put back.
    restores = [c[1] for c in site.calls("mariadb-set")][5:]
    assert "SET GLOBAL sync_binlog = 1;" not in restores
    assert "SET GLOBAL innodb_flush_log_at_trx_commit = 1;" in restores


def test_settings_are_put_back_after_a_failed_import(updated_site):
    site = _tuned(updated_site)
    result = site.run(*ROLLBACK, FAKE_IMPORT_RC=1)
    assert result.returncode == 1
    sets = [c[1] for c in site.calls("mariadb-set")]
    assert sets[-1] == "SET GLOBAL net_write_timeout = 60;" and len(sets) == 10
    assert [c[1] for c in site.calls("systemctl")] == ["stop"]


def test_failed_put_back_is_reported_but_rollback_completes(updated_site):
    site = _tuned(updated_site)
    result = site.run(*ROLLBACK, FAKE_SET_GLOBAL_FAIL="sync_binlog = 1;")
    out = _out(result)
    assert result.returncode == 1
    assert site.live_version() == OLD_VERSION
    assert "Restore it by hand (or restart the database server): SET GLOBAL sync_binlog = 1;" in out
    assert "FAILED STEPS: Restoring the database server settings" in out
    # The restored database still gets its caches purged and the site comes back.
    assert ["php", "purge_caches.php"] in site.calls("php")
    assert [c[1] for c in site.calls("systemctl")] == ["stop", "start"]


def test_tuning_dry_run_touches_nothing(updated_site):
    site = _tuned(updated_site)
    result = site.run(*ROLLBACK, "--dry-run")
    assert result.returncode == 0, _out(result)
    assert site.calls("mariadb-globals") == [] and site.calls("mariadb-set") == []
    assert "[Dry Run] Would temporarily set innodb_flush_log_at_trx_commit" in _out(result)


def test_code_only_rollback_never_tunes(updated_site):
    site = _tuned(updated_site)
    result = site.run(*ROLLBACK, "--rollback-code-only")
    assert result.returncode == 0, _out(result)
    assert site.calls("mariadb-globals") == []


# --- memory settings (rollback_tune_db_memory) -------------------------------------------

BIG_DB = {"FAKE_DB_SIZE_MB": "8192", "FAKE_DISK_FREE": str(500 * 1024 ** 3)}
MEMORY_SETS = [f"SET GLOBAL innodb_buffer_pool_size = {10 * 1024 ** 3};",
               f"SET GLOBAL innodb_log_file_size = {1024 ** 3};"]
MEMORY_RESTORES = ["SET GLOBAL innodb_buffer_pool_size = 134217728;",
                   "SET GLOBAL innodb_log_file_size = 100663296;"]


@pytest.fixture
def big_server(updated_site, tmp_path):
    """A local 32 GB server with 20 GB free and an 8 GB database."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal: {32 * 1024 ** 2} kB\nMemAvailable: {20 * 1024 ** 2} kB\n")
    return updated_site, {**BIG_DB, "FAKE_MEMINFO": str(meminfo)}


def _sets(site):
    return [c[1] for c in site.calls("mariadb-set")]


def test_memory_true_applies_and_puts_back(big_server):
    site, env = big_server
    _tuned(site, rollback_tune_db_memory="True")
    result = site.run(*ROLLBACK, **env)
    out = _out(result)
    assert result.returncode == 0, out
    sets = _sets(site)
    assert sets[5:7] == MEMORY_SETS
    assert sets[-2:] == MEMORY_RESTORES
    assert "including innodb_buffer_pool_size 128M -> 10G, innodb_log_file_size 96M -> 1G" in out
    assert "innodb_buffer_pool_size: 128M -> 10G" in out
    # Permanent values are only recommended.
    assert "consider adding to the [mysqld] section" in out
    assert "  innodb_buffer_pool_size = 10G" in out and "  innodb_log_file_size = 1G" in out


def test_memory_ask_is_not_applied_without_a_terminal(big_server):
    site, env = big_server
    _tuned(site)  # rollback_tune_db_memory defaults to ask
    result = site.run(*ROLLBACK, **env)
    out = _out(result)
    assert result.returncode == 0, out
    assert not set(MEMORY_SETS) & set(_sets(site)) and len(_sets(site)) == 10
    assert "nobody can confirm in non-interactive mode" in out
    assert "  innodb_buffer_pool_size = 10G" in out


@pytest.mark.parametrize("answer, applied", [("y", True), ("n", False), ("", False)])
def test_memory_ask_interactively(big_server, answer, applied):
    site, env = big_server
    _tuned(site, rollback_tune_db_memory="ask")
    result = site.run("--rollback", input=f"1\n{answer}\n\nmoodle\n", **env)
    out = _out(result)
    assert result.returncode == 0, out
    assert "Temporarily raise innodb_buffer_pool_size 128M -> 10G, innodb_log_file_size 96M -> 1G" in out
    assert (MEMORY_SETS[0] in _sets(site)) is applied
    assert site.live_version() == OLD_VERSION


def test_memory_false_only_recommends(big_server):
    site, env = big_server
    _tuned(site, rollback_tune_db_memory="False")
    result = site.run("--rollback", input="1\n\nmoodle\n", **env)
    out = _out(result)
    assert result.returncode == 0, out
    assert "Temporarily raise" not in out
    assert "rollback_tune_db_memory = False" in out
    assert not set(MEMORY_SETS) & set(_sets(site))


def test_value_capped_by_the_server_is_not_put_back(big_server):
    site, env = big_server
    _tuned(site, rollback_tune_db_memory="True")
    result = site.run(*ROLLBACK, FAKE_SET_GLOBAL_IGNORED="innodb_buffer_pool_size", **env)
    out = _out(result)
    assert result.returncode == 0, out
    assert "The database server kept innodb_buffer_pool_size at 128M" in out
    assert MEMORY_RESTORES[0] not in _sets(site) and MEMORY_RESTORES[1] in _sets(site)


def test_unknown_memory_only_recommends(updated_site):
    site = _tuned(updated_site, rollback_tune_db_memory="True")
    result = site.run(*ROLLBACK, **BIG_DB, FAKE_MEMINFO="/nonexistent/meminfo")
    out = _out(result)
    assert result.returncode == 0, out
    assert MEMORY_SETS[0] not in _sets(site) and MEMORY_SETS[1] in _sets(site)
    assert "free memory of the database server is unknown" in out


def test_invalid_memory_mode_changes_nothing(updated_site):
    site = _tuned(updated_site, rollback_tune_db_memory="sometimes")
    result = site.run(*ROLLBACK)
    assert result.returncode == 1
    assert "rollback_tune_db_memory must be ask, True or False" in _out(result)
    assert site.calls("mariadb-dump") == [] and site.calls("systemctl") == []


# --- loading over several connections (rollback_import_jobs) ------------------------------

def _dump_with_tables(site, count=3):
    """Give the run's dump table markers, as a real mariadb-dump writes them."""
    (record,) = load_run_records(site.backups, "moodle")
    with open(record["dump_file"]) as f:
        lines = f.read().splitlines()
    tables = []
    for i in range(count):
        tables += ["--", f"-- Table structure for table `mdl_t{i}`", "--",
                   f"CREATE TABLE `mdl_t{i}` (id int);", f"INSERT INTO `mdl_t{i}` VALUES (1);"]
    with open(record["dump_file"], "w") as f:
        f.write("\n".join(lines[:-1] + tables + lines[-1:]) + "\n")
    return site


def test_dump_loads_over_several_connections_by_default(updated_site):
    site = _dump_with_tables(updated_site)
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert site.live_version() == OLD_VERSION
    imports = site.calls("mariadb-import")
    assert 1 <= len(imports) <= 3  # one table each; a connection may take several
    assert all(call == ["mariadb-import", "moodle"] for call in imports)
    assert "over up to 4 connections" in out
    assert "Loaded 3 table(s) over" in out and "Database restored from" in out


def test_import_jobs_one_loads_over_one_connection(updated_site):
    site = _dump_with_tables(updated_site)
    site.write_config(allow_rollback="True", rollback_import_jobs="1")
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert len(site.calls("mariadb-import")) == 1
    assert "connections" not in out


@pytest.mark.parametrize("value", ["0", "33", "many", "-1"])
def test_invalid_import_jobs_changes_nothing(updated_site, value):
    site = updated_site
    site.write_config(allow_rollback="True", rollback_import_jobs=value)
    result = site.run(*ROLLBACK)
    assert result.returncode == 1
    assert "rollback_import_jobs must be a whole number from 1 to 32. Nothing was changed." in _out(result)
    assert site.live_version() == NEW_VERSION
    assert site.calls("systemctl") == [] and site.calls("mariadb-dump") == []


def test_code_only_ignores_invalid_import_jobs(updated_site):
    site = updated_site
    site.write_config(allow_rollback="True", rollback_import_jobs="many")
    result = site.run(*ROLLBACK, "--rollback-code-only")
    assert result.returncode == 0, _out(result)


def test_failed_parallel_import_keeps_webserver_stopped(updated_site):
    site = _dump_with_tables(updated_site)
    result = site.run(*ROLLBACK, FAKE_IMPORT_RC=1)
    out = _out(result)
    assert result.returncode == 1
    assert "Loading the dump failed: ERROR 2006: MySQL server has gone away" in out
    assert [c[1] for c in site.calls("systemctl")] == ["stop"]
    assert "left stopped" in out


def test_dry_run_names_the_connections(updated_site):
    result = updated_site.run(*ROLLBACK, "--dry-run")
    assert "[Dry Run] Would load" in _out(result) and "over up to 4 connections" in _out(result)


def test_deferred_indexes_are_opt_in_and_named(updated_site):
    site = _dump_with_tables(updated_site)
    site.write_config(allow_rollback="True", rollback_defer_indexes="True")
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert site.live_version() == OLD_VERSION
    assert "adding each table's secondary indexes after its data (rollback_defer_indexes)" in out
    assert "over up to 4 connections, adding secondary indexes after each table's data" in out
    assert site.calls("mariadb-tmpdir") == [["mariadb-tmpdir"]]


def test_deferred_indexes_off_by_default(updated_site):
    result = _dump_with_tables(updated_site).run(*ROLLBACK)
    assert result.returncode == 0, _out(result)
    assert "secondary indexes" not in _out(result)
