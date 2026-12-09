"""What a rollback replaced: its own run record, keep_backups, the safety dump note."""
import datetime
import os
import time

import pytest
from helpers import NEW_VERSION, OLD_VERSION, Site

from modules.rollback import BEFORE_ROLLBACK, default_choice, describe_record, select_record
from modules.run_records import load_run_records

UPDATE = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
          "--moodle-cli-upgrade", "--restart-webserver"]
ROLLBACK = ["--rollback", "--non-interactive", "--rollback-run", "latest"]


def _out(result):
    return result.stdout + result.stderr


def _update_record(ts="2026-12-03-14-02-00"):
    return {"timestamp": ts, "release_before": "4.5.3", "release_after": "5.2+", "succeeded": True,
            "backup_folder": "/b", "backup_type": "partial", "dump_file": "/d"}


def _rollback_record(ts="2026-12-09-15-10-00", to="2026-12-03-14-02-00", succeeded=True):
    return {"timestamp": ts, "kind": BEFORE_ROLLBACK, "release_before": "5.2+", "release_after": "4.5.3",
            "backup_folder": "/a", "backup_type": "partial", "dump_file": "/s", "rolled_back_to": to,
            "succeeded": succeeded}


# --- choosing ------------------------------------------------------------------------

def test_latest_and_default_skip_records_of_rollbacks():
    records = [_rollback_record(), _update_record()]
    assert select_record(records, "latest")["timestamp"] == "2026-12-03-14-02-00"
    assert select_record(records, "2026-12-09-15-10-00")["kind"] == BEFORE_ROLLBACK
    assert default_choice(records) == 1
    assert select_record([_rollback_record()], "latest") is None
    assert default_choice([_rollback_record()]) == 0


def test_describe_marks_records_of_rollbacks():
    now = datetime.datetime(2026, 12, 9, 15, 15)
    assert describe_record(_rollback_record(), now) == (
        "2026-12-09 15:10  5.2+ -> 4.5.3  partial backup + dump  (5 min ago)  [before rollback to 2026-12-03 14:02]")
    assert describe_record(_rollback_record(to=None, succeeded=False), now).endswith(
        "[before rollback to files given by hand, rollback failed]")


# --- end to end ------------------------------------------------------------------------

@pytest.fixture
def site(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE)
    assert result.returncode == 0, _out(result)
    site.write_config(allow_rollback="True")
    open(site.fake_log, "w").close()
    return site


def _records(site):
    return load_run_records(site.backups, "moodle")


def _asides(site):
    return sorted(n for n in os.listdir(site.www) if n.startswith(".moodle_rolledback_"))


def _safety(site):
    return sorted(n for n in os.listdir(site.dumps) if "_before_rollback" in n)


def _rollback(site, *args, **env):
    time.sleep(1.1)  # timestamps have one-second resolution
    return site.run(*args, **env)


