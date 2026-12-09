"""dump_late_tables: big tables dumped to their own file and loaded after the site is up."""
import os
import stat

import pytest
from helpers import NEW_VERSION, OLD_VERSION, Site

from modules.late_tables import (
    dump_late_tables, ids_line, late_path, main_header, parse_late_tables, read_late_ids,
    set_next_ids_sql, supports_ignore_table_data, validate_late_dump,
)
from modules.moodle_backup import MoodleBackupManager
from modules.run_records import load_run_records

UPDATE = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
          "--moodle-cli-upgrade", "--restart-webserver"]
ROLLBACK = ["--rollback", "--non-interactive", "--rollback-run", "latest"]
LOG = "mdl_logstore_standard_log"


def _out(result):
    return result.stdout + result.stderr


# --- the setting and the file format ---------------------------------------------------

def test_parse_late_tables():
    assert parse_late_tables("", "mdl_") == []
    assert parse_late_tables(" logstore_standard_log , task_log,,logstore_standard_log", "mdl_") == [
        LOG, "mdl_task_log"]
    assert parse_late_tables("log", "") == ["log"]


@pytest.mark.parametrize("setting, prefix", [
    ("mdl_logstore`; DROP", "mdl_"), ("Log", "mdl_"), ("log-store", "mdl_"), ("log", "m`"),
])
def test_parse_late_tables_rejects_non_identifiers(setting, prefix):
    with pytest.raises(ValueError):
        parse_late_tables(setting, prefix)


def test_late_path():
    assert late_path("/d/moodle_2026-01-01-00-00-00.sql") == "/d/moodle_2026-01-01-00-00-00.late.sql"
    assert late_path("/d/moodle_x_before_rollback.sql") == "/d/moodle_x_before_rollback.late.sql"


def test_main_header_round_trip(tmp_path):
    main = tmp_path / "moodle.sql"
    main.write_text(main_header([LOG, "mdl_task_log"], str(tmp_path / "moodle.late.sql")) + "-- MariaDB dump\n")
    assert dump_late_tables(str(main)) == [LOG, "mdl_task_log"]
    assert "(their rows are in moodle.late.sql)" in main.read_text()
    plain = tmp_path / "plain.sql"
    plain.write_text("-- MariaDB dump\n")
    assert dump_late_tables(str(plain)) == []


def _late(tmp_path, body="INSERT IGNORE INTO `mdl_logstore_standard_log` VALUES (1);\n", ids=None):
    path = tmp_path / "moodle.late.sql"
    path.write_text(body + "-- Dump completed\n" + (ids_line(ids) if ids is not None else ""))
    return str(path)


def test_read_late_ids(tmp_path):
    assert read_late_ids(_late(tmp_path, ids={LOG: 1001})) == {LOG: 1001}
    assert read_late_ids(_late(tmp_path)) is None
    assert read_late_ids(_late(tmp_path, ids={LOG: 0})) is None
    assert read_late_ids(_late(tmp_path, ids={LOG: "1"})) is None


def test_validate_late_dump(tmp_path):
    good = _late(tmp_path, ids={LOG: 1001})
    assert validate_late_dump(good, [LOG]) is None
    assert "missing" in validate_late_dump(str(tmp_path / "nope.sql"), [LOG])
    assert "but the main dump is missing" in validate_late_dump(good, [LOG, "mdl_task_log"])
    link = tmp_path / "link.sql"
    link.symlink_to(good)
    assert "not a regular file" in validate_late_dump(str(link), [LOG])
    assert "incomplete" in validate_late_dump(_late(tmp_path), [LOG])


@pytest.mark.parametrize("statement", ["DROP TABLE IF EXISTS `x`;", "CREATE TABLE `x` (id int);",
                                       "LOCK TABLES `x` WRITE;", "USE `moodle`;"])
def test_validate_late_dump_refuses_statements_that_replace_or_lock(tmp_path, statement):
    path = _late(tmp_path, body=statement + "\n", ids={LOG: 5})
    assert "was not made by MoodleUpdater" in validate_late_dump(path, [LOG])


def test_set_next_ids_sql():
    assert set_next_ids_sql({LOG: 1001, "mdl_a": 7, "bad`name": 3}) == (
        "ALTER TABLE `mdl_a` AUTO_INCREMENT = 7; ALTER TABLE `mdl_logstore_standard_log` AUTO_INCREMENT = 1001;")


