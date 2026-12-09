"""Load a single-file SQL dump over one or several connections, with progress in the log.

load_dump_single() sends the whole file over one connection, as the client would
read it. load_dump() spreads it over several connections, one table at a time each.

A mariadb-dump/mysqldump file is a header (session settings, CREATE DATABASE/USE),
then one block per table that starts with a "-- Table structure for table" comment
(structure, data, triggers), then views, routines and a footer. A scanner thread
finds the table blocks; each worker keeps one client connection open, sends it the
header once and then the byte ranges of whole table blocks, read straight from the
file. Whatever follows the table blocks (final view definitions, routines, events, a
second database) refers to the tables and is loaded afterwards over one connection,
in order. A dump without table markers is loaded over one connection as a whole.

Nothing in the dump is parsed beyond those comment lines: a data line never starts
with "-- ", since the dump escapes newlines inside values.
"""
import logging
import queue
import subprocess
import tempfile
import threading
import time

UNIT_MARKERS = (b"-- Table structure for table ", b"-- Temporary table structure for view ")
# Everything from the first of these (after the first table) depends on the tables.
TRAILER_MARKERS = (b"-- Final view structure for view ", b"-- Dumping routines", b"-- Dumping events",
                   b"-- Current Database: ")
CHUNK = 1024 * 1024
DEFAULT_JOBS = 4
MAX_JOBS = 32
PROGRESS_SECONDS = 60
POLL = 0.5


def _progress(sent, total, start, detail=""):
    percent = 100 * sent / total if total else 100
    logging.info(f"  sent {sent / 2**30:.1f} of {total / 2**30:.1f} GB ({percent:.0f}%), "
                 f"{(time.monotonic() - start) / 60:.0f} min so far{detail}")


def parse_jobs(value):
    """Connections from the rollback_import_jobs setting (empty: the default), or None if invalid."""
    value = (value or "").strip()
    if not value:
        return DEFAULT_JOBS
    return int(value) if value.isdigit() and 1 <= int(value) <= MAX_JOBS else None


def _unit_name(line):
    parts = line.split(b"`", 2)
    return parts[1].decode("utf-8", "replace") if len(parts) == 3 else "?"


def scan_dump(path):
    """Yield ("header" | "unit" | "trailer", start, end, name) byte ranges of the dump:
    the header first, then each table block as soon as its end is known, then the
    trailer (which may be empty). Without table markers the whole file is the trailer."""
    with open(path, "rb") as f:
        offset, unit_start, unit_name = 0, None, None
        while True:
            line = f.readline()
            if not line:
                break
            if line.startswith(b"-- "):
                if line.startswith(UNIT_MARKERS):
                    if unit_start is None:
                        yield ("header", 0, offset, None)
                    else:
                        yield ("unit", unit_start, offset, unit_name)
                    unit_start, unit_name = offset, _unit_name(line)
                elif unit_start is not None and line.startswith(TRAILER_MARKERS):
                    break
            offset += len(line)
        size = f.seek(0, 2)
        if unit_start is None:
            yield ("header", 0, 0, None)
            yield ("trailer", 0, size, None)
            return
        yield ("unit", unit_start, offset, unit_name)
        yield ("trailer", offset, size, None)


