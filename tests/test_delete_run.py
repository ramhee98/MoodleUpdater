"""--delete-run: remove an earlier run's backup, dump and record."""
import json
import os
import time

import pytest
from helpers import Site

from modules.cli import parse_args
from modules.run_records import load_run_records

UPDATE = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
          "--moodle-cli-upgrade", "--restart-webserver"]


def _out(result):
    return result.stdout + result.stderr


@pytest.fixture
def site(tmp_path):
    """A site with two update runs (older first)."""
    site = Site(tmp_path)
    for _ in range(2):
        result = site.run(*UPDATE)
        assert result.returncode == 0, _out(result)
        time.sleep(1.1)  # backup names have one-second resolution
    return site


def _records(site):
    return load_run_records(site.backups, "moodle")


def _set(record, **fields):
    with open(record["record_path"]) as f:
        data = json.load(f)
    data.update(fields)
    with open(record["record_path"], "w") as f:
        json.dump(data, f)


def test_delete_removes_backup_dump_and_record(site):
    newer, older = _records(site)
    result = site.run("--delete-run", older["timestamp"], "--non-interactive")
    out = _out(result)
    assert result.returncode == 0, out
    assert not os.path.exists(older["backup_folder"]) and not os.path.exists(older["dump_file"])
    assert not os.path.exists(older["record_path"])
    assert f"Run {older['timestamp']} deleted." in out
    # The other run is untouched.
    (left,) = _records(site)
    assert left["timestamp"] == newer["timestamp"]
    assert os.path.isdir(newer["backup_folder"]) and os.path.isfile(newer["dump_file"])


def test_interactive_delete_asks_first(site):
    _, older = _records(site)
    result = site.run("--delete-run", older["timestamp"], input="n\n")
    assert result.returncode == 1
    assert f"Delete run {older['timestamp']}?" in result.stdout
    assert "Nothing was deleted." in _out(result)
    assert os.path.isdir(older["backup_folder"]) and os.path.exists(older["record_path"])
    result = site.run("--delete-run", older["timestamp"], input="y\n")
    assert result.returncode == 0, _out(result)
    assert not os.path.exists(older["backup_folder"])


def test_delete_is_never_the_default(site):
    _, older = _records(site)
    result = site.run("--delete-run", older["timestamp"], input="\n")
    assert result.returncode == 1
    assert os.path.isdir(older["backup_folder"])


def test_dry_run_shows_what_would_go(site):
    _, older = _records(site)
    result = site.run("--delete-run", older["timestamp"], "--dry-run")
    out = _out(result)
    assert result.returncode == 0, out
    assert f"would delete backup {older['backup_folder']}" in out
    assert f"would delete dump {older['dump_file']}" in out
    assert f"would delete record {older['record_path']}" in out
    assert "[Dry Run] Nothing was deleted." in out
    assert os.path.isdir(older["backup_folder"]) and os.path.exists(older["record_path"])


def test_pinned_run_is_refused(site):
    _, older = _records(site)
    assert site.run("--pin-run", older["timestamp"]).returncode == 0
    result = site.run("--delete-run", older["timestamp"], "--non-interactive")
    assert result.returncode == 1
    assert f"is pinned. Unpin it first with --unpin-run {older['timestamp']}" in _out(result)
    assert os.path.isdir(older["backup_folder"])


def test_late_dump_goes_with_its_dump(tmp_path):
    site = Site(tmp_path)
    site.write_config(dump_late_tables="logstore_standard_log")
    assert site.run(*UPDATE).returncode == 0
    (record,) = _records(site)
    assert os.path.isfile(record["late_dump_file"])
    result = site.run("--delete-run", record["timestamp"], "--non-interactive")
    assert result.returncode == 0, _out(result)
    assert os.listdir(site.dumps) == []


def test_rollback_leftovers_can_be_deleted(site):
    site.write_config(allow_rollback="True")
    result = site.run("--rollback", "--non-interactive", "--rollback-run", "latest")
    assert result.returncode == 0, _out(result)
    rollback = _records(site)[0]
    assert os.path.basename(rollback["backup_folder"]).startswith(".moodle_rolledback_")
    result = site.run("--delete-run", rollback["timestamp"], "--non-interactive")
    assert result.returncode == 0, _out(result)
    assert not os.path.exists(rollback["backup_folder"]) and not os.path.exists(rollback["dump_file"])


def test_files_already_gone_only_remove_the_record(site):
    _, older = _records(site)
    os.remove(older["dump_file"])
    result = site.run("--delete-run", older["timestamp"], "--non-interactive")
    assert result.returncode == 0, _out(result)
    assert not os.path.exists(older["backup_folder"]) and not os.path.exists(older["record_path"])


def test_record_naming_a_foreign_folder_is_refused(site, tmp_path):
    _, older = _records(site)
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "data.txt").write_text("keep me")
    _set(older, backup_folder=str(precious))
    result = site.run("--delete-run", older["timestamp"], "--non-interactive")
    assert result.returncode == 1
    assert "does not have a name MoodleUpdater writes" in _out(result) and "Nothing was deleted." in _out(result)
    assert (precious / "data.txt").read_text() == "keep me"
    assert os.path.isfile(older["dump_file"]) and os.path.exists(older["record_path"])


def test_record_naming_a_symlink_to_the_live_code_is_refused(site):
    _, older = _records(site)
    # A backup name that leads to the live code: never followed, never deleted.
    fake = os.path.join(site.www, "moodle_bak_partial_2020-01-01-00-00-00")
    os.symlink(site.live, fake)
    _set(older, backup_folder=fake)
    result = site.run("--delete-run", older["timestamp"], "--non-interactive")
    assert result.returncode == 1
    assert "is a symlink" in _out(result)
    assert os.path.isfile(os.path.join(site.live, "config.php"))


def test_unknown_run(site):
    result = site.run("--delete-run", "2020-01-01-00-00-00", "--non-interactive")
    assert result.returncode == 1
    assert "No run '2020-01-01-00-00-00' found" in _out(result)


@pytest.mark.parametrize("argv, message", [
    (["--delete-run", "x", "--note", "y"], "--delete-run does not take --note"),
    (["--delete-run", "x", "--pin-run", "y"], "exclude each other"),
    (["--delete-run", "x", "--rollback"], "cannot be combined with --rollback"),
    (["--pin-run", "x", "--dry-run"], "cannot be combined with --dry-run"),
])
def test_delete_run_options(argv, message, capsys):
    with pytest.raises(SystemExit):
        parse_args(argv)
    assert message in capsys.readouterr().err


def test_delete_run_takes_dry_run():
    args = parse_args(["--delete-run", "x", "--dry-run"])
    assert args.delete_run == "x" and args.dry_run