def test_supports_ignore_table_data(tmp_path):
    tool = tmp_path / "dump"
    tool.write_text("#!/bin/sh\necho '  --ignore-table-data=name'\n")
    tool.chmod(0o755)
    assert supports_ignore_table_data(str(tool))
    tool.write_text("#!/bin/sh\necho '  --ignore-table=name'\n")
    assert not supports_ignore_table_data(str(tool))
    assert not supports_ignore_table_data(str(tmp_path / "missing"))


def test_prune_removes_late_companions(tmp_path):
    dumps = tmp_path / "dumps"
    dumps.mkdir()
    for name in ["moodle_2026-01-01-00-00-00.sql", "moodle_2026-01-01-00-00-00.late.sql",
                 "moodle_2026-02-01-00-00-00.sql", "moodle_2026-02-01-00-00-00.late.sql"]:
        (dumps / name).write_text("-- dump")
    manager = MoodleBackupManager(str(tmp_path / "www"), "moodle", str(tmp_path / "backups"))
    manager.dump_file = str(dumps / "moodle_2026-02-01-00-00-00.sql")
    manager.prune_old_backups(1, dbname="moodle")
    assert sorted(os.listdir(dumps)) == ["moodle_2026-02-01-00-00-00.late.sql", "moodle_2026-02-01-00-00-00.sql"]


# --- update: the dump is split ---------------------------------------------------------

def _split_site(tmp_path, **config):
    site = Site(tmp_path)
    site.write_config(dump_late_tables="logstore_standard_log", **config)
    return site


def test_update_writes_main_and_late_dump(tmp_path):
    site = _split_site(tmp_path)
    result = site.run(*UPDATE)
    out = _out(result)
    assert result.returncode == 0, out
    (record,) = load_run_records(site.backups, "moodle")
    main, late = record["dump_file"], record["late_dump_file"]
    assert late == late_path(main)
    for path in (main, late):
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert dump_late_tables(main) == [LOG]
    assert read_late_ids(late) == {LOG: 1001}
    assert validate_late_dump(late, [LOG]) is None
    (dump,) = site.calls("mariadb-dump")
    assert f"--ignore-table-data=moodle.{LOG}" in dump
    assert dump.index(f"--ignore-table-data=moodle.{LOG}") < dump.index("--databases")
    (late_dump,) = site.calls("mariadb-dump-late")
    assert late_dump[-2:] == ["moodle", LOG]
    assert "--insert-ignore" in late_dump and "--skip-add-locks" in late_dump
    # The next ids are read once both dumps are done.
    assert len(site.calls("mariadb-next-ids")) == 1
    assert not [n for n in os.listdir(site.dumps) if ".partial." in n]


def test_without_ignore_table_data_everything_goes_into_one_dump(tmp_path):
    site = _split_site(tmp_path)
    result = site.run(*UPDATE, FAKE_DUMP_NO_IGNORE_TABLE_DATA=1)
    out = _out(result)
    assert result.returncode == 0, out
    assert "has no --ignore-table-data" in out
    (record,) = load_run_records(site.backups, "moodle")
    assert not record.get("late_dump_file")
    assert dump_late_tables(record["dump_file"]) == []
    assert site.calls("mariadb-dump-late") == []
    assert not [n for n in os.listdir(site.dumps) if n.endswith(".late.sql")]


def test_missing_table_is_skipped(tmp_path):
    site = _split_site(tmp_path)
    result = site.run(*UPDATE, FAKE_LATE_MISSING=LOG)
    out = _out(result)
    assert result.returncode == 0, out
    assert f"dump_late_tables: {LOG} not found in moodle; skipped." in out
    assert site.calls("mariadb-dump-late") == []


def test_failed_late_dump_fails_the_dump_and_leaves_no_files(tmp_path):
    site = _split_site(tmp_path)
    result = site.run(*UPDATE, FAKE_LATE_DUMP_RC=2)
    out = _out(result)
    assert result.returncode == 1
    assert site.live_version() == OLD_VERSION  # the clone is not swapped in after a failed dump
    assert "Lost connection during the late dump" in out
    leftovers = os.listdir(site.dumps) if os.path.isdir(site.dumps) else []
    assert leftovers == []


def test_invalid_setting_changes_nothing(tmp_path):
    site = Site(tmp_path)
    site.write_config(dump_late_tables="logstore`; DROP")
    result = site.run(*UPDATE)
    assert result.returncode == 1
    assert "dump_late_tables:" in _out(result) and "Nothing was changed." in _out(result)
    assert site.live_version() == OLD_VERSION
    assert site.calls("mariadb-dump") == [] and site.calls("systemctl") == []


