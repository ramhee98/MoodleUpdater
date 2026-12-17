"""--list-runs ends with what the listed runs take up and the free space where
backups and dumps are written."""
import os
import shutil

from helpers import Site

from moodle_updater import _file_sizes, _sizes, _usage_summary
from modules.run_records import load_run_records

UPDATE = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
          "--moodle-cli-upgrade", "--restart-webserver"]
GB = 1024 ** 3


def _out(result):
    return result.stdout + result.stderr


def _free(path):
    return f"{shutil.disk_usage(path).free / GB:.1f} GB"


def test_file_sizes_and_their_text(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "a").write_bytes(b"x" * 100)
    dump = tmp_path / "dump.sql"
    dump.write_bytes(b"x" * 50)
    record = {"backup_folder": str(backup), "dump_file": str(dump), "late_dump_file": str(tmp_path / "gone")}
    sizes = _file_sizes(record)
    assert sizes == [("backup", str(backup), 100), ("dump", str(dump), 50), ("late dump", str(tmp_path / "gone"), None)]
    assert _sizes(sizes) == "0.0 GB backup + 0.0 GB dump + late dump removed"
    assert _sizes(_file_sizes({})) == "no files"


def test_summary_adds_up_once_per_file_and_names_the_pinned_part(tmp_path):
    listed = [
        ({"pinned": True}, [("backup", "/b1", 3 * GB), ("dump", "/d1", 1 * GB), ("late dump", "/l1", 1 * GB)]),
        ({}, [("backup", "/b2", 2 * GB), ("dump", "/d2", None)]),
        ({}, [("dump", "/d1", 1 * GB)]),  # the same file named by another record
    ]
    (total, free) = _usage_summary(listed, (("backups", str(tmp_path)),))
    assert total == "Total: 7.0 GB in 3 run(s): 5.0 GB backups, 2.0 GB dumps; 5.0 GB of it pinned"
    assert free == f"Free: {_free(tmp_path)} on {tmp_path} (backups)"


def test_summary_without_pins_or_reachable_locations(tmp_path):
    lines = _usage_summary([({}, [("dump", "/d", GB)])], (("backups", str(tmp_path / "missing")),))
    assert lines == ["Total: 1.0 GB in 1 run(s): 0.0 GB backups, 1.0 GB dumps"]


def test_summary_names_a_shared_file_system_once(tmp_path):
    (tmp_path / "b").mkdir()
    (tmp_path / "d").mkdir()
    _, free = _usage_summary([], (("backups", f"{tmp_path}/b/"), ("dumps", f"{tmp_path}/d")))
    assert free == f"Free: {_free(tmp_path)} on {tmp_path}/b (backups and dumps)"


def test_list_runs_shows_the_total_and_free_space(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE)
    assert result.returncode == 0, _out(result)
    (record,) = load_run_records(site.backups, "moodle")
    expected = sum(size for _, _, size in _file_sizes(record))
    listing = site.run("--list-runs")
    assert listing.returncode == 0, _out(listing)
    assert f"Total: {expected / GB:.1f} GB in 1 run(s): " in listing.stdout
    assert "Free: " in listing.stdout and os.path.basename(site.backups.rstrip("/")) in listing.stdout
