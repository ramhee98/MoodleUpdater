"""modules/parallel_import.py: loading a single-file dump over several connections."""
import os
import sys
import textwrap
import threading

import pytest

from modules import parallel_import
from modules.parallel_import import load_dump, load_dump_single, parse_jobs, scan_dump
from tools.benchmark_import import generate_dump

HEADER = "/*!40101 SET NAMES utf8mb4 */;\n-- Current Database: `moodle`\nUSE `moodle`;\n"


def table(name, rows=3):
    values = ",".join(f"({i},'{name} row {i}')" for i in range(rows))
    return (f"\n--\n-- Table structure for table `{name}`\n--\n\nCREATE TABLE `{name}` (id int);\n"
            f"INSERT INTO `{name}` VALUES {values};\n")


VIEW_STUB = "\n--\n-- Temporary table structure for view `v`\n--\n\nCREATE VIEW `v` AS SELECT 1 AS `id`;\n"
TRAILER = ("\n--\n-- Final view structure for view `v`\n--\n\nCREATE OR REPLACE VIEW `v` AS SELECT id FROM t1;\n"
           "\n--\n-- Dumping routines for database 'moodle'\n--\n/*!40103 SET TIME_ZONE=@OLD_TIME_ZONE */;\n"
           "-- Dump completed on 2026-12-08\n")


@pytest.fixture
def dump(tmp_path):
    path = tmp_path / "dump.sql"
    path.write_text(HEADER + table("t1") + table("t2") + VIEW_STUB + table("t3") + TRAILER)
    return path


def pieces(path):
    data = path.read_bytes()
    return [(kind, data[start:end].decode(), name) for kind, start, end, name in scan_dump(path)]


def test_scan_splits_header_tables_and_trailer(dump):
    parts = pieces(dump)
    assert [(kind, name) for kind, _, name in parts] == [
        ("header", None), ("unit", "t1"), ("unit", "t2"), ("unit", "v"), ("unit", "t3"), ("trailer", None)]
    assert parts[0][1].endswith("USE `moodle`;\n\n--\n")
    assert "-- Table structure for table `t1`" in parts[1][1] and "t1 row 2" in parts[1][1]
    assert parts[-1][1].startswith("-- Final view structure")
    # Together they are the whole file, in order.
    assert "".join(text for _, text, _ in parts) == dump.read_text()


def test_scan_without_table_markers_is_all_trailer(tmp_path):
    path = tmp_path / "plain.sql"
    path.write_text("CREATE TABLE a (id int);\nINSERT INTO a VALUES (1);\n")
    assert pieces(path) == [("header", "", None), ("trailer", path.read_text(), None)]


def test_scan_treats_a_second_database_as_trailer(tmp_path):
    path = tmp_path / "two.sql"
    second = "\n--\n-- Current Database: `other`\n--\nUSE `other`;\n" + table("o1")
    path.write_text(HEADER + table("t1") + second)
    parts = pieces(path)
    assert [(kind, name) for kind, _, name in parts] == [("header", None), ("unit", "t1"), ("trailer", None)]
    assert "o1 row 0" in parts[-1][1]


def test_scan_of_the_mock_dump(tmp_path):
    path = tmp_path / "mock.sql"
    generate_dump(path, 3 * 1024 * 1024)
    names = [name for kind, _, _, name in scan_dump(path) if kind == "unit"]
    assert names == ["mdl_logstore_standard_log", "mdl_files", "mdl_question_attempt_step_data"]


FAKE_CLIENT = textwrap.dedent("""
    import os, sys, time
    out, mode = sys.argv[1], sys.argv[2]
    if mode == "refuse":
        print("ERROR 1045 (28000): Access denied", file=sys.stderr)
        sys.exit(1)
    if mode == "stream":  # stop at the first bad line, like the real client
        for line in sys.stdin.buffer:
            if b"FAIL" in line:
                print("ERROR 1064 (42000) at line 9: early", file=sys.stderr)
                sys.exit(1)
        sys.exit(0)
    data = sys.stdin.buffer.read()
    with open(os.path.join(out, f"{time.time_ns()}-{os.getpid()}.sql"), "wb") as f:
        f.write(data)
    if b"FAIL" in data:
        print("ERROR 1064 (42000) at line 9: boom", file=sys.stderr)
        sys.exit(1)
""")


@pytest.fixture
def client(tmp_path):
    script = tmp_path / "fake_client.py"
    script.write_text(FAKE_CLIENT)
    out = tmp_path / "out"
    out.mkdir()

    def command(mode="ok"):
        return [sys.executable, str(script), str(out), mode]
    return command, out


def outputs(out):
    return [p.read_text() for p in sorted(out.iterdir(), key=lambda p: int(p.name.split("-")[0]))]


def test_every_table_goes_to_exactly_one_connection_after_the_header(dump, client):
    command, out = client
    assert load_dump(dump, command(), dict(os.environ), jobs=3) is None
    sent = outputs(out)
    # Up to three workers (one may take several tables), then one connection for the trailer.
    assert 2 <= len(sent) <= 4
    assert all(text.startswith(HEADER) for text in sent)
    for name in ("t1", "t2", "t3"):
        assert sum(text.count(f"-- Table structure for table `{name}`") for text in sent) == 1
    assert sum(text.count("Temporary table structure for view `v`") for text in sent) == 1
    # The view definitions run last, on their own connection.
    assert "Final view structure" in sent[-1] and "Table structure" not in sent[-1]
    assert not any("Final view structure" in text for text in sent[:-1])