class _Connection:
    """One client process fed through stdin; stderr goes to a file so a chatty
    client can never block on a full pipe."""

    def __init__(self, command, env):
        self.stderr = tempfile.TemporaryFile()
        self.broken = False
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=self.stderr, env=env)

    def send(self, data):
        try:
            self.process.stdin.write(data)
        except BrokenPipeError:
            self.broken = True  # it exited; error() says why
            raise

    def copy(self, f, start, end, stop=None, counter=None):
        """Send bytes start..end of the open file f, unless stop gets set."""
        f.seek(start)
        remaining = end - start
        while remaining and not (stop and stop.is_set()):
            data = f.read(min(CHUNK, remaining))
            if not data:
                raise OSError("the dump ended early")
            self.send(data)
            remaining -= len(data)
            if counter:
                counter(len(data))

    def close_input(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass  # the client already exited: its return code says why

    def error(self):
        """The client's error output, or None if it exited with 0 (waits for it)."""
        if self.process.wait() == 0:
            return None
        self.stderr.seek(0)
        return self.stderr.read().decode("utf-8", "replace").strip() or f"exit code {self.process.returncode}"

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
        self.close_input()
        self.process.wait()


def load_dump_single(path, command, env):
    """Send the whole dump at path over one connection started as command, logging
    progress every PROGRESS_SECONDS. Returns None on success, else the client's error
    output (not sanitized). Raises OSError if the dump cannot be read or the client
    cannot be started."""
    with open(path, "rb") as f:
        total = f.seek(0, 2)
        f.seek(0)
        connection = _Connection(command, env)
        try:
            sent, started = 0, time.monotonic()
            last = started
            try:
                while True:
                    data = f.read(CHUNK)
                    if not data:
                        break
                    connection.send(data)
                    sent += len(data)
                    if time.monotonic() - last >= PROGRESS_SECONDS:
                        last = time.monotonic()
                        _progress(sent, total, started)
            except BrokenPipeError:
                pass  # it exited: error() says why
            connection.close_input()
            return connection.error()
        finally:
            connection.kill()  # only if still running, e.g. after Ctrl+C


def load_dump(path, command, env, jobs):
    """Load the dump at path with jobs connections, each started as command (the
    client with its login and database, reading SQL on stdin). Returns None on
    success, else the client's error output (not sanitized: the caller knows the
    password). Raises OSError if the dump cannot be read."""
    jobs = max(1, int(jobs))
    ranges = scan_dump(path)
    _, _, header_end, _ = next(ranges)
    with open(path, "rb") as f:
        header = f.read(header_end)
        total = f.seek(0, 2)

    units = queue.Queue(maxsize=jobs * 2)
    stop = threading.Event()  # set on the first failure: every thread winds down
    problems = []  # read errors; client errors are collected from the clients
    trailer = []
    counts = {"tables": 0, "sent": 0}
    lock = threading.Lock()

    def put(item):
        while not stop.is_set():
            try:
                units.put(item, timeout=POLL)
                return True
            except queue.Full:
                pass
        return False

    def scanner():
        try:
            for kind, start, end, name in ranges:
                if kind == "trailer":
                    trailer.append((start, end))
                elif not put((start, end, name)):
                    return
                else:
                    with lock:
                        counts["tables"] += 1
        except OSError as e:
            problems.append(f"could not read {path}: {e}")
            stop.set()
        finally:
            for _ in range(jobs):
                put(None)

    def sent(size):
        with lock:
            counts["sent"] += size

    def connect():
        """A new connection that got the header, or None if the client could not start."""
        try:
            connection = _Connection(command, env)
        except OSError as e:
            problems.append(f"could not start {command[0]}: {e}")
            stop.set()
            return None
        with lock:
            connections.append(connection)
        connection.send(header)  # BrokenPipeError if it exited at once, e.g. a refused login
        return connection

    def worker():
        # Connects on its first table, so a dump with fewer tables than jobs opens no idle connections.
        connection = None
        try:
            with open(path, "rb") as f:
                while not stop.is_set():
                    try:
                        item = units.get(timeout=POLL)
                    except queue.Empty:
                        continue
                    if item is None:
                        return
                    if connection is None:
                        connection = connect()
                        if connection is None:
                            return
                    start, end, _ = item
                    connection.copy(f, start, end, stop, sent)
        except BrokenPipeError:
            stop.set()
        except OSError as e:
            problems.append(f"could not read {path}: {e}")
            stop.set()

    connections = []
    try:
        workers = [threading.Thread(target=worker, daemon=True) for _ in range(jobs)]
        scan = threading.Thread(target=scanner, daemon=True)
        for thread in [scan, *workers]:
            thread.start()

        started = last = time.monotonic()
        while any(t.is_alive() for t in workers):
            time.sleep(POLL)
            # A client that exits with an error stops everything at once.
            with lock:
                current = list(connections)
            if any(c.process.poll() not in (None, 0) for c in current):
                stop.set()
            if time.monotonic() - last >= PROGRESS_SECONDS:
                last = time.monotonic()
                with lock:
                    _progress(counts["sent"], total, started, f", {counts['tables']} table(s) found")
        scan.join()

        if not stop.is_set():
            used = len(connections)
            for connection in connections:
                connection.close_input()  # each one finishes what it was sent
            errors = [e for e in (c.error() for c in connections) if e]
            if errors:
                return errors[0]
            if trailer and trailer[0][1] > trailer[0][0]:
                with open(path, "rb") as f:
                    try:
                        if connect() is None:
                            return problems[0]
                        connections[-1].copy(f, *trailer[0])
                    except BrokenPipeError:
                        pass  # it exited: error() says why
                last = connections[-1]  # connect() adds it before sending the header
                last.close_input()
                error = last.error()
                if error:
                    return error
            if counts["tables"]:
                logging.info(f"Loaded {counts['tables']} table(s) over {used} connection(s).")
            return None

        # A failure: report the client that failed by itself, not the ones killed below.
        failed = [c for c in connections if c.broken or c.process.poll() not in (None, 0)]
        errors = [e for e in (c.error() for c in failed) if e]
        return (errors + problems + ["the import was stopped"])[0]
    finally:
        stop.set()
        for connection in connections:
            connection.kill()
