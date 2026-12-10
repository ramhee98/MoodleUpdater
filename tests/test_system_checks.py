"""The Moodle system checks around the upgrade: which failing checks count."""
import pytest
from helpers import Site

from modules.moodle_backup import failed_check_ids, parse_ignore_checks

UPGRADE = ["--non-interactive", "--moodle-cli-upgrade"]

# What checks.php printed on a real server (German site), before and after an upgrade.
PROD_BEFORE = """CRITICAL: Aktualisieren (core_upgradecheck)
   Status | Prüfen
----------+--------------------------------------------------------------------
    ERROR | Aktualisieren (core_upgradecheck)
          |     Eine Aktualisierung ist steht an
          |
    ERROR | Router-Konfiguration (core_router)
          |     Der Router ist nicht konfiguriert.
  WARNING | Empfehlungen für Boost Union (theme_boost_union_recommendations)
          |     Mindestens eine Empfehlung für Boost Union erfordert Ihre
    ERROR | Gültige Tenant-Bezeichner (local_ai_manager_tenantcolumn_identifiers_valid)
          |     Bei der letzten Überprüfung gab es manche ungültige
Invalid identifiers: World Council of Churches, Genève, HTW Chur (x)
"""


def _out(result):
    return result.stdout + result.stderr


def test_failed_check_ids_from_real_output():
    assert failed_check_ids(PROD_BEFORE) == {
        "core_upgradecheck", "core_router", "local_ai_manager_tenantcolumn_identifiers_valid"}
    assert failed_check_ids("CRITICAL: Something (ref)") == set()


def test_parse_ignore_checks():
    assert parse_ignore_checks("") == set()
    assert parse_ignore_checks(" core_router, local_ai_manager_x ,") == {"core_router", "local_ai_manager_x"}
    with pytest.raises(ValueError, match="not a check id"):
        parse_ignore_checks("core router")
    with pytest.raises(ValueError, match="cannot be ignored"):
        parse_ignore_checks("core_upgradecheck")


def _upgraded(site):
    return [c for c in site.calls("php") if c[1] == "upgrade.php"] != []


def test_pending_upgrade_and_old_errors_do_not_fail_the_run(tmp_path):
    # As on the real server: core_router blocks before the upgrade, so --force-continue.
    site = Site(tmp_path)
    result = site.run(*UPGRADE, "--force-continue", FAKE_CHECKS_RC="2,2",
                      FAKE_CHECKS_FAILING="core_upgradecheck,core_router;core_router")
    out = _out(result)
    assert result.returncode == 0, out
    assert _upgraded(site)
    assert "not counted as errors: core_router (already failing before the upgrade)" in out
    assert "core_upgradecheck (an upgrade is pending)" in out


def test_only_a_pending_upgrade_before_lets_the_upgrade_run(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPGRADE, FAKE_CHECKS_RC="2,0", FAKE_CHECKS_FAILING="core_upgradecheck;")
    assert result.returncode == 0, _out(result)
    assert _upgraded(site)


def test_other_error_before_still_blocks_the_upgrade(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPGRADE, FAKE_CHECKS_RC="2", FAKE_CHECKS_FAILING="core_upgradecheck,core_router")
    out = _out(result)
    assert result.returncode == 1, out
    assert not _upgraded(site)
    assert "Moodle system check (before upgrade) failed: core_router." in out


def test_new_error_after_the_upgrade_fails_the_run(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPGRADE, "--force-continue", FAKE_CHECKS_RC="2,2",
                      FAKE_CHECKS_FAILING="core_upgradecheck,core_router;core_router,core_cron")
    out = _out(result)
    assert result.returncode == 1, out
    assert "Moodle system check (after upgrade) failed: core_cron (not failing before the upgrade)." in out


def test_upgrade_still_pending_afterwards_fails_the_run(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPGRADE, FAKE_CHECKS_RC="2,2", FAKE_CHECKS_FAILING="core_upgradecheck;core_upgradecheck")
    assert result.returncode == 1, _out(result)
    assert "failed: core_upgradecheck (not failing before the upgrade)" in _out(result)


def test_ignore_checks_setting(tmp_path):
    site = Site(tmp_path)
    site.write_config(ignore_checks="core_router")
    result = site.run(*UPGRADE, FAKE_CHECKS_RC="2,2",
                      FAKE_CHECKS_FAILING="core_upgradecheck,core_router;core_router")
    assert result.returncode == 0, _out(result)
    assert "core_router (ignore_checks)" in _out(result)


