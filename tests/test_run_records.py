"""Run records tie each run's directory backup and DB dump together."""
import json
import os

from helpers import NEW_VERSION, OLD_VERSION, Site

from modules.moodle_backup import MoodleBackupManager
from modules.run_records import load_run_records, write_run_record

ALL_STEPS = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
             "--moodle-cli-upgrade", "--restart-webserver"]


def test_write_and_load_newest_first(tmp_path):
    write_run_record(str(tmp_path), "moodle", "2026-01-01-00-00-00", succeeded=True)
    write_run_record(str(tmp_path), "moodle", "2026-02-01-00-00-00", succeeded=False)
    write_run_record(str(tmp_path), "other", "2026-03-01-00-00-00")
    records = load_run_records(str(tmp_path), "moodle")
    assert [r["timestamp"] for r in records] == ["2026-02-01-00-00-00", "2026-01-01-00-00-00"]
    assert records[0]["succeeded"] is False
    assert oct(os.stat(records[0]["record_path"]).st_mode & 0o777) == "0o600"


def test_same_timestamp_does_not_overwrite(tmp_path):
    first = write_run_record(str(tmp_path), "moodle", "2026-01-01-00-00-00", n=1)
    second = write_run_record(str(tmp_path), "moodle", "2026-01-01-00-00-00", n=2)
    assert first != second
    assert sorted(r["n"] for r in load_run_records(str(tmp_path), "moodle")) == [1, 2]


def test_invalid_records_are_ignored(tmp_path):
    (tmp_path / "moodle_run_2026-01-01-00-00-00.json").write_text("{not json")
    (tmp_path / "moodle_run_2026-01-02-00-00-00.json").write_text("[1, 2]")
    assert load_run_records(str(tmp_path), "moodle") == []


def test_e2e_run_writes_a_record(tmp_path):
    site = Site(tmp_path)
    result = site.run(*ALL_STEPS)
    assert result.returncode == 0, result.stdout + result.stderr
    (record,) = load_run_records(site.backups, "moodle")
    (backup,) = [n for n in os.listdir(site.backups) if "_bak_" in n]
    (dump,) = os.listdir(site.dumps)
    assert record["backup_folder"] == os.path.join(site.backups, backup)
    assert record["backup_type"] == "partial"
    assert record["dump_file"] == os.path.join(site.dumps, dump)
    assert record["dbname"] == "moodle"
    assert record["moodle_path"] == os.path.realpath(site.live)
    assert record["version_before"] == OLD_VERSION
    assert record["release_after"] == f"{NEW_VERSION[:4]} test"
    assert record["branch"] == "MOODLE_TEST"
    assert record["succeeded"] is True


def test_e2e_failed_run_is_recorded_as_failed(tmp_path):
    site = Site(tmp_path)
    result = site.run(*ALL_STEPS, FAKE_UPGRADE_RC=1)
    assert result.returncode == 1
    (record,) = load_run_records(site.backups, "moodle")
    assert record["succeeded"] is False and record["backup_folder"] and record["dump_file"]


def test_e2e_dry_run_writes_no_record(tmp_path):
    site = Site(tmp_path)
    site.run(*ALL_STEPS, "--dry-run")
    assert load_run_records(site.backups, "moodle") == []


def test_pruning_removes_records_of_removed_backups(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    old = backups / "moodle_bak_partial_2026-01-01-00-00-00"
    new = backups / "moodle_bak_partial_2026-02-01-00-00-00"
    old.mkdir()
    new.mkdir()
    write_run_record(str(backups), "moodle", "2026-01-01-00-00-00", backup_folder=str(old), dump_file=None)
    write_run_record(str(backups), "moodle", "2026-02-01-00-00-00", backup_folder=str(new), dump_file=None)
    # A record whose dump still exists is kept even when its backup goes.
    dump = tmp_path / "moodle_2025-01-01-00-00-00.sql"
    dump.write_text("--")
    write_run_record(str(backups), "moodle", "2025-12-01-00-00-00",
                     backup_folder=str(backups / "moodle_bak_partial_2025-12-01-00-00-00"), dump_file=str(dump))
    manager = MoodleBackupManager(str(tmp_path / "www"), "moodle", str(backups))
    manager.backup_folder = str(new)
    manager.prune_old_backups(1)
    assert [r["timestamp"] for r in load_run_records(str(backups), "moodle")] == [
        "2026-02-01-00-00-00", "2025-12-01-00-00-00"]


def test_full_backup_skips_records(tmp_path):
    www = tmp_path / "www"
    (www / "moodle").mkdir(parents=True)
    (www / "moodle" / "index.php").write_text("x")
    write_run_record(str(www), "moodle", "2026-01-01-00-00-00")
    manager = MoodleBackupManager(str(www), "moodle", str(www))
    excludes = manager._own_output_excludes(os.path.join(str(www), ""))
    assert "/moodle_run_*.json" in excludes
    with open(os.path.join(str(www), "moodle_run_2026-01-01-00-00-00.json")) as f:
        assert json.load(f)["format"] == 1
