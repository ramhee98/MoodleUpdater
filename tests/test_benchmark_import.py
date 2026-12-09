"""tools/benchmark_import.py: the mock dump and the A/B import benchmark."""
import argparse
import re

import pytest

from modules.db_tuning import GIB, MIB
from modules.rollback import dump_database_name, dump_is_complete
from tools import benchmark_import as bench


@pytest.fixture(scope="module")
def dump(tmp_path_factory):
    path = tmp_path_factory.mktemp("bench") / "mock.sql"
    written = bench.generate_dump(path, 6 * MIB, seed=7)
    return path, written


def test_dump_has_about_the_requested_size(dump):
    path, written = dump
    assert path.stat().st_size == written
    # Each table ends after the statement that crosses its share: at most ~1 MB over each.
    assert 6 * MIB <= written <= 6 * MIB + len(bench.TABLES) * 1.1 * bench.STATEMENT_BYTES


def test_dump_is_complete_and_selects_no_database(dump):
    path, _ = dump
    assert dump_is_complete(path)
    # No USE / CREATE DATABASE: it can only load into the database named on the command line.
    assert dump_database_name(path) is None
    assert not re.search(r"^(USE|CREATE DATABASE)\b", path.read_text(), re.MULTILINE)


def test_dump_statements_look_like_mariadb_dump(dump):
    path, _ = dump
    inserts = [line for line in path.read_text().splitlines() if line.startswith("INSERT INTO")]
    tables = {re.match(r"INSERT INTO `(\w+)`", line).group(1) for line in inserts}
    assert tables == {name for name, *_ in bench.TABLES}
    for line in inserts:
        assert line.endswith(");")
        assert len(line) < bench.STATEMENT_BYTES * 1.1
    for name, *_ in bench.TABLES:
        assert f"CREATE TABLE `{name}`" in path.read_text()


def test_unique_keys_are_unique(dump):
    path, _ = dump
    text = path.read_text()
    files = re.findall(r"\(\d+,'[0-9a-f]{40}','([0-9a-f]{40})'", text)
    assert files and len(files) == len(set(files))
    steps = re.findall(r"\(\d+,(\d+),'([^']+)','", text)
    assert steps and len(steps) == len(set(steps))


def test_dump_is_reproducible(tmp_path):
    first, second = tmp_path / "a.sql", tmp_path / "b.sql"
    bench.generate_dump(first, 2 * MIB, seed=3)
    bench.generate_dump(second, 2 * MIB, seed=3)
    # Only the completion timestamp differs.
    assert first.read_text().splitlines()[:-1] == second.read_text().splitlines()[:-1]


@pytest.mark.parametrize("text, size", [("1G", GIB), ("500M", 500 * MIB), ("1.5g", int(1.5 * GIB)),
                                        ("64k", 65536), ("2048", 2048), ("1GB", GIB)])
def test_parse_size(text, size):
    assert bench.parse_size(text) == size


def test_parse_size_rejects_garbage():
    with pytest.raises(argparse.ArgumentTypeError):
        bench.parse_size("lots")


@pytest.mark.parametrize("name", ["moodle", "moodle_bench; DROP DATABASE moodle", "bench", "moodle-bench"])
def test_only_bench_databases_are_used(name):
    with pytest.raises(SystemExit):
        bench.main(["--db", name, "--generate-only"])


class FakeServer:
    def __init__(self, fail_tuned=False):
        self.fail_tuned = fail_tuned
        self.calls = []

    def sql(self, statement):
        self.calls.append(statement)
        return "/nonexistent/datadir" if "@@datadir" in statement else "10.11.6-MariaDB"

    def recreate(self, dbname):
        self.calls.append(("recreate", dbname))

    def size(self, dbname):
        return 3 * MIB

    def load(self, dbname, dump, jobs=1, defer=False):
        self.calls.append(("load", jobs, defer))
        if self.fail_tuned and FakeTuning.applied:
            raise RuntimeError("loading the dump failed: boom")
        return 10.0 if not FakeTuning.applied else 5.0 if jobs == 1 else 2.0 if defer else 2.5


class FakeTuning:
    applied = False
    instances = []

    def __init__(self, dbhost, user):
        self.changed = {}
        self.restored = False
        FakeTuning.instances.append(self)

    def plan(self, db_size):
        return True

    def include_memory(self):
        pass

    def apply(self):
        self.changed = {"innodb_flush_log_at_trx_commit": "1"}
        FakeTuning.applied = True
        return True

    def restore(self):
        self.restored = True
        FakeTuning.applied = False
        return True


@pytest.fixture
def fakes(monkeypatch, tmp_path):
    FakeTuning.applied, FakeTuning.instances = False, []
    monkeypatch.setattr(bench, "ImportTuning", FakeTuning)
    dump = tmp_path / "mock.sql"
    dump.write_text("x" * MIB)
    args = argparse.Namespace(dbhost="", user="", db="moodle_import_bench", runs=2, memory=False,
                              drop_caches=False, keep_db=False, variants=("untuned", "tuned"), jobs=4)
    return args, str(dump), monkeypatch


def test_benchmark_alternates_and_restores_after_every_tuned_run(fakes):
    args, dump, monkeypatch = fakes
    server = FakeServer()
    monkeypatch.setattr(bench, "Server", lambda dbhost, user: server)
    results, changes = bench.run_benchmark(args, dump)
    assert results == {"untuned": [10.0, 10.0], "tuned": [5.0, 5.0]}
    assert changes == {"innodb_flush_log_at_trx_commit": "1"}
    assert len(FakeTuning.instances) == 2 and all(t.restored for t in FakeTuning.instances)
    assert server.calls[-1] == "DROP DATABASE IF EXISTS `moodle_import_bench`;"


