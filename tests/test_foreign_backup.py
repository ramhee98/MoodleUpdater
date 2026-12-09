"""--rollback with a backup from another server: live config.php, ownership,
another database name and the table prefix."""
import json
import os

import pytest
from helpers import NEW_VERSION, OLD_VERSION, Site

from modules.cli import parse_args
from modules.run_records import load_run_records

UPDATE = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
          "--moodle-cli-upgrade", "--restart-webserver"]
ROLLBACK = ["--rollback", "--non-interactive", "--rollback-run", "latest"]
LIVE_CONFIG = ("<?php\n$CFG->dbname = 'moodle';\n$CFG->dbuser = 'moodleuser';\n$CFG->dbpass = 's3cret';\n"
               "$CFG->prefix = 'mdl_';\n$CFG->wwwroot = 'https://test.example.org';\n"
               "$CFG->dataroot = '/var/moodledata';\n")
OTHER_CONFIG = LIVE_CONFIG.replace("test.example.org", "prod.example.org").replace("s3cret", "prodpass")


def _out(result):
    return result.stdout + result.stderr


@pytest.fixture
def site(tmp_path):
    """An updated site whose live config.php names wwwroot, dataroot and prefix."""
    site = Site(tmp_path)
    with open(os.path.join(site.live, "config.php"), "w") as f:
        f.write(LIVE_CONFIG)
    result = site.run(*UPDATE)
    assert result.returncode == 0, _out(result)
    site.write_config(allow_rollback="True")
    open(site.fake_log, "w").close()
    return site


def _record(site):
    (record,) = load_run_records(site.backups, "moodle")
    return record


def _backup_config(site, content):
    with open(os.path.join(_record(site)["backup_folder"], "config.php"), "w") as f:
        f.write(content)


def _rewrite_dump(site, old, new):
    path = _record(site)["dump_file"]
    with open(path) as f:
        text = f.read()
    with open(path, "w") as f:
        f.write(text.replace(old, new))


def _live_config(site):
    with open(os.path.join(site.live, "config.php")) as f:
        return f.read()


# --- config.php ----------------------------------------------------------------------

def test_live_config_is_kept_and_foreign_site_is_named(site):
    _backup_config(site, OTHER_CONFIG)
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert site.live_version() == OLD_VERSION
    assert _live_config(site) == LIVE_CONFIG
    assert "the backup's config.php differs from the live one: the live one is kept" in out
    assert "comes from another site (https://prod.example.org)" in out
    assert "/var/moodledata/filedir" in out and "admin/tool/replace/cli/replace.php" in out
    assert "The live config.php is kept." in out


def test_backup_config_on_request(site):
    _backup_config(site, OTHER_CONFIG)
    result = site.run(*ROLLBACK, "--rollback-backup-config")
    out = _out(result)
    assert result.returncode == 0, out
    assert _live_config(site) == OTHER_CONFIG
    assert "the backup's is restored (--rollback-backup-config)" in out


def test_same_site_says_nothing_about_config_or_other_sites(site):
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    assert "differs from the live one" not in out and "another site" not in out


def test_symlinked_backup_config_is_not_written_through(site, tmp_path):
    outside = tmp_path / "outside.php"
    outside.write_text("untouched")
    backup_config = os.path.join(_record(site)["backup_folder"], "config.php")
    os.remove(backup_config)
    os.symlink(outside, backup_config)
    result = site.run(*ROLLBACK)
    assert result.returncode == 0, _out(result)
    assert outside.read_text() == "untouched"
    assert _live_config(site) == LIVE_CONFIG
    assert not os.path.islink(os.path.join(site.live, "config.php"))


# --- ownership -----------------------------------------------------------------------

def test_restored_code_gets_the_configured_owner_before_the_swap(site):
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 0, out
    (chown,) = site.calls("chown")
    assert chown[1:3] == ["-R", f"{os.getuid()}:{os.getgid()}"]
    assert os.path.basename(chown[3]).startswith(".moodle_rollback_")
    assert f"owned by {os.getuid()}:{os.getgid()} (chown_user, chown_group)" in out