def test_single_job_matches_the_file(dump, client):
    command, out = client
    assert load_dump(dump, command(), dict(os.environ), jobs=1) is None
    first, trailer = outputs(out)
    header = pieces(dump)[0][1]
    assert first + trailer[len(header):] == dump.read_text()


def test_client_error_is_reported(tmp_path, client):
    command, out = client
    path = tmp_path / "dump.sql"
    path.write_text(HEADER + table("t1") + table("t2") + "\n-- Table structure for table `t3`\nFAIL;\n")
    assert load_dump(path, command(), dict(os.environ), jobs=2) == "ERROR 1064 (42000) at line 9: boom"


def test_refused_login_returns_quickly(tmp_path, client):
    command, _ = client
    path = tmp_path / "big.sql"
    # Far more than the pipes and the queue hold, so a stuck scanner or worker would hang.
    generate_dump(path, 8 * 1024 * 1024)
    result = []
    thread = threading.Thread(target=lambda: result.append(
        load_dump(path, command("refuse"), dict(os.environ), jobs=3)), daemon=True)
    thread.start()
    thread.join(timeout=60)
    assert not thread.is_alive(), "load_dump hung after the client exited"
    assert result == ["ERROR 1045 (28000): Access denied"]


def test_failure_mid_stream_stops_the_other_connections(tmp_path, client):
    command, _ = client
    mock = tmp_path / "mock.sql"
    generate_dump(mock, 12 * 1024 * 1024)
    text = mock.read_text()
    first = text.index("-- Table structure for table")
    path = tmp_path / "dump.sql"
    path.write_text(text[:first] + "-- Table structure for table `bad`\nFAIL;\n--\n" + text[first:])
    result = []
    thread = threading.Thread(target=lambda: result.append(
        load_dump(path, command("stream"), dict(os.environ), jobs=2)), daemon=True)
    thread.start()
    thread.join(timeout=60)
    assert not thread.is_alive(), "load_dump hung after one client failed"
    assert result == ["ERROR 1064 (42000) at line 9: early"]


def test_no_idle_connections(tmp_path, client):
    command, out = client
    path = tmp_path / "one.sql"
    path.write_text(HEADER + table("t1"))
    assert load_dump(path, command(), dict(os.environ), jobs=8) is None
    assert len(outputs(out)) == 1


def test_dump_without_tables_uses_one_connection(tmp_path, client):
    command, out = client
    path = tmp_path / "plain.sql"
    path.write_text("USE `moodle`;\nCREATE TABLE a (id int);\n-- Dump completed\n")
    assert load_dump(path, command(), dict(os.environ), jobs=4) is None
    assert outputs(out) == [path.read_text()]


def test_missing_client_is_reported(dump):
    assert "could not start" in load_dump(dump, ["/nonexistent/mariadb"], dict(os.environ), jobs=2)


@pytest.mark.parametrize("value, jobs", [("", 4), (None, 4), (" 8 ", 8), ("1", 1), ("32", 32),
                                         ("0", None), ("33", None), ("four", None), ("2.5", None)])
def test_parse_jobs(value, jobs):
    assert parse_jobs(value) == jobs


# --- one connection (rollback_import_jobs = 1) ------------------------------------------

def test_single_connection_sends_the_whole_file(dump, client):
    command, out = client
    assert load_dump_single(dump, command(), dict(os.environ)) is None
    assert outputs(out) == [dump.read_text()]


def test_single_connection_reports_the_error(tmp_path, client):
    command, _ = client
    path = tmp_path / "bad.sql"
    path.write_text(HEADER + "FAIL;\n")
    assert load_dump_single(path, command(), dict(os.environ)) == "ERROR 1064 (42000) at line 9: boom"


def test_single_connection_refused_login_returns_quickly(tmp_path, client):
    command, _ = client
    path = tmp_path / "big.sql"
    generate_dump(path, 8 * 1024 * 1024)
    result = []
    thread = threading.Thread(target=lambda: result.append(
        load_dump_single(path, command("refuse"), dict(os.environ))), daemon=True)
    thread.start()
    thread.join(timeout=60)
    assert not thread.is_alive(), "load_dump_single hung after the client exited"
    assert result == ["ERROR 1045 (28000): Access denied"]


@pytest.mark.parametrize("loader", ["single", "parallel"])
def test_progress_is_logged(dump, client, monkeypatch, caplog, loader):
    command, _ = client
    monkeypatch.setattr(parallel_import, "PROGRESS_SECONDS", 0)
    monkeypatch.setattr(parallel_import, "CHUNK", 64)  # several chunks even for the small dump
    with caplog.at_level("INFO"):
        if loader == "single":
            assert load_dump_single(dump, command(), dict(os.environ)) is None
        else:
            assert load_dump(dump, command(), dict(os.environ), jobs=2) is None
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("  sent ")]
    assert lines and all("GB (" in line and "min so far" in line for line in lines)
    if loader == "single":
        assert lines[-1].startswith("  sent 0.0 of 0.0 GB (100%)")
