"""Full backups: configurable excludes, moodledata outside path, backups without files."""
import os

import pytest
from helpers import Site

from modules.moodle_backup import DEFAULT_DATA_EXCLUDES, MoodleBackupManager, parse_backup_excludes, tree_size
from modules.run_records import load_run_records


def _out(result):
    return result.stdout + result.stderr


# --- the settings --------------------------------------------------------------------

def test_parse_backup_excludes():
    assert parse_backup_excludes("") == []
    assert parse_backup_excludes(" cache, temp/ ,moodle/.git, lang/*_local,") == [
        "cache", "temp", "moodle/.git", "lang/*_local"]


@pytest.mark.parametrize("value", ["/etc", "../secret", "a/../b", "./cache", "a//b"])
def test_parse_backup_excludes_rejects_what_could_reach_further(value):
    with pytest.raises(ValueError):
        parse_backup_excludes(value)


# --- what rsync copies ---------------------------------------------------------------

def _write(path, size=10):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)


def _moodledata(root):
    for name in ("filedir/ab/cd/file", "lang/de_local/x.php", "muc/config.php", "cache/c", "localcache/c",
                 "sessions/s", "temp/t", "trashdir/t", "lock/l", "antivirus_quarantine/q"):
        _write(os.path.join(root, name), 100)


def _site(tmp_path, data_inside=True):
    www = tmp_path / "www"
    _write(str(www / "moodle" / "index.php"))
    _write(str(www / "moodle" / ".git" / "HEAD"))
    data = www / "moodledata" if data_inside else tmp_path / "srv" / "moodledata"
    _moodledata(str(data))
    (tmp_path / "backups").mkdir()
    manager = MoodleBackupManager(str(www), "moodle", str(tmp_path / "backups"))
    return manager, str(data)


def _contents(folder):
    found = set()
    for root, _, files in os.walk(folder):
        for name in files:
            found.add(os.path.relpath(os.path.join(root, name), folder))
    return found


KEPT = {"moodle/index.php", "moodle/.git/HEAD", "moodledata/filedir/ab/cd/file",
        "moodledata/lang/de_local/x.php", "moodledata/muc/config.php"}


def test_defaults_leave_out_what_a_restore_does_not_need(tmp_path):
    manager, _ = _site(tmp_path)
    assert manager.dir_backup(full_backup=True)
    assert _contents(manager.backup_folder) == KEPT
    assert manager.data_source is None  # inside path: one copy


def test_dataroot_with_another_name_inside_path(tmp_path):
    manager, _ = _site(tmp_path)
    os.rename(tmp_path / "www" / "moodledata", tmp_path / "www" / "data")
    manager.configure_full_backup(str(tmp_path / "www" / "data"), [], DEFAULT_DATA_EXCLUDES)
    assert manager.dir_backup(full_backup=True)
    assert _contents(manager.backup_folder) == {k.replace("moodledata/", "data/") for k in KEPT}


def test_dataroot_outside_path_is_copied_too(tmp_path):
    manager, data = _site(tmp_path, data_inside=False)
    manager.configure_full_backup(data, [], DEFAULT_DATA_EXCLUDES)
    assert manager.dir_backup(full_backup=True)
    assert _contents(manager.backup_folder) == KEPT
    assert manager.data_source == os.path.realpath(data)
    assert os.stat(manager.backup_folder).st_mode & 0o777 == 0o700


def test_without_files_and_path_excludes(tmp_path):
    manager, data = _site(tmp_path, data_inside=False)
    manager.configure_full_backup(data, ["moodle/.git"], DEFAULT_DATA_EXCLUDES, without_files=True)
    assert manager.dir_backup(full_backup=True)
    assert _contents(manager.backup_folder) == KEPT - {"moodle/.git/HEAD", "moodledata/filedir/ab/cd/file"}


def test_empty_data_excludes_copy_everything(tmp_path):
    manager, data = _site(tmp_path)
    manager.configure_full_backup(data, [], [])
    assert manager.dir_backup(full_backup=True)
    assert "moodledata/cache/c" in _contents(manager.backup_folder)


def test_moodledata_folder_in_path_and_dataroot_elsewhere_do_not_mix(tmp_path):
    manager, data = _site(tmp_path, data_inside=False)
    _write(str(tmp_path / "www" / "moodledata" / "old.txt"))  # a stale folder of the same name
    manager.configure_full_backup(data, [], DEFAULT_DATA_EXCLUDES)
    assert manager.dir_backup(full_backup=True)
    found = _contents(manager.backup_folder)
    assert "moodledata/old.txt" in found
    assert "moodledata-dataroot/filedir/ab/cd/file" in found


def test_missing_dataroot_fails_before_copying(tmp_path):
    manager, _ = _site(tmp_path)
    manager.configure_full_backup(str(tmp_path / "nowhere"), [], DEFAULT_DATA_EXCLUDES)
    assert not manager.dir_backup(full_backup=True)
    assert os.listdir(tmp_path / "backups") == []