def test_failed_chown_leaves_the_live_code(site):
    result = site.run(*ROLLBACK, FAKE_CHOWN_FAIL=1)
    out = _out(result)
    assert result.returncode == 1
    assert "Setting the ownership of the restored code failed" in out
    assert site.live_version() == NEW_VERSION
    assert not [n for n in os.listdir(site.www) if n.startswith(".moodle_rollback_")]
    assert site.calls("mariadb-drop") == []


# --- another database name -----------------------------------------------------------

def _dump_of_prod(site):
    _rewrite_dump(site, "`moodle`", "`moodle_prod`")


def test_dump_of_another_database_is_refused_by_default(site):
    _dump_of_prod(site)
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 1
    assert "is a dump of database 'moodle_prod', but the configured database is 'moodle'" in out
    assert "--rollback-rename-db" in out
    assert site.live_version() == NEW_VERSION and site.calls("systemctl") == []


@pytest.mark.parametrize("jobs", ["1", "4"])
def test_rename_db_loads_into_the_configured_database(site, jobs):
    _dump_of_prod(site)
    site.write_config(allow_rollback="True", rollback_import_jobs=jobs)
    result = site.run(*ROLLBACK, "--rollback-rename-db")
    out = _out(result)
    assert result.returncode == 0, out
    assert "the dump is of database 'moodle_prod': it is loaded into 'moodle'" in out
    assert "comes from database 'moodle_prod'" in out
    with open(os.path.join(site.state, "import_use")) as f:
        used = f.read()
    assert "USE `moodle`;" in used and "moodle_prod" not in used
    assert all(call[1] == "moodle" for call in site.calls("mariadb-import"))


def test_rename_db_also_accepts_a_record_of_another_database(site):
    _dump_of_prod(site)
    record = _record(site)
    with open(record["record_path"]) as f:
        data = json.load(f)
    data["dbname"] = "moodle_prod"
    with open(record["record_path"], "w") as f:
        json.dump(data, f)
    refused = site.run(*ROLLBACK)
    assert refused.returncode == 1 and "--rollback-rename-db loads it into 'moodle'" in _out(refused)
    result = site.run(*ROLLBACK, "--rollback-rename-db")
    assert result.returncode == 0, _out(result)


# --- table prefix --------------------------------------------------------------------

def _with_table(site, name):
    _rewrite_dump(site, "-- tables:", f"--\n-- Table structure for table `{name}`\n--\n-- tables:")


def test_other_table_prefix_is_refused(site):
    _with_table(site, "x_config")
    result = site.run(*ROLLBACK)
    out = _out(result)
    assert result.returncode == 1
    assert "has the table `x_config`, which does not start with the table prefix 'mdl_'" in out
    assert site.live_version() == NEW_VERSION and site.calls("systemctl") == []


def test_matching_table_prefix_is_accepted(site):
    _with_table(site, "mdl_config")
    result = site.run(*ROLLBACK)
    assert result.returncode == 0, _out(result)
    assert "its table prefix is not checked" not in _out(result)


def test_dump_without_tables_skips_the_prefix_check(site):
    result = site.run(*ROLLBACK)
    assert result.returncode == 0, _out(result)
    assert "its table prefix is not checked" in _out(result)


# --- dry run and options -------------------------------------------------------------

def test_dry_run_names_config_and_ownership(site):
    _backup_config(site, OTHER_CONFIG)
    result = site.run(*ROLLBACK, "--dry-run")
    out = _out(result)
    assert result.returncode == 0, out
    assert "[Dry Run] Would put the live config.php into" in out
    assert "[Dry Run] Would set ownership of" in out
    assert site.calls("chown") == []
    assert site.live_version() == NEW_VERSION


@pytest.mark.parametrize("argv, message", [
    (["--rollback", "--rollback-db-only", "--rollback-backup-config"], "--rollback-backup-config needs a code restore"),
    (["--rollback", "--rollback-dump", "x.sql", "--rollback-backup-config"], "needs a code restore"),
    (["--rollback", "--rollback-code-only", "--rollback-rename-db"], "--rollback-rename-db needs a database restore"),
    (["--rollback", "--rollback-backup", "b", "--rollback-rename-db"], "needs a database restore"),
    (["--rollback-rename-db"], "only work together with --rollback"),
    (["--rollback-backup-config"], "only work together with --rollback"),
])
def test_options_need_what_they_act_on(argv, message, capsys):
    with pytest.raises(SystemExit):
        parse_args(argv)
    assert message in capsys.readouterr().err