def test_ignored_check_that_appears_after_the_upgrade(tmp_path):
    site = Site(tmp_path)
    site.write_config(ignore_checks="core_router")
    result = site.run(*UPGRADE, FAKE_CHECKS_RC="0,2", FAKE_CHECKS_FAILING=";core_router")
    assert result.returncode == 0, _out(result)


def test_invalid_ignore_checks_changes_nothing(tmp_path):
    site = Site(tmp_path)
    site.write_config(ignore_checks="core_upgradecheck")
    result = site.run(*UPGRADE)
    assert result.returncode == 1
    assert "ignore_checks: core_upgradecheck cannot be ignored" in _out(result)
    assert "Nothing was changed." in _out(result)
    assert site.calls("php") == [] or not _upgraded(site)


def test_error_without_check_id_still_fails(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPGRADE, FAKE_CHECKS_RC="0,2")  # no table, as before
    assert result.returncode == 1, _out(result)


# --- the check of the current site, before the update changes anything -------------

UPDATE = ["--non-interactive", "--git-clone", "--moodle-cli-upgrade"]
OLD = "core_router,local_ai_manager_tenantcolumn_identifiers_valid,tool_task_maxfaildelay"


def test_old_problems_need_no_force_continue(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE, FAKE_CHECKS_RC="2,2,2",
                      FAKE_CHECKS_FAILING=f"{OLD};core_upgradecheck,{OLD};{OLD}")
    out = _out(result)
    assert result.returncode == 0, out
    assert _upgraded(site)
    assert ("Moodle system check (current site, before the update): already failing, so not counted around "
            "the upgrade: core_router, local_ai_manager_tenantcolumn_identifiers_valid, tool_task_maxfaildelay.") in out
    assert "core_router (already failing before the update)" in out


def test_current_site_is_checked_before_the_webserver_stops(tmp_path):
    site = Site(tmp_path)
    assert site.run(*UPDATE, "--restart-webserver").returncode == 0
    calls = [c[:2] for c in site.calls() if c[0] in ("php", "systemctl")]
    assert calls[:2] == [["php", "checks.php"], ["systemctl", "stop"]]


def test_new_problem_after_the_clone_still_blocks(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE, FAKE_CHECKS_RC="2,2", FAKE_CHECKS_FAILING=f"{OLD};core_upgradecheck,{OLD},core_cron")
    out = _out(result)
    assert result.returncode == 1, out
    assert not _upgraded(site)
    assert "Moodle system check (before upgrade) failed: core_cron." in out


def test_pending_upgrade_on_the_current_site_still_counts_after(tmp_path):
    # A run that left new code without its upgrade: core_upgradecheck in the baseline
    # must not hide an upgrade that still does not finish.
    site = Site(tmp_path)
    result = site.run(*UPDATE, FAKE_CHECKS_RC="2,2,2",
                      FAKE_CHECKS_FAILING="core_upgradecheck;core_upgradecheck;core_upgradecheck")
    assert result.returncode == 1, _out(result)
    assert "failed: core_upgradecheck (not failing before the upgrade)" in _out(result)


def test_unreadable_current_site_check_counts_everything(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE, FAKE_CHECKS_RC="255,2", FAKE_CHECKS_FAILING=";core_upgradecheck,core_router")
    out = _out(result)
    assert result.returncode == 1, out
    assert "every error in the checks around the upgrade counts" in out
    assert "Moodle system check (before upgrade) failed: core_router." in out


def test_clean_current_site(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE)
    assert result.returncode == 0, _out(result)
    assert "Moodle system check (current site, before the update): no errors." in _out(result)


def test_no_current_site_check_without_a_clone(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPGRADE)
    assert result.returncode == 0, _out(result)
    assert "current site, before the update" not in _out(result)
    assert [c[1] for c in site.calls("php")].count("checks.php") == 2


def test_dry_run_does_not_check_the_current_site(tmp_path):
    site = Site(tmp_path)
    result = site.run(*UPDATE, "--dry-run")
    assert result.returncode == 0, _out(result)
    assert "[Dry Run] Would run the system check of the current site" in _out(result)
    assert site.calls("php") == []
