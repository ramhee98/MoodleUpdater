"""keep_backups: old directory backups and DB dumps are pruned after a good run."""
import configparser
import os

import pytest
from helpers import Site

from modules.moodle_backup import MoodleBackupManager
from moodle_updater import read_keep_backups


def _backups(tmp_path, names, dumps=()):
    backups = tmp_path / "backups"
    backups.mkdir()
    for name in names:
        (backups / name).mkdir()
        (backups / name / "config.php").write_text("x")
    dump_dir = tmp_path / "dumps"
    dump_dir.mkdir()
    for name in dumps:
        (dump_dir / name).write_text("-- dump")
    return backups, dump_dir


def _manager(tmp_path, backups, dry_run=False):
    return MoodleBackupManager(str(tmp_path / "www"), "moodle", str(backups), dry_run=dry_run)


def test_keeps_newest_backups_of_this_runs_type_only(tmp_path):
    backups, _ = _backups(tmp_path, [
        "moodle_bak_partial_2026-01-01-00-00-00",
        "moodle_bak_partial_2026-02-01-00-00-00",
        "moodle_bak_partial_2026-03-01-00-00-00",
        "moodle_bak_full_2025-01-01-00-00-00",           # other type: untouched
        "moodle_bak_inprogress_2025-01-01-00-00-00",     # crashed run: untouched
        "other_bak_partial_2025-01-01-00-00-00",         # other instance: untouched
        "moodle_bak_partial_notatimestamp",
    ])
    manager = _manager(tmp_path, backups)
    manager.backup_folder = str(backups / "moodle_bak_partial_2026-03-01-00-00-00")
    removed = manager.prune_old_backups(2)
    assert [os.path.basename(p) for p in removed] == ["moodle_bak_partial_2026-01-01-00-00-00"]
    assert sorted(os.listdir(backups)) == [
        "moodle_bak_full_2025-01-01-00-00-00",
        "moodle_bak_inprogress_2025-01-01-00-00-00",
        "moodle_bak_partial_2026-02-01-00-00-00",
        "moodle_bak_partial_2026-03-01-00-00-00",
        "moodle_bak_partial_notatimestamp",
        "other_bak_partial_2025-01-01-00-00-00",
    ]


def test_prunes_dumps_of_this_database_only(tmp_path):
    backups, dumps = _backups(tmp_path, [], dumps=[
        "moodle_2026-01-01-00-00-00.sql",
        "moodle_2026-01-01-00-00-00-1.sql",
        "moodle_2026-02-01-00-00-00.sql",
        "moodle2_2020-01-01-00-00-00.sql",
        ".moodle_2026-03-01-00-00-00.partial.sql",
        "moodle_2020-01-01-00-00-00.sql.gz",
    ])
    manager = _manager(tmp_path, backups)
    manager.dump_file = str(dumps / "moodle_2026-02-01-00-00-00.sql")
    manager.prune_old_backups(2, dbname="moodle")
    assert sorted(os.listdir(dumps)) == [
        ".moodle_2026-03-01-00-00-00.partial.sql",
        "moodle2_2020-01-01-00-00-00.sql",
        "moodle_2020-01-01-00-00-00.sql.gz",
        "moodle_2026-01-01-00-00-00-1.sql",
        "moodle_2026-02-01-00-00-00.sql",
    ]


def test_only_kinds_made_in_this_run_are_pruned(tmp_path):
    backups, dumps = _backups(tmp_path, [f"moodle_bak_partial_2026-0{m}-01-00-00-00" for m in (1, 2, 3)],
                              dumps=[f"moodle_2026-0{m}-01-00-00-00.sql" for m in (1, 2, 3)])
    manager = _manager(tmp_path, backups)
    assert manager.prune_old_backups(1, dbname="moodle") == []
    assert len(os.listdir(backups)) == 3 and len(os.listdir(dumps)) == 3


def test_symlinks_are_never_removed(tmp_path):
    backups, _ = _backups(tmp_path, ["moodle_bak_partial_2026-03-01-00-00-00"])
    target = tmp_path / "precious"
    target.mkdir()
    (target / "data").write_text("keep me")
    os.symlink(target, backups / "moodle_bak_partial_2020-01-01-00-00-00")
    manager = _manager(tmp_path, backups)
    manager.backup_folder = str(backups / "moodle_bak_partial_2026-03-01-00-00-00")
    assert manager.prune_old_backups(1) == []
    assert (target / "data").read_text() == "keep me"


def test_dry_run_removes_nothing_and_counts_the_planned_backup(tmp_path):
    backups, _ = _backups(tmp_path, ["moodle_bak_partial_2026-01-01-00-00-00",
                                     "moodle_bak_partial_2026-02-01-00-00-00"])
    manager = _manager(tmp_path, backups, dry_run=True)
    manager.backup_folder = str(backups / "moodle_bak_partial_2026-03-01-00-00-00")  # never written
    removed = manager.prune_old_backups(2)
    assert [os.path.basename(p) for p in removed] == ["moodle_bak_partial_2026-01-01-00-00-00"]
    assert len(os.listdir(backups)) == 2


@pytest.mark.parametrize("value, expected", [("", 0), ("0", 0), ("3", 3), (" 2 ", 2)])
def test_read_keep_backups(value, expected):
    config = configparser.ConfigParser()
    config.read_dict({"settings": {"keep_backups": value}})
    assert read_keep_backups(config) == expected


@pytest.mark.parametrize("value", ["-1", "three", "1.5"])
def test_read_keep_backups_rejects_invalid(value):
    config = configparser.ConfigParser()
    config.read_dict({"settings": {"keep_backups": value}})
    with pytest.raises(SystemExit):
        read_keep_backups(config)


ALL_STEPS = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
             "--moodle-cli-upgrade", "--restart-webserver"]


def _seed_old_backups(site):
    os.makedirs(os.path.join(site.backups, "moodle_bak_partial_2020-01-01-00-00-00"))
    os.makedirs(site.dumps)
    with open(os.path.join(site.dumps, "moodle_2020-01-01-00-00-00.sql"), "w") as f:
        f.write("-- old dump")


def test_e2e_successful_run_keeps_only_the_newest(tmp_path):
    site = Site(tmp_path)
    site.write_config(keep_backups="1")
    _seed_old_backups(site)
    result = site.run(*ALL_STEPS)
    assert result.returncode == 0, result.stdout + result.stderr
    (backup,) = os.listdir(site.backups)
    assert backup != "moodle_bak_partial_2020-01-01-00-00-00"
    (dump,) = os.listdir(site.dumps)
    assert dump != "moodle_2020-01-01-00-00-00.sql"


def test_e2e_failed_run_deletes_nothing(tmp_path):
    site = Site(tmp_path)
    site.write_config(keep_backups="1")
    _seed_old_backups(site)
    result = site.run(*ALL_STEPS, FAKE_UPGRADE_RC=1)
    assert result.returncode == 1
    assert "moodle_bak_partial_2020-01-01-00-00-00" in os.listdir(site.backups)
    assert len(os.listdir(site.backups)) == 2
    assert "moodle_2020-01-01-00-00-00.sql" in os.listdir(site.dumps)
    assert "Not removing old backups" in result.stdout + result.stderr
