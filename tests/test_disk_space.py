"""Free disk space is checked before anything is changed."""
import logging
import os
from collections import namedtuple

from helpers import OLD_VERSION, Site

from modules.disk_space import check_disk_space
from modules.moodle_backup import MoodleBackupManager

Usage = namedtuple("Usage", "total used free")


def _free(amount):
    return lambda path: Usage(0, 0, amount)


def test_fits_with_margin(tmp_path):
    assert check_disk_space([("backup", str(tmp_path), 1000)], disk_usage=_free(1100)) is True


def test_does_not_fit_within_margin(tmp_path, caplog):
    with caplog.at_level(logging.ERROR):
        assert check_disk_space([("backup", str(tmp_path), 1000)], disk_usage=_free(1099)) is False
    assert "Not enough free disk space" in caplog.text


def test_needs_on_the_same_filesystem_add_up(tmp_path):
    needs = [("backup", str(tmp_path / "a"), 600), ("dump", str(tmp_path / "b" / "missing"), 600)]
    assert check_disk_space(needs, disk_usage=_free(1000)) is False
    assert check_disk_space(needs, disk_usage=_free(1400)) is True


def test_zero_or_unknown_sizes_need_nothing(tmp_path):
    assert check_disk_space([("backup", str(tmp_path), 0)], disk_usage=_free(0)) is True


def _write(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)


def test_full_backup_estimate_skips_what_rsync_excludes(tmp_path):
    www = tmp_path / "www"
    _write(str(www / "moodle" / "index.php"), 100)
    _write(str(www / "moodledata" / "filedir" / "f"), 1000)
    _write(str(www / "moodledata" / "cache" / "c"), 50000)       # excluded
    _write(str(www / "moodledata" / "localcache" / "c"), 50000)  # excluded
    # Backups and dumps kept inside the backup source are not copied again.
    _write(str(www / "moodle_bak_partial_2020-01-01-00-00-00" / "x"), 70000)
    _write(str(www / "db.sql"), 80000)
    _write(str(www / "notes.txt"), 10)
    # Nor is code a rollback replaced, or what a crashed run left next to the live code.
    _write(str(www / ".moodle_rolledback_2026-01-01-00-00-00" / "index.php"), 90000)
    _write(str(www / ".moodle_new_2026-01-01-00-00-00" / "index.php"), 90000)
    manager = MoodleBackupManager(str(www), "moodle", str(www), db_dump_path=str(www))
    assert manager.estimate_backup_size(full_backup=True) == 1110
    assert manager.estimate_backup_size(full_backup=False) == 100


ALL_STEPS = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
             "--moodle-cli-upgrade", "--restart-webserver"]


def test_e2e_low_disk_space_stops_before_anything_changes(tmp_path):
    site = Site(tmp_path)
    result = site.run(*ALL_STEPS, FAKE_DISK_FREE=1024)
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "Not enough free disk space" in out
    assert site.live_version() == OLD_VERSION
    assert not os.path.isdir(site.dumps) or os.listdir(site.dumps) == []
    assert os.listdir(site.backups) == []
    # The webserver was never touched.
    assert site.calls("systemctl") == []
    # The database size was queried for the estimate (fake: 100 MB).
    assert site.calls("mariadb")


def test_e2e_skip_flag_continues(tmp_path):
    site = Site(tmp_path)
    result = site.run(*ALL_STEPS, "--skip-disk-space-check", FAKE_DISK_FREE=1024)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--skip-disk-space-check is set" in result.stdout + result.stderr


def test_e2e_dry_run_only_warns(tmp_path):
    site = Site(tmp_path)
    result = site.run(*ALL_STEPS, "--dry-run", FAKE_DISK_FREE=1024)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "A real run would stop here" in result.stdout + result.stderr
