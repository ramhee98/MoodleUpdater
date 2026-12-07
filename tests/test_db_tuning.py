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


# --- memory settings (rollback_tune_db_memory) -------------------------------------------

from modules.db_tuning import (  # noqa: E402
    CHUNK, MIB, ImportTuning, human_size, parse_memory_mode, plan_memory, read_meminfo,
)

REDO = ("innodb_log_file_size", 96 * MIB)
MEM = {"MemTotal": 32 * GIB, "MemAvailable": 20 * GIB}


def test_parse_memory_mode():
    assert parse_memory_mode("ask") == "ask" and parse_memory_mode("") == "ask"
    assert parse_memory_mode("True") == "true" and parse_memory_mode("yes") == "true"
    assert parse_memory_mode("False") == "false" and parse_memory_mode("0") == "false"
    assert parse_memory_mode("maybe") is None


def test_human_size():
    assert human_size(16 * GIB) == "16G"
    assert human_size(1536 * MIB) == "1536M"
    assert human_size(96 * MIB) == "96M"


def test_read_meminfo(tmp_path):
    path = tmp_path / "meminfo"
    path.write_text("MemTotal:       32768000 kB\nMemFree:  100 kB\nMemAvailable:   16384000 kB\n")
    assert read_meminfo(str(path)) == {"MemTotal": 32768000 * 1024, "MemFree": 100 * 1024,
                                       "MemAvailable": 16384000 * 1024}
    assert read_meminfo(str(tmp_path / "missing")) is None


def test_large_database_gets_buffer_pool_and_redo_log():
    temporary, permanent, notes = plan_memory(8 * GIB, 128 * MIB, REDO, True, MEM, 100 * GIB)
    assert temporary == {"innodb_buffer_pool_size": 10 * GIB, "innodb_log_file_size": GIB}
    assert permanent == temporary
    assert notes == []


def test_buffer_pool_takes_at_most_half_of_the_free_memory():
    mem = {"MemTotal": 16 * GIB, "MemAvailable": 4 * GIB}
    temporary, permanent, _ = plan_memory(40 * GIB, GIB, REDO, True, mem, 100 * GIB)
    assert temporary["innodb_buffer_pool_size"] == 3 * GIB          # 1G + half of 4G
    assert permanent["innodb_buffer_pool_size"] == 8 * GIB          # half of the RAM
    assert temporary["innodb_log_file_size"] == 2 * GIB             # over 20 GB


def test_small_database_changes_nothing():
    assert plan_memory(100 * MIB, 128 * MIB, REDO, True, MEM, 100 * GIB) == ({}, {}, [])


def test_large_enough_settings_are_left_alone():
    assert plan_memory(8 * GIB, 12 * GIB, ("innodb_log_file_size", 2 * GIB), True, MEM, 100 * GIB) == ({}, {}, [])


def test_unknown_or_tight_resources_only_recommend():
    temporary, permanent, notes = plan_memory(8 * GIB, 128 * MIB, REDO, True, None, None)
    assert temporary == {}
    assert permanent == {"innodb_buffer_pool_size": 10 * GIB, "innodb_log_file_size": GIB}
    assert any("free memory" in n for n in notes) and any("free disk space" in n for n in notes)

    temporary, _, notes = plan_memory(8 * GIB, 128 * MIB, REDO, True, {"MemTotal": GIB, "MemAvailable": 256 * MIB},
                                      GIB)
    assert temporary == {}
    assert any("not enough free memory" in n for n in notes) and any("not enough free disk" in n for n in notes)


def test_redo_log_needing_a_restart_is_only_recommended():
    temporary, permanent, notes = plan_memory(8 * GIB, 128 * MIB, REDO, False, MEM, 100 * GIB)
    assert "innodb_log_file_size" not in temporary and permanent["innodb_log_file_size"] == GIB
    assert any("restart" in n for n in notes)


def test_unknown_database_size_changes_nothing():
    assert plan_memory(None, 128 * MIB, REDO, True, MEM, 100 * GIB)[:2] == ({}, {})


def test_buffer_pool_is_rounded_to_chunks():
    temporary, _, _ = plan_memory(3 * GIB, 128 * MIB, REDO, True, MEM, 100 * GIB)
    assert temporary["innodb_buffer_pool_size"] % CHUNK == 0


def test_only_a_local_server_counts_as_local():
    assert ImportTuning(None).local and ImportTuning("localhost").local and ImportTuning("127.0.0.1").local
    assert not ImportTuning("db.example.org").local
