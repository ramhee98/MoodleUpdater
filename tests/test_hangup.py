"""A dropped SSH connection (SIGHUP) does not end a run or the programs it started."""
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest
from helpers import Site

from modules import child_processes
from modules.run_records import load_run_records

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
pytestmark = pytest.mark.skipif(not child_processes.OWN_GROUP_SUPPORTED, reason="needs Python 3.11")


def test_started_programs_get_their_own_process_group():
    child = subprocess.Popen(["sleep", "5"])
    try:
        assert os.getpgid(child.pid) == child.pid != os.getpgrp()
    finally:
        child.kill()
        child.wait()
    shared = subprocess.Popen(["sleep", "5"], keep_terminal=True)
    try:
        assert os.getpgid(shared.pid) == os.getpgrp()
    finally:
        shared.kill()
        shared.wait()


def _script(tmp_path, body):
    script = tmp_path / "script.py"
    script.write_text(textwrap.dedent(f"""
        import os, signal, subprocess, sys, time
        sys.path.insert(0, {ROOT!r})
        from modules import child_processes
        """) + textwrap.dedent(body))
    return script


def test_hangup_of_the_terminal_group_spares_rsync_and_the_script(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "big").write_bytes(os.urandom(6_000_000))
    out = tmp_path / "out.txt"
    script = _script(tmp_path, f"""
        child_processes.continue_after_hangup()
        rsync = subprocess.Popen(["rsync", "-a", "--bwlimit=4000", "{src}/", "{tmp_path}/dst"])
        time.sleep(0.5)
        os.killpg(os.getpgrp(), signal.SIGHUP)  # what the terminal does when the connection drops
        print("after the hangup")  # goes to /dev/null now, must not fail
        code = rsync.wait()
        open("{out}", "w").write(f"rsync {{code}} hung_up {{child_processes.hung_up}}")
        """)
    # Its own session stands in for the terminal's foreground group.
    result = subprocess.run([sys.executable, str(script)], start_new_session=True, timeout=60,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert out.read_text() == "rsync 0 hung_up True"
    assert (tmp_path / "dst" / "big").stat().st_size == 6_000_000


def test_questions_after_a_hangup_get_their_default(tmp_path):
    out = tmp_path / "out.txt"
    script = _script(tmp_path, f"""
        from modules.application_setup import ApplicationSetup
        child_processes.continue_after_hangup()
        os.kill(os.getpid(), signal.SIGHUP)
        answer = ApplicationSetup.confirm("Start the webserver anyway?", "y", 5)
        open("{out}", "w").write(repr(answer))
        """)
    # A terminal-like stdin that would otherwise wait: a pipe nobody writes to.
    reader, writer = os.pipe()
    try:
        result = subprocess.run([sys.executable, str(script)], stdin=reader, start_new_session=True, timeout=30,
                                capture_output=True, text=True)
    finally:
        os.close(reader)
        os.close(writer)
    assert result.returncode == 0, result.stderr
    assert out.read_text() == "True"


def test_ctrl_c_still_stops_the_started_programs(tmp_path):
    out = tmp_path / "out.txt"
    script = _script(tmp_path, f"""
        child_processes.forward_interrupts()
        child = subprocess.Popen(["sleep", "30"])
        try:
            os.kill(os.getpid(), signal.SIGINT)  # what Ctrl-C does to the script
            time.sleep(5)
        except KeyboardInterrupt:
            pass
        open("{out}", "w").write(str(child.wait(timeout=5)))
        """)
    result = subprocess.run([sys.executable, str(script)], start_new_session=True, timeout=30,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert out.read_text() == str(-signal.SIGINT)


def test_hangup_before_the_run_starts_ends_the_script(tmp_path):
    script = _script(tmp_path, """
        os.kill(os.getpid(), signal.SIGHUP)
        time.sleep(5)
        """)
    result = subprocess.run([sys.executable, str(script)], start_new_session=True, timeout=30)
    assert result.returncode == -signal.SIGHUP


def test_update_finishes_after_the_connection_drops(tmp_path):
    site = Site(tmp_path)
    start = time.time()
    result = site.run("--non-interactive", "--directory-backup", "--db-dump", "--git-clone",
                      "--moodle-cli-upgrade", "--restart-webserver", FAKE_HANGUP_DURING_DUMP="1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert time.time() - start < 60
    with open(os.path.join(site.app, "moodle_updater.log")) as f:
        log = f.read()
    assert "The terminal connection was lost (SIGHUP). The run continues on its own" in log
    assert "Finished at" in log
    assert site.calls("dump-survived-hangup")
    assert [c[1] for c in site.calls("systemctl")] == ["stop", "start"]
    (record,) = load_run_records(site.backups, "moodle")
    assert os.path.isfile(record["dump_file"]) and os.path.isdir(record["backup_folder"])
