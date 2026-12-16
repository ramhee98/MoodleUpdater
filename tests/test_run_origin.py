"""Run records name the server (hostname) and site (wwwroot) they were made on;
the run list and the rollback summary point out runs made elsewhere."""
import datetime
import os
import socket

import pytest
from helpers import Site

from modules.rollback import BEFORE_ROLLBACK, describe_record
from modules.run_records import foreign_host, foreign_wwwroot, load_run_records, site_origin, update_run_record

UPDATE = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
          "--moodle-cli-upgrade", "--restart-webserver"]
ROLLBACK = ["--rollback", "--non-interactive", "--rollback-run", "latest"]
LIVE_CONFIG = ("<?php\n$CFG->dbname = 'moodle';\n$CFG->dbuser = 'moodleuser';\n$CFG->dbpass = 's3cret';\n"
               "$CFG->prefix = 'mdl_';\n$CFG->wwwroot = 'https://test.example.org/';\n"
               "$CFG->dataroot = '/var/moodledata';\n")
HERE = {"host": "moodle-new", "wwwroot": "https://test.example.org"}
NOW = datetime.datetime(2026, 12, 4, 15, 0)
BASE = "2026-12-03 14:02  4.5.3 -> 5.2+  partial backup + dump  (1 day ago)"


def _out(result):
    return result.stdout + result.stderr


def _record(**fields):
    return {"timestamp": "2026-12-03-14-02-00", "release_before": "4.5.3", "release_after": "5.2+",
            "backup_folder": "/b", "backup_type": "partial", "dump_file": "/d", "succeeded": True, **fields}


# --- describing a run ----------------------------------------------------------------

@pytest.mark.parametrize("fields, suffix", [
    ({}, ""),  # written before hosts were recorded
    ({"host": "moodle-new", "wwwroot": "https://test.example.org"}, ""),
    ({"host": "MOODLE-NEW", "wwwroot": "https://test.example.org/"}, ""),  # case and trailing slash
    ({"host": "moodle-old", "wwwroot": "https://test.example.org"}, "  [from moodle-old]"),
    ({"host": "moodle-new", "wwwroot": "https://prod.example.org"}, "  [from https://prod.example.org]"),
    ({"host": "moodle-old", "wwwroot": "https://prod.example.org/"},
     "  [from moodle-old, https://prod.example.org]"),
    ({"host": "evil\x1b[2J\nhost", "wwwroot": None}, "  [from evil [2J host]"),
    ({"host": 42, "wwwroot": ""}, ""),  # malformed values are ignored
])
def test_describe_record_names_another_origin(fields, suffix):
    assert describe_record(_record(**fields), now=NOW, here=HERE) == BASE + suffix


def test_describe_record_without_here_or_unknown_here_says_nothing():
    record = _record(host="moodle-old", wwwroot="https://prod.example.org")
    assert describe_record(record, now=NOW) == BASE
    assert describe_record(record, now=NOW, here={"host": None, "wwwroot": None}) == BASE


def test_origin_comes_before_pin_and_note():
    record = _record(host="moodle-old", pinned=True, note="copied over")
    assert describe_record(record, now=NOW, here=HERE) == BASE + '  [from moodle-old]  [pinned]  "copied over"'


def test_foreign_helpers():
    assert foreign_host({"host": "a"}, {"host": "b"}) == "a"
    assert foreign_host({"host": "a"}, None) is None
    assert foreign_wwwroot({"wwwroot": "https://x/"}, {"wwwroot": "https://y"}) == "https://x"
    assert foreign_wwwroot({}, {"wwwroot": "https://y"}) is None


def test_site_origin(tmp_path):
    config = tmp_path / "config.php"
    config.write_text(LIVE_CONFIG)
    assert site_origin(str(config)) == {"host": socket.gethostname(), "wwwroot": "https://test.example.org"}
    assert site_origin(str(tmp_path / "missing.php")) == {"host": socket.gethostname(), "wwwroot": None}


# --- end to end ----------------------------------------------------------------------

@pytest.fixture
def site(tmp_path):
    """An updated site whose live config.php names its wwwroot."""
    site = Site(tmp_path)
    with open(os.path.join(site.live, "config.php"), "w") as f:
        f.write(LIVE_CONFIG)
    result = site.run(*UPDATE)
    assert result.returncode == 0, _out(result)
    site.write_config(allow_rollback="True")
    return site


def test_update_records_its_origin_and_lists_it_only_when_foreign(site):
    (record,) = load_run_records(site.backups, "moodle")
    assert record["host"] == socket.gethostname() and record["wwwroot"] == "https://test.example.org"
    listing = site.run("--list-runs")
    assert listing.returncode == 0, _out(listing)
    assert "[from " not in listing.stdout

    assert update_run_record(record["record_path"], host="moodle-old", wwwroot="https://prod.example.org")
    listing = site.run("--list-runs")
    assert listing.returncode == 0, _out(listing)
    assert "[from moodle-old, https://prod.example.org]" in listing.stdout


def test_rollback_of_another_sites_run_warns_even_for_the_database_only(site):
    (record,) = load_run_records(site.backups, "moodle")
    assert update_run_record(record["record_path"], wwwroot="https://prod.example.org")
    result = site.run(*ROLLBACK, "--rollback-db-only")
    out = _out(result)
    assert result.returncode == 0, out
    assert "[from https://prod.example.org]" in out
    assert "comes from another site (https://prod.example.org)" in out
    before = next(r for r in load_run_records(site.backups, "moodle") if r.get("kind") == BEFORE_ROLLBACK)
    assert before["host"] == socket.gethostname() and before["wwwroot"] == "https://test.example.org"


def test_rollback_of_this_sites_run_does_not_warn(site):
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert "[from " not in out and "another site" not in out