# --- rollback: the late rows are loaded after the site is up ---------------------------

@pytest.fixture
def split_site(tmp_path):
    site = _split_site(tmp_path)
    result = site.run(*UPDATE)
    assert result.returncode == 0, _out(result)
    site.write_config(dump_late_tables="logstore_standard_log", allow_rollback="True")
    open(site.fake_log, "w").close()
    return site


def _order(site):
    """Which tools ran, in order, with systemctl split by action."""
    return [c[0] if c[0] != "systemctl" else "systemctl-" + c[1] for c in site.calls()
            if c[0] in ("mariadb-drop", "mariadb-import", "mariadb-alter", "mariadb-late-import", "systemctl")]


def test_rollback_loads_late_rows_after_the_site_is_up(split_site):
    site = split_site
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert site.live_version() == OLD_VERSION
    order = _order(site)
    assert order[0] == "systemctl-stop" and order[-1] == "mariadb-late-import"
    assert order.index("mariadb-drop") < order.index("mariadb-import") < order.index("mariadb-alter") \
        < order.index("systemctl-start") < order.index("mariadb-late-import")
    (alter,) = site.calls("mariadb-alter")
    assert alter[1] == f"ALTER TABLE `{LOG}` AUTO_INCREMENT = 1001;"
    (late,) = site.calls("mariadb-late-import")
    assert late[1:] == ["moodle", LOG]
    assert "load the rows of mdl_logstore_standard_log" in out
    assert "The site is back up" in out and "Late tables loaded in" in out


def test_safety_dump_is_split_too(split_site):
    site = split_site
    result = site.run(*ROLLBACK)
    assert result.returncode == 0, _out(result)
    names = os.listdir(site.dumps)
    (safety,) = [n for n in names if n.endswith("_before_rollback.sql")]
    assert safety.replace(".sql", ".late.sql") in names
    assert "_before_rollback.late.sql" in _out(result)  # in the undo command


def test_failed_late_load_keeps_the_site_up(split_site):
    site = split_site
    result = site.run(*ROLLBACK, FAKE_LATE_IMPORT_RC=1)
    out = _out(result)
    assert result.returncode == 1
    assert [c[1] for c in site.calls("systemctl")] == ["stop", "start"]
    assert "Loading the late tables failed" in out and "Resume with: mariadb -u" in out
    assert "FAILED STEPS: Loading the late tables" in out


def test_failed_next_ids_loads_late_rows_before_the_site_starts(split_site):
    site = split_site
    result = site.run(*ROLLBACK, FAKE_ALTER_RC=1)
    out = _out(result)
    assert result.returncode == 0, out
    assert "Could not set the next ids" in out and "before the site starts" in out
    order = _order(site)
    assert order.index("mariadb-late-import") < order.index("systemctl-start")
    assert len(site.calls("mariadb-late-import")) == 1


def test_missing_late_file_is_refused_non_interactive(split_site):
    site = split_site
    (record,) = load_run_records(site.backups, "moodle")
    os.remove(record["late_dump_file"])
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 1
    assert "Refusing to restore the database" in out and "--rollback-skip-late" in out
    assert site.live_version() == NEW_VERSION
    assert site.calls("systemctl") == [] and site.calls("mariadb-drop") == []


def test_skip_late_restores_without_the_late_rows(split_site):
    site = split_site
    (record,) = load_run_records(site.backups, "moodle")
    os.remove(record["late_dump_file"])
    result = site.run(*ROLLBACK, "--rollback-skip-late")
    out = _out(result)
    assert result.returncode == 0, out
    assert "EMPTY" in out
    assert site.calls("mariadb-alter") == [] and site.calls("mariadb-late-import") == []
    assert site.calls("mariadb-import")


def test_skip_late_ignores_a_good_late_file(split_site):
    site = split_site
    result = site.run(*ROLLBACK, "--rollback-skip-late")
    assert result.returncode == 0, _out(result)
    assert site.calls("mariadb-late-import") == [] and site.calls("mariadb-alter") == []


def test_dry_run_loads_nothing(split_site):
    site = split_site
    result = site.run(*ROLLBACK, "--dry-run")
    out = _out(result)
    assert result.returncode == 0, out
    assert "[Dry Run] Would load" in out and "with the site up" in out
    assert site.calls("mariadb-late-import") == [] and site.calls("mariadb-alter") == []
    assert site.live_version() == NEW_VERSION
