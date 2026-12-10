"""--dump-skip-tables and the skip prompt: leave the rows of some tables out of the dump."""
import os
import time

import pytest
from helpers import Site

from modules.cli import parse_args
from modules.late_tables import dump_late_tables, dump_skipped_tables, main_header, skip_header
from modules.run_records import load_run_records

UPDATE = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
          "--moodle-cli-upgrade", "--restart-webserver"]
LOG = "mdl_logstore_standard_log"


def _out(result):
    return result.stdout + result.stderr


# --- the dump header -----------------------------------------------------------------

def test_header_markers(tmp_path):
    both = tmp_path / "both.sql"
    both.write_text(main_header([LOG], "x.late.sql") + skip_header(["mdl_task_log", "mdl_sessions"]) + "-- dump\n")
    assert dump_late_tables(str(both)) == [LOG]
    assert dump_skipped_tables(str(both)) == ["mdl_task_log", "mdl_sessions"]
    skip_only = tmp_path / "skip.sql"
    skip_only.write_text(skip_header([LOG]) + "-- dump\n")
    assert dump_late_tables(str(skip_only)) == [] and dump_skipped_tables(str(skip_only)) == [LOG]
    plain = tmp_path / "plain.sql"
    plain.write_text("-- MariaDB dump\n-- MoodleUpdater skipped table data: not a header\n")
    assert dump_skipped_tables(str(plain)) == []


# --- command line --------------------------------------------------------------------

def test_skipped_rows_are_left_out(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE, "--dump-skip-tables", "logstore_standard_log")
    out = _out(result)
    assert result.returncode == 0, out
    (dump,) = site.calls("mariadb-dump")
    assert f"--ignore-table-data=moodle.{LOG}" in dump
    assert dump.index(f"--ignore-table-data=moodle.{LOG}") < dump.index("--databases")
    (record,) = load_run_records(site.backups, "moodle")
    assert record["skipped_tables"] == [LOG]
    assert dump_skipped_tables(record["dump_file"]) == [LOG]
    assert "are left out of the dump: a rollback to it leaves them empty" in out
    listing = site.run("--list-runs")
    assert "dump without the rows of 1 table(s)" in listing.stdout


def test_without_skip_the_record_has_none(tmp_path):
    site = Site(tmp_path)
    assert site.run(*UPDATE).returncode == 0
    (record,) = load_run_records(site.backups, "moodle")
    assert record["skipped_tables"] is None
    (dump,) = site.calls("mariadb-dump")
    assert not any(arg.startswith("--ignore-table-data") for arg in dump)


@pytest.mark.parametrize("value, env, message", [
    ("logstore`;drop", {}, "--dump-skip-tables: 'logstore`;drop' is not a table name"),
    ("nosuchtable", {"FAKE_LATE_MISSING": "mdl_nosuchtable"}, "mdl_nosuchtable not found in moodle"),
    ("logstore_standard_log", {"FAKE_DUMP_NO_IGNORE_TABLE_DATA": "1"}, "has no --ignore-table-data"),
])
def test_invalid_skip_changes_nothing(tmp_path, value, env, message):
    site = Site(tmp_path)
    result = site.run(*UPDATE, "--dump-skip-tables", value, **env)
    out = _out(result)
    assert result.returncode == 1
    assert message in out and "Nothing was changed." in out
    assert site.calls("mariadb-dump") == [] and site.calls("systemctl") == []


def test_skip_wins_over_late_tables(tmp_path):
    site = Site(tmp_path)
    site.write_config(dump_late_tables="logstore_standard_log")
    result = site.run(*UPDATE, "--dump-skip-tables", "logstore_standard_log")
    out = _out(result)
    assert result.returncode == 0, out
    assert "rows skipped, so dump_late_tables does not apply to it" in out
    assert site.calls("mariadb-dump-late") == []
    (record,) = load_run_records(site.backups, "moodle")
    assert not record.get("late_dump_file")
    assert dump_late_tables(record["dump_file"]) == []


def test_skip_without_dump_is_ignored(tmp_path):
    site = Site(tmp_path)
    result = site.run("--non-interactive", "--directory-backup", "--dump-skip-tables", "task_log")
    assert result.returncode == 0, _out(result)
    assert "--dump-skip-tables has no effect without a DB dump" in _out(result)


def test_option_belongs_to_updates(capsys):
    with pytest.raises(SystemExit):
        parse_args(["--rollback", "--dump-skip-tables", "task_log"])
    assert "--dump-skip-tables" in capsys.readouterr().err


# --- interactive ---------------------------------------------------------------------

INTERACTIVE = [s for s in UPDATE if s != "--non-interactive"] + ["--enable-maintenance-mode"]
# self-update n, directory y, verbose n, full backup n, restart database n, SKIP,
# checkout y, copy config.php y, sync submodules y, restore plugins n, force continue n, note, confirm y.
ANSWERS = "n\ny\nn\nn\nn\n{skip}\ny\ny\ny\nn\nn\n\ny\n"


def test_prompt_lists_the_largest_tables_and_skips_the_answer(tmp_path):
    site = Site(tmp_path)
    result = site.run(*INTERACTIVE, input=ANSWERS.format(skip="task_log"))
    assert result.returncode == 0, _out(result)
    assert "Largest tables in moodle:" in result.stdout
    assert "logstore_standard_log" in result.stdout and "65.2 GB" in result.stdout
    assert "156,000,000 rows" in result.stdout
    (record,) = load_run_records(site.backups, "moodle")
    assert record["skipped_tables"] == ["mdl_task_log"]


def test_prompt_asks_again_after_a_bad_answer(tmp_path):
    site = Site(tmp_path)
    answers = ANSWERS.format(skip="bad name\nnosuchtable\ntask_log")
    result = site.run(*INTERACTIVE, input=answers, FAKE_LATE_MISSING="mdl_nosuchtable")
    assert result.returncode == 0, _out(result)
    assert "'bad name' is not a table name" in result.stdout
    assert "mdl_nosuchtable not found in moodle. Try again." in result.stdout
    (record,) = load_run_records(site.backups, "moodle")
    assert record["skipped_tables"] == ["mdl_task_log"]


def test_empty_option_skips_nothing_and_does_not_ask(tmp_path):
    site = Site(tmp_path)
    answers = "n\ny\nn\nn\nn\ny\ny\ny\nn\nn\n\ny\n"  # no answer for the skip prompt
    result = site.run(*INTERACTIVE, "--dump-skip-tables", "", input=answers)
    assert result.returncode == 0, _out(result)
    assert "Leave the rows of any tables out" not in result.stdout
    (record,) = load_run_records(site.backups, "moodle")
    assert record["skipped_tables"] is None


# --- rollback ------------------------------------------------------------------------

def test_rollback_warns_that_skipped_tables_stay_empty(tmp_path):
    site = Site(tmp_path)
    assert site.run(*UPDATE, "--dump-skip-tables", "logstore_standard_log,task_log").returncode == 0
    site.write_config(allow_rollback="True")
    time.sleep(1.1)
    result = site.run("--rollback", "--non-interactive", "--rollback-run", "latest")
    out = _out(result)
    assert result.returncode == 0, out
    assert (f"leave {LOG}, mdl_task_log EMPTY: their rows were left out when the dump was made "
            "(--dump-skip-tables)") in out
    assert os.path.isfile(os.path.join(site.live, "config.php"))