def test_rollback_writes_a_record_of_what_it_replaced(site):
    (update,) = _records(site)
    result = _rollback(site, *ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    rollback, again = _records(site)
    assert again["timestamp"] == update["timestamp"]
    assert rollback["kind"] == BEFORE_ROLLBACK and rollback["succeeded"] is True
    assert rollback["rolled_back_to"] == update["timestamp"]
    assert rollback["release_before"] == update["release_after"]
    assert rollback["release_after"] == update["release_before"]
    assert os.path.basename(rollback["backup_folder"]) == _asides(site)[0]
    assert os.path.basename(rollback["dump_file"]) == _safety(site)[0]
    assert rollback["dbname"] == "moodle" and rollback["backup_type"] == "partial"
    assert f"Undo this rollback with: sudo python3 moodle_updater.py --rollback --rollback-run {rollback['timestamp']}" in out
    assert "the site is still up while it runs: changes made meanwhile are not in it" in out


def test_undo_restores_the_state_before_the_rollback(site):
    assert _rollback(site, *ROLLBACK).returncode == 0
    assert site.live_version() == OLD_VERSION
    rollback = _records(site)[0]
    result = _rollback(site, "--rollback", "--non-interactive", "--rollback-run", rollback["timestamp"])
    out = _out(result)
    assert result.returncode == 0, out
    assert site.live_version() == NEW_VERSION
    assert "[before rollback to" in out  # the summary names what is restored
    assert len(_asides(site)) == 2  # the undo itself can be undone too


def test_latest_still_means_the_newest_update(site):
    assert _rollback(site, *ROLLBACK).returncode == 0
    result = _rollback(site, *ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert site.live_version() == OLD_VERSION
    summary = next(line for line in out.splitlines() if "restore the run" in line)
    assert "before rollback" not in summary


def test_interactive_default_is_the_newest_update(site):
    assert _rollback(site, *ROLLBACK).returncode == 0
    result = _rollback(site, "--rollback", input="\n\nmoodle\n")
    out = _out(result)
    assert result.returncode == 0, out
    assert "Choose a run [2]:" in result.stdout
    assert site.live_version() == OLD_VERSION


def test_code_only_record_has_no_dump(site):
    result = _rollback(site, *ROLLBACK, "--rollback-code-only")
    assert result.returncode == 0, _out(result)
    rollback = _records(site)[0]
    assert rollback["kind"] == BEFORE_ROLLBACK and rollback["backup_folder"] and rollback["dump_file"] is None


def test_nothing_saved_means_no_record(site):
    result = _rollback(site, *ROLLBACK, "--rollback-db-only", "--rollback-no-safety-dump")
    assert result.returncode == 0, _out(result)
    assert len(_records(site)) == 1
    assert "Undo this rollback" not in _out(result)


def test_dry_run_writes_no_record(site):
    result = _rollback(site, *ROLLBACK, "--dry-run")
    assert result.returncode == 0, _out(result)
    assert len(_records(site)) == 1


def test_failed_rollback_is_recorded_as_failed(site):
    result = _rollback(site, *ROLLBACK, FAKE_IMPORT_RC=1)
    assert result.returncode == 1
    rollback = _records(site)[0]
    assert rollback["kind"] == BEFORE_ROLLBACK and rollback["succeeded"] is False


# --- keep_backups --------------------------------------------------------------------

def test_keep_backups_prunes_rollback_leftovers(site):
    site.write_config(allow_rollback="True", keep_backups="1", dump_late_tables="logstore_standard_log")
    assert _rollback(site, *ROLLBACK).returncode == 0
    first = _records(site)[0]
    assert len(_safety(site)) == 2  # the safety dump and its .late.sql
    result = _rollback(site, *ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert len(_asides(site)) == 1 and len(_safety(site)) == 2
    assert first["timestamp"] not in _asides(site)[0]
    kinds = [r.get("kind") for r in _records(site)]
    assert kinds == [BEFORE_ROLLBACK, None]  # the older rollback's record went with its files
    assert not os.path.exists(first["record_path"])
    # The update's own backup and dump are untouched.
    update = _records(site)[1]
    assert os.path.isdir(update["backup_folder"]) and os.path.isfile(update["dump_file"])
    assert "replaced code folder(s) and safety dump(s) of rollbacks" in out


def test_failed_rollback_prunes_nothing(site):
    site.write_config(allow_rollback="True", keep_backups="1")
    assert _rollback(site, *ROLLBACK).returncode == 0
    result = _rollback(site, *ROLLBACK, FAKE_IMPORT_RC=1)
    assert result.returncode == 1
    assert len(_safety(site)) == 2
    assert "Not removing old rollback backups because the rollback had errors." in _out(result)


def test_updates_leave_rollback_leftovers_alone(site):
    assert _rollback(site, *ROLLBACK).returncode == 0
    site.write_config(allow_rollback="True", keep_backups="1")
    time.sleep(1.1)
    result = site.run(*UPDATE)
    assert result.returncode == 0, _out(result)
    assert len(_asides(site)) == 1 and len(_safety(site)) == 1


def test_invalid_keep_backups_refuses_the_rollback(site):
    site.write_config(allow_rollback="True", keep_backups="many")
    result = _rollback(site, *ROLLBACK)
    assert result.returncode == 1
    assert "Invalid value for [settings] keep_backups" in _out(result)
    assert site.live_version() == NEW_VERSION
    assert site.calls("systemctl") == [] and site.calls("mariadb-dump") == []
