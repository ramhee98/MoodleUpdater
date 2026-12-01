"""The server is checked against the target version's environment.xml before updating."""
import os

import pytest
from helpers import NEW_VERSION, OLD_VERSION, Site

from modules.requirements import (branch_version, check_requirements, parse_environment, parse_version,
                                  version_at_least)

# Trimmed from Moodle's MOODLE_502_STABLE public/admin/environment.xml: the 5.2 branch
# also lists 5.3, so the entry has to be picked by the target release, not the newest.
ENVIRONMENT_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<COMPATIBILITY_MATRIX>
  <MOODLE version="5.1" requires="4.2.3">
    <DATABASE level="required">
      <VENDOR name="mariadb" version="10.6.7" />
      <VENDOR name="mysql" version="8.0" />
    </DATABASE>
    <PHP version="8.2.0" level="required">
    </PHP>
  </MOODLE>
  <MOODLE version="5.2" requires="4.4">
    <UNICODE level="required" />
    <DATABASE level="required">
      <VENDOR name="mariadb" version="10.11.0" />
      <VENDOR name="mysql" version="8.4" />
      <VENDOR name="postgres" version="16" />
    </DATABASE>
    <PHP version="8.3.0" level="required">
    </PHP>
  </MOODLE>
  <MOODLE version="5.3" requires="4.4">
    <DATABASE level="required">
      <VENDOR name="mariadb" version="11.4.0" />
    </DATABASE>
    <PHP version="8.4.0" level="required" />
  </MOODLE>
</COMPATIBILITY_MATRIX>
"""

REQ_52 = {"requires": "4.4", "php": "8.3.0", "databases": {"mariadb": "10.11.0", "mysql": "8.4", "postgres": "16"}}


@pytest.mark.parametrize("text, expected", [
    ("8.3.6", (8, 3, 6)),
    ("8.1.2-1ubuntu2.14", (8, 1, 2)),
    ("10.11.6-MariaDB-0+deb12u1", (10, 11, 6)),
    ("4.4.1+ (Build: 20240610)", (4, 4, 1)),
    ("", None),
    ("unknown", None),
])
def test_parse_version(text, expected):
    assert parse_version(text) == expected


def test_version_at_least_pads():
    assert version_at_least((8, 4), (8, 4, 0))
    assert version_at_least((8, 4, 0), (8, 4))
    assert not version_at_least((10, 6, 18), (10, 11, 0))


def test_branch_version():
    assert branch_version("5.2+ (Build: 20260420)") == "5.2"
    assert branch_version("4.5.3 (Build: 20250310)") == "4.5"
    assert branch_version("2025 test") is None


def test_parse_environment_picks_the_target_version():
    assert parse_environment(ENVIRONMENT_XML, "5.2") == REQ_52
    assert parse_environment(ENVIRONMENT_XML, "5.9") is None
    assert parse_environment("<not xml", "5.2") is None


def test_everything_met():
    assert check_requirements(REQ_52, "5.2", "4.5.3 (Build: 1)", "8.3.6", "10.11.6-MariaDB-0+deb12u1") == []


def test_old_php_mysql_and_moodle_are_reported():
    problems = check_requirements(REQ_52, "5.2", "4.3.2 (Build: 1)", "8.2.7", "8.0.36")
    assert len(problems) == 3
    assert any("PHP 8.3.0" in p for p in problems)
    assert any("MySQL 8.4" in p for p in problems)
    assert any("Moodle version of 4.4" in p for p in problems)


def test_old_mariadb_is_reported():
    (problem,) = check_requirements(REQ_52, "5.2", None, "8.3.6", "10.6.18-MariaDB")
    assert "MariaDB 10.11.0" in problem


def test_unknown_values_are_skipped():
    assert check_requirements(REQ_52, "5.2", None, None, None) == []


# --- end to end ----------------------------------------------------------------------

ALL_STEPS = ["--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
             "--moodle-cli-upgrade", "--restart-webserver"]


@pytest.fixture
def site(tmp_path):
    site = Site(tmp_path)
    raw = os.path.join(site.root, "raw")
    os.makedirs(os.path.join(raw, "public", "admin"))
    with open(os.path.join(raw, "public", "version.php"), "w") as f:
        f.write(f"<?php\n$version  = {NEW_VERSION};\n$release  = '5.2+ (Build: 20260420)';\n")
    with open(os.path.join(raw, "public", "admin", "environment.xml"), "w") as f:
        f.write(ENVIRONMENT_XML)
    site.raw = raw
    return site


def test_e2e_requirements_met(site):
    result = site.run(*ALL_STEPS, FAKE_RAW_DIR=site.raw)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "PHP 8.3.6 meets Moodle 5.2" in out
    assert "MariaDB 10.11.6-MariaDB-0+deb12u1 meets Moodle 5.2" in out


def test_e2e_old_php_stops_before_anything_changes(site):
    result = site.run(*ALL_STEPS, FAKE_RAW_DIR=site.raw, FAKE_PHP_VERSION="8.2.7")
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "Moodle 5.2 needs PHP 8.3.0 or newer, found 8.2.7." in out
    assert site.live_version() == OLD_VERSION
    assert os.listdir(site.backups) == []
    assert site.calls("systemctl") == []


def test_e2e_old_database_stops(site):
    result = site.run(*ALL_STEPS, FAKE_RAW_DIR=site.raw, FAKE_DB_VERSION="10.6.18-MariaDB")
    assert result.returncode == 1
    assert "needs MariaDB 10.11.0" in result.stdout + result.stderr
    assert site.live_version() == OLD_VERSION


def test_e2e_skip_flag_continues(site):
    result = site.run(*ALL_STEPS, "--skip-requirements-check", FAKE_RAW_DIR=site.raw, FAKE_PHP_VERSION="8.2.7")
    assert result.returncode == 0, result.stdout + result.stderr
    assert site.live_version() == NEW_VERSION


def test_e2e_missing_environment_xml_only_warns(site):
    os.remove(os.path.join(site.raw, "public", "admin", "environment.xml"))
    result = site.run(*ALL_STEPS, FAKE_RAW_DIR=site.raw, FAKE_PHP_VERSION="8.2.7")
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "server requirements not checked" in out