def test_failed_tuned_import_still_restores_and_drops(fakes):
    args, dump, monkeypatch = fakes
    server = FakeServer(fail_tuned=True)
    monkeypatch.setattr(bench, "Server", lambda dbhost, user: server)
    with pytest.raises(RuntimeError, match="boom"):
        bench.run_benchmark(args, dump)
    assert FakeTuning.instances[0].restored
    assert server.calls[-1] == "DROP DATABASE IF EXISTS `moodle_import_bench`;"


def test_interrupted_generation_is_logged_and_cleaned_up(monkeypatch, tmp_path, caplog):
    dump = tmp_path / "mock.sql"

    def interrupted(path, size, seed):
        with open(path, "w") as f:
            f.write("partial")
        raise KeyboardInterrupt

    monkeypatch.setattr(bench, "generate_dump", interrupted)
    with caplog.at_level("INFO"):
        assert bench.main(["--generate-only", "--size", "1M", "--dump", str(dump)]) == 130
    assert "Interrupted." in caplog.text
    assert not dump.exists()


def test_failed_generation_is_logged_and_cleaned_up(monkeypatch, tmp_path, caplog):
    dump = tmp_path / "mock.sql"

    def disk_full(path, size, seed):
        with open(path, "w") as f:
            f.write("partial")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(bench, "generate_dump", disk_full)
    assert bench.main(["--generate-only", "--size", "1M", "--dump", str(dump)]) == 1
    assert "No space left on device" in caplog.text
    assert not dump.exists()


def test_too_little_space_creates_no_file(monkeypatch, tmp_path):
    monkeypatch.setattr(bench.shutil, "disk_usage", lambda path: type("Usage", (), {"free": 0})())
    with pytest.raises(SystemExit):
        bench.main(["--generate-only", "--size", "1M", "--dump", str(tmp_path / "mock.sql")])
    assert list(tmp_path.iterdir()) == []


def test_size_matches_what_generate_dump_writes(dump):
    _, written = dump
    assert bench.size_matches(written, 6 * MIB)
    assert not bench.size_matches(written, 10 * GIB)
    assert not bench.size_matches(10 * GIB, 6 * MIB)


def test_existing_dump_of_another_size_is_refused(tmp_path, capsys):
    dump = tmp_path / "mock_10g.sql"
    bench.generate_dump(dump, 2 * MIB)
    before = dump.read_bytes()
    with pytest.raises(SystemExit):
        bench.main(["--generate-only", "--size", "10G", "--dump", str(dump)])
    assert re.search(r"already exists with \d+ MB, but --size asks for 10240 MB", capsys.readouterr().err)
    assert dump.read_bytes() == before  # never overwritten


def test_existing_dump_is_reused_without_size_or_with_its_size(tmp_path, caplog):
    dump = tmp_path / "mock.sql"
    bench.generate_dump(dump, 2 * MIB)
    with caplog.at_level("INFO"):
        assert bench.main(["--generate-only", "--dump", str(dump)]) == 0
        assert bench.main(["--generate-only", "--size", "2M", "--dump", str(dump)]) == 0
    assert caplog.text.count("Reusing") == 2


def test_parallel_variant_is_tuned_and_uses_the_jobs(fakes):
    args, dump, monkeypatch = fakes
    args.variants, args.runs = ("tuned", "parallel"), 1
    server = FakeServer()
    monkeypatch.setattr(bench, "Server", lambda dbhost, user: server)
    results, _ = bench.run_benchmark(args, dump)
    assert results == {"tuned": [5.0], "parallel": [2.5]}
    assert [c for c in server.calls if c[0] == "load"] == [("load", 1, False), ("load", 4, False)]
    assert len(FakeTuning.instances) == 2 and all(t.restored for t in FakeTuning.instances)


def test_report_compares_against_the_first_variant(caplog):
    with caplog.at_level("INFO"):
        speedups = bench.report({"tuned": [10.0], "parallel": [4.0]}, {"x": "1"}, MIB)
    assert speedups == {"tuned": 1.0, "parallel": 2.5}
    assert "2.50x vs tuned" in caplog.text


@pytest.mark.parametrize("text, variants", [("untuned,tuned", ("untuned", "tuned")),
                                            (" parallel , tuned ", ("parallel", "tuned"))])
def test_parse_variants(text, variants):
    assert bench.parse_variants(text) == variants


@pytest.mark.parametrize("text", ["", "fast", "tuned,tuned"])
def test_parse_variants_rejects(text):
    with pytest.raises(argparse.ArgumentTypeError):
        bench.parse_variants(text)


def test_parallel_needs_two_jobs():
    with pytest.raises(SystemExit):
        bench.main(["--generate-only", "--variants", "parallel", "--jobs", "1"])


def test_deferred_variant_is_tuned_parallel_and_deferred(fakes):
    args, dump, monkeypatch = fakes
    args.variants, args.runs = ("parallel", "deferred"), 1
    server = FakeServer()
    monkeypatch.setattr(bench, "Server", lambda dbhost, user: server)
    results, _ = bench.run_benchmark(args, dump)
    assert results == {"parallel": [2.5], "deferred": [2.0]}
    assert [c for c in server.calls if c[0] == "load"] == [("load", 4, False), ("load", 4, True)]
    assert all(t.restored for t in FakeTuning.instances)


def test_deferred_variant_accepts_one_job():
    assert bench.parse_variants("deferred") == ("deferred",)
    with pytest.raises(SystemExit):
        bench.main(["--generate-only", "--variants", "deferred", "--jobs", "0"])
