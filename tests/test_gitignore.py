"""Files the updater writes into its own folder must not count as local changes,
or the self-update stops ("Local changes detected")."""
import subprocess

import pytest
from helpers import REPO_ROOT


@pytest.mark.parametrize("name", ["moodle_run_2026-12-08-07-21-57.json", "moodle_bak_partial_2026-12-08-07-21-58",
                                  "moodle_2026-12-08-07-21-58.sql", "moodle_updater.log", "config.ini"])
def test_updater_outputs_are_ignored(name):
    result = subprocess.run(["git", "-C", REPO_ROOT, "check-ignore", "-q", "--no-index", name])
    assert result.returncode == 0, f"{name} is not ignored"
