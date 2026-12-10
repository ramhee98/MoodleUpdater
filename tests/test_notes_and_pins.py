"""Notes (why a backup was made) and pins (keep_backups leaves it alone)."""
import datetime
import json
import os
import time

import pytest
from helpers import NEW_VERSION, Site

from modules.cli import parse_args
from modules.moodle_backup import MoodleBackupManager
from modules.rollback import describe_record
from modules.run_records import (
    NOTE_MAX, clean_note, load_run_records, pinned_paths, update_run_record, write_run_record,
)

UPDATE = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
          "--moodle-cli-upgrade", "--restart-webserver"]


def _out(result):
    return result.stdout + result.stderr


# --- notes ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("before the upgrade to 5.0", "before the upgrade to 5.0"),
    ("  two\nlines\tand   spaces ", "two lines and spaces"),
    ("\x1b[31mred\x1b[0m alert\x07", "[31mred [0m alert"),
    ("zero​width", "zero width"),
    ("", None), ("   \n ", None), (None, None),
])
def test_clean_note(text, expected):
    assert clean_note(text) == expected


def test_clean_note_cuts_long_notes():
    assert clean_note("x" * 300) == "x" * NOTE_MAX


def test_describe_record_with_pin_and_note():
    record = {"timestamp": "2026-12-09-14-00-00", "release_before": "4.5.3", "release_after": "5.2+",
              "backup_folder": "/b", "backup_type": "partial", "dump_file": "/d", "succeeded": True,
              "pinned": True, "note": "before\x1b[2J the upgrade"}
    line = describe_record(record, now=datetime.datetime(2026, 12, 9, 16, 0))
    assert line == ('2026-12-09 14:00  4.5.3 -> 5.2+  partial backup + dump  (2 h ago)  [pinned]  '
                    '"before [2J the upgrade"')


# --- changing a record ---------------------------------------------------------------

def test_update_run_record(tmp_path):
    path = write_run_record(str(tmp_path), "moodle", "2026-01-01-00-00-00", succeeded=True, note="old")
    assert update_run_record(path, pinned=True, note=None)
    with open(path) as f:
        data = json.load(f)
    assert data["pinned"] is True and "note" not in data and data["succeeded"] is True
    assert "record_path" not in data
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert [n for n in os.listdir(tmp_path) if n.endswith(".tmp")] == []


def test_update_run_record_refuses_a_symlink(tmp_path, caplog):
    target = tmp_path / "elsewhere.json"
    target.write_text('{"timestamp": "x"}')
    link = tmp_path / "moodle_run_2026-01-01-00-00-00.json"
    link.symlink_to(target)
    assert not update_run_record(str(link), pinned=True)
    assert target.read_text() == '{"timestamp": "x"}'
    assert "is not a regular file" in caplog.text


def test_pinned_paths(tmp_path):
    records = [{"pinned": True, "backup_folder": str(tmp_path / "b"), "dump_file": str(tmp_path / "d.sql")},
               {"backup_folder": str(tmp_path / "c")}]
    assert pinned_paths(records) == {str(tmp_path / "b"), str(tmp_path / "d.sql")}


# --- keep_backups and pins -----------------------------------------------------------

def _seed(tmp_path, pinned):
    backups, dumps = tmp_path / "backups", tmp_path / "dumps"
    backups.mkdir()
    dumps.mkdir()
    for ts in ("2020-01-01-00-00-00", "2021-01-01-00-00-00", "2022-01-01-00-00-00"):
        (backups / f"moodle_bak_partial_{ts}").mkdir()
        (backups / f"moodle_bak_partial_{ts}" / "config.php").write_text("x")
        (dumps / f"moodle_{ts}.sql").write_text("-- dump")
        write_run_record(str(backups), "moodle", ts, backup_folder=str(backups / f"moodle_bak_partial_{ts}"),
                         dump_file=str(dumps / f"moodle_{ts}.sql"), pinned=ts == pinned)
    return backups, dumps


def test_pinned_backups_are_neither_removed_nor_counted(tmp_path, caplog):
    backups, dumps = _seed(tmp_path, pinned="2020-01-01-00-00-00")
    manager = MoodleBackupManager(str(tmp_path / "www"), "moodle", str(backups))
    manager.backup_folder = str(backups / "moodle_bak_partial_2022-01-01-00-00-00")
    manager.dump_file = str(dumps / "moodle_2022-01-01-00-00-00.sql")
    caplog.set_level("INFO")
    manager.prune_old_backups(1, dbname="moodle")
    assert sorted(n for n in os.listdir(backups) if "_bak_" in n) == [
        "moodle_bak_partial_2020-01-01-00-00-00", "moodle_bak_partial_2022-01-01-00-00-00"]
    assert sorted(os.listdir(dumps)) == ["moodle_2020-01-01-00-00-00.sql", "moodle_2022-01-01-00-00-00.sql"]
    assert [r["timestamp"] for r in load_run_records(str(backups), "moodle")] == [
        "2022-01-01-00-00-00", "2020-01-01-00-00-00"]
    assert "2 pinned backup(s) kept" in caplog.text


# --- end to end ----------------------------------------------------------------------

