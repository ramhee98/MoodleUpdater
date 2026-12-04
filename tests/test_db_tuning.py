"""Temporary database server tuning for the rollback import (rollback_tune_db)."""
from modules.db_tuning import GIB, IMPORT_SETTINGS, set_global_sql

WANTED = dict(IMPORT_SETTINGS)


def test_flush_log_only_relaxed_from_a_flushing_value():
    assert WANTED["innodb_flush_log_at_trx_commit"]("1") == "2"
    assert WANTED["innodb_flush_log_at_trx_commit"]("3") == "2"
    # 0 and 2 are already at least as fast: never made more durable or riskier.
    assert WANTED["innodb_flush_log_at_trx_commit"]("2") is None
    assert WANTED["innodb_flush_log_at_trx_commit"]("0") is None


def test_sync_binlog():
    assert WANTED["sync_binlog"]("1") == "0"
    assert WANTED["sync_binlog"]("100") == "0"
    assert WANTED["sync_binlog"]("0") is None


def test_limits_are_only_raised():
    assert WANTED["max_allowed_packet"]("16777216") == str(GIB)
    assert WANTED["max_allowed_packet"](str(2 * GIB)) is None
    assert WANTED["net_read_timeout"]("30") == "600"
    assert WANTED["net_write_timeout"]("3600") is None
    assert WANTED["net_write_timeout"]("garbage") == "600"


def test_set_global_sql():
    assert set_global_sql("sync_binlog", "1") == "SET GLOBAL sync_binlog = 1;"