@pytest.mark.parametrize("inside, without_files", [(True, False), (False, False), (False, True)])
def test_estimate_matches_what_is_copied(tmp_path, inside, without_files):
    manager, data = _site(tmp_path, data_inside=inside)
    manager.configure_full_backup(data, ["moodle/.git"], DEFAULT_DATA_EXCLUDES, without_files=without_files)
    estimate = manager.estimate_backup_size(full_backup=True)
    assert manager.dir_backup(full_backup=True)
    assert estimate == tree_size(manager.backup_folder)


# --- end to end ----------------------------------------------------------------------

FULL = ["--non-interactive", "--directory-backup", "--full-backup"]


def _with_dataroot(site, tmp_path):
    data = tmp_path / "srv" / "moodledata"
    _moodledata(str(data))
    with open(os.path.join(site.live, "config.php"), "a") as f:
        f.write(f"$CFG->dataroot = '{data}';\n")
    return str(data)


def test_e2e_full_backup_without_files(tmp_path):
    site = Site(tmp_path)
    data = _with_dataroot(site, tmp_path)
    result = site.run(*FULL, "--full-backup-without-files")
    out = _out(result)
    assert result.returncode == 0, out
    assert "leaves out the uploaded files" in out
    (record,) = load_run_records(site.backups, "moodle")
    assert record["without_files"] is True and record["data_source"] == os.path.realpath(data)
    found = _contents(record["backup_folder"])
    assert "moodledata/muc/config.php" in found and not any(f.startswith("moodledata/filedir") for f in found)
    listing = site.run("--list-runs")
    assert "full backup without files" in listing.stdout


def test_e2e_full_backup_with_files_is_marked_complete(tmp_path):
    site = Site(tmp_path)
    _with_dataroot(site, tmp_path)
    assert site.run(*FULL).returncode == 0
    (record,) = load_run_records(site.backups, "moodle")
    assert record["without_files"] is None
    assert "moodledata/filedir/ab/cd/file" in _contents(record["backup_folder"])


def test_without_files_needs_a_full_backup(tmp_path):
    site = Site(tmp_path)
    result = site.run("--non-interactive", "--directory-backup", "--full-backup-without-files")
    assert result.returncode == 1
    assert "--full-backup-without-files needs --full-backup. Nothing was changed." in _out(result)
    assert site.backup_dirs() == []


def test_invalid_exclude_setting_changes_nothing(tmp_path):
    site = Site(tmp_path)
    site.write_config(full_backup_exclude_data="cache, ../../etc")
    result = site.run(*FULL)
    assert result.returncode == 1
    assert "full_backup_exclude_data: '../../etc' has an empty, '.' or '..' part. Nothing was changed." in _out(result)
    assert site.backup_dirs() == []


def test_interactive_question_follows_the_full_backup(tmp_path):
    site = Site(tmp_path)
    _with_dataroot(site, tmp_path)
    # self-update n, DB dump n, git clone n, upgrade n, directory y, restart webserver n,
    # verbose n, FULL y, WITHOUT FILES y, note (empty), confirm y
    result = site.run("--directory-backup", input="n\nn\nn\nn\ny\nn\nn\ny\ny\n\ny\n")
    assert result.returncode == 0, _out(result)
    assert "Leave out the uploaded files (moodledata/filedir)?" in result.stdout
    (record,) = load_run_records(site.backups, "moodle")
    assert record["without_files"] is True


# --- filedir in full_backup_exclude_data sets the default ----------------------------

WITH_FILEDIR = "cache, localcache, sessions, temp, trashdir, lock, antivirus_quarantine, filedir/"


@pytest.mark.parametrize("setting, answer, without", [
    (WITH_FILEDIR, "", True),       # Enter takes the default from the setting: yes
    (WITH_FILEDIR, "n", False),     # the answer wins over the setting
    (None, "", False),              # default no without filedir in the setting
])
def test_filedir_in_the_setting_is_the_default_answer(tmp_path, setting, answer, without):
    site = Site(tmp_path)
    _with_dataroot(site, tmp_path)
    if setting is not None:
        site.write_config(full_backup_exclude_data=setting)
    # self-update n, DB dump n, git clone n, upgrade n, directory y, restart webserver n,
    # verbose n, FULL y, WITHOUT FILES <answer>, note (empty), confirm y
    result = site.run("--directory-backup", input=f"n\nn\nn\nn\ny\nn\nn\ny\n{answer}\n\ny\n")
    assert result.returncode == 0, _out(result)
    default = "Default=y" if setting else "Default=n"
    assert f"A restore from this backup then has no files. Yes(y)/No(n)/Cancel(c) {default}" in result.stdout
    (record,) = load_run_records(site.backups, "moodle")
    assert record["without_files"] is (True if without else None)
    has_files = "moodledata/filedir/ab/cd/file" in _contents(record["backup_folder"])
    assert has_files is not without


def test_filedir_in_the_setting_leaves_files_out_non_interactive(tmp_path):
    site = Site(tmp_path)
    _with_dataroot(site, tmp_path)
    site.write_config(full_backup_exclude_data=WITH_FILEDIR)
    assert site.run(*FULL).returncode == 0
    (record,) = load_run_records(site.backups, "moodle")
    assert record["without_files"] is True
    assert not any(f.startswith("moodledata/filedir") for f in _contents(record["backup_folder"]))