def test_note_and_pin_are_stored_and_listed(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE, "--note", "before the\nupgrade", "--pin")
    out = _out(result)
    assert result.returncode == 0, out
    (record,) = load_run_records(site.backups, "moodle")
    assert record["note"] == "before the upgrade" and record["pinned"] is True
    assert 'Note: "before the upgrade"' in out and 'Note of this run: "before the upgrade"' in out
    listing = site.run("--list-runs")
    assert listing.returncode == 0, _out(listing)
    assert '[pinned]  "before the upgrade"' in listing.stdout
    assert f"{record['timestamp']}: " in listing.stdout and "GB backup + " in listing.stdout
    assert site.live_version() == NEW_VERSION


def test_non_interactive_never_asks_for_a_note(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE)
    assert result.returncode == 0, _out(result)
    assert "Note for this backup" not in _out(result)
    (record,) = load_run_records(site.backups, "moodle")
    assert record["note"] is None and record["pinned"] is False


INTERACTIVE = [s for s in UPDATE if s != "--non-interactive"] + ["--enable-maintenance-mode"]
# self-update n, directory y, verbose n, full backup n, restart database n, skip tables (none),
# checkout y, copy config.php y, sync submodules y, restore plugins n, force continue n, NOTE, confirm y.
ANSWERS = "n\ny\nn\nn\nn\n\ny\ny\ny\nn\nn\n{note}\ny\n"


def test_interactive_note_is_asked_and_stored(tmp_path):
    site = Site(tmp_path)
    result = site.run(*INTERACTIVE, input=ANSWERS.format(note="before plugin cleanup"))
    assert result.returncode == 0, _out(result)
    assert "Note for this backup (optional, Enter to skip):" in result.stdout
    (record,) = load_run_records(site.backups, "moodle")
    assert record["note"] == "before plugin cleanup"


def test_note_without_backup_or_dump_is_ignored(tmp_path):
    site = Site(tmp_path)
    result = site.run("--non-interactive", "--git-clone", "--moodle-cli-upgrade", "--note", "x", "--pin")
    assert "--note and --pin are kept with a backup or dump" in _out(result)


def test_pinned_run_survives_keep_backups(tmp_path):
    site = Site(tmp_path)
    assert site.run(*UPDATE, "--pin").returncode == 0
    (pinned,) = load_run_records(site.backups, "moodle")
    site.write_config(keep_backups="1")
    for _ in range(2):
        time.sleep(1.1)  # backup names have one-second resolution
        result = site.run(*UPDATE)
        assert result.returncode == 0, _out(result)
    records = load_run_records(site.backups, "moodle")
    assert [r["timestamp"] for r in records] == [records[0]["timestamp"], pinned["timestamp"]]
    assert os.path.isdir(pinned["backup_folder"]) and os.path.isfile(pinned["dump_file"])
    assert "pinned backup(s) kept" in _out(result)


def test_pin_unpin_and_note_an_existing_run(tmp_path):
    site = Site(tmp_path)
    assert site.run(*UPDATE).returncode == 0
    (record,) = load_run_records(site.backups, "moodle")
    ts = record["timestamp"]
    result = site.run("--pin-run", ts, "--note", "keep: last 4.5 state")
    assert result.returncode == 0, _out(result)
    assert '[pinned]  "keep: last 4.5 state"' in _out(result)
    (record,) = load_run_records(site.backups, "moodle")
    assert record["pinned"] is True and record["note"] == "keep: last 4.5 state"
    assert site.run("--unpin-run", ts).returncode == 0
    (record,) = load_run_records(site.backups, "moodle")
    assert "pinned" not in record and record["note"] == "keep: last 4.5 state"
    assert site.run("--note-run", ts, "--note", "").returncode == 0
    (record,) = load_run_records(site.backups, "moodle")
    assert "note" not in record
    assert "Pull MoodleUpdater" not in _out(result)  # changing a run never self-updates


def test_unknown_run_is_refused(tmp_path):
    site = Site(tmp_path)
    assert site.run(*UPDATE).returncode == 0
    result = site.run("--pin-run", "2020-01-01-00-00-00")
    assert result.returncode == 1
    assert "No run '2020-01-01-00-00-00' found. Available:" in _out(result)


def test_list_runs_without_runs(tmp_path):
    site = Site(tmp_path)
    result = site.run("--list-runs")
    assert result.returncode == 0, _out(result)
    assert "No runs of" in result.stdout


def test_rollback_records_note_and_pin(tmp_path):
    site = Site(tmp_path)
    assert site.run(*UPDATE).returncode == 0
    site.write_config(allow_rollback="True")
    time.sleep(1.1)  # record timestamps have one-second resolution
    result = site.run("--rollback", "--non-interactive", "--rollback-run", "latest",
                      "--note", "broken quiz after upgrade", "--pin")
    out = _out(result)
    assert result.returncode == 0, out
    assert 'record what it replaces with the note "broken quiz after upgrade", pinned' in out
    rollback = load_run_records(site.backups, "moodle")[0]
    assert rollback["note"] == "broken quiz after upgrade" and rollback["pinned"] is True


@pytest.mark.parametrize("argv, message", [
    (["--list-runs", "--pin-run", "x"], "exclude each other"),
    (["--list-runs", "--rollback"], "cannot be combined with --rollback"),
    (["--pin-run", "x", "--db-dump"], "cannot be combined with --db-dump"),
    (["--pin-run", "x", "--pin"], "cannot be combined with --pin"),
    (["--list-runs", "--note", "x"], "--list-runs does not take --note"),
    (["--note-run", "x"], "--note-run needs --note"),
])
def test_run_command_options(argv, message, capsys):
    with pytest.raises(SystemExit):
        parse_args(argv)
    assert message in capsys.readouterr().err
