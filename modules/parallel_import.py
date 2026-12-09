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

With defer_indexes, each table's CREATE TABLE keeps only its primary key, and its
KEY / UNIQUE KEY indexes are added by one ALTER TABLE after its data: InnoDB then
builds each index once from sorted keys instead of inserting every row into it at
a random place, which slows down a large table more the less of it fits in memory.
Tables without a primary key, or with foreign keys, are loaded unchanged.

With rename=(source, target), a dump of database source is loaded into target: its
CREATE DATABASE and USE lines, which only appear in the header and the trailer, are
rewritten on the way. Table blocks are sent unchanged.
"""
import os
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
# A table's CREATE TABLE is looked for in this much of its block.
HEAD_BYTES = 1024 * 1024
# Tables at least this large get a log line when their indexes are added.
LARGE_TABLE = 100 * 1024 * 1024
MEMORY_FILESYSTEMS = ("tmpfs", "ramfs")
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


def _quoted(name):
    return b"`" + name.encode("utf-8").replace(b"`", b"``") + b"`"


def rename_line(line, rename):
    """line with the database of rename=(source, target) replaced if it is a USE,
    CREATE DATABASE or "-- Current Database:" line of source; any other line as is."""
    if not rename:
        return line
    source, target = map(_quoted, rename)
    for prefix in (b"USE ", b"-- Current Database: "):
        if line.startswith(prefix + source):
            return prefix + target + line[len(prefix) + len(source):]
    if line.startswith(b"CREATE DATABASE ") and source in line:
        return line.replace(source, target, 1)
    return line


class _Renamer:
    """Rewrites the lines of the header and trailer for a rename and notes lines that
    still name the source database (a view or routine with a qualified name)."""

    def __init__(self, rename):
        self.rename = rename
        self.leftover = 0

    def __call__(self, data):
        if not self.rename:
            return data
        source = _quoted(self.rename[0])
        out = []
        for line in data.splitlines(keepends=True):
            new = rename_line(line, self.rename)
            if new is line and source + b"." in line:
                self.leftover += 1
            out.append(new)
        return b"".join(out)

    def warn(self):
        if self.leftover:
            logging.warning(f"{self.leftover} line(s) of views or routines still name the database "
                            f"`{self.rename[0]}`: check them in {self.rename[1]} (Moodle itself creates none).")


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


def defer_indexes(create):
    """(CREATE TABLE without its secondary indexes, ALTER TABLE that adds them) for a
    CREATE TABLE statement as mariadb-dump writes it (bytes, one definition per line),
    or (create, None) to load the table unchanged."""
    lines = create.split(b"\n")
    first = lines[0].rstrip()
    if not first.startswith(b"CREATE TABLE ") or not first.endswith(b"("):
        return create, None
    close = next((i for i, line in enumerate(lines) if line.startswith(b")")), None)
    if close is None:
        return create, None
    body = lines[1:close]
    stripped = [line.strip() for line in body]
    # Without a primary key the first unique index becomes the clustered index, and a
    # foreign key needs its index from the start: leave such tables as they are.
    if not any(line.startswith(b"PRIMARY KEY") for line in stripped) or any(b"FOREIGN KEY" in line for line in body):
        return create, None
    kept, deferred = [], []
    for line in body:
        item = line[:-1] if line.endswith(b",") else line  # exactly the separator, not a quoted ','
        if item.strip().startswith((b"KEY ", b"UNIQUE KEY ")):
            deferred.append(item.strip())
        else:
            kept.append(item)
    if not deferred:
        return create, None
    name = first[len(b"CREATE TABLE "):-1].rstrip()
    new = b"\n".join([first, b",\n".join(kept), *lines[close:]])
    alter = b"ALTER TABLE " + name + b" " + b", ".join(b"ADD " + d for d in deferred) + b";\n"
    return new, alter


def index_sort_warning(tmpdir, innodb_tmpdir, mounts_path="/proc/mounts"):
    """A warning if the server sorts new indexes in memory-backed storage (tmpfs),
    where the keys of a large table compete with the buffer pool for RAM, else None.
    Only meaningful for a database server on this machine."""
    innodb_tmpdir = (innodb_tmpdir or "").strip()
    directory = (innodb_tmpdir if innodb_tmpdir != "NULL" else "") or (tmpdir or "").split(":")[0].strip()
    if not directory:
        return None
    try:
        with open(mounts_path) as f:
            mounts = [line.split()[1:3] for line in f if len(line.split()) >= 3]
    except OSError:
        return None
    path = os.path.realpath(directory)
    best = max((m for m in mounts if path == m[0] or path.startswith(m[0].rstrip("/") + "/")),
               key=lambda m: len(m[0]), default=None)
    if best and best[1] in MEMORY_FILESYSTEMS:
        return (f"the database server sorts the new indexes in {directory}, which is in memory ({best[1]}): "
                "for a large table that takes RAM from the buffer pool or fills it up. Consider "
                "innodb_tmpdir = <a directory on disk, owned by mysql> in the [mysqld] section of my.cnf.")
    return None


def _send_unit(connection, f, start, end, defer, stop=None, counter=None, name=None):
    """Send one table block; with defer, without its secondary indexes, which an
    ALTER TABLE at the end of the block adds."""
    if defer:
        f.seek(start)
        head = f.read(min(HEAD_BYTES, end - start))
        create = head.find(b"\nCREATE TABLE ")
        data = head.find(b"\nINSERT ")
        close = head.find(b"\n)", create) if create >= 0 else -1
        done = head.find(b";\n", close) if close >= 0 else -1
        if create >= 0 and done >= 0 and (data < 0 or done < data):
            create, done = create + 1, done + 2
            new, alter = defer_indexes(head[create:done])
            if alter:
                connection.send(head[:create] + new)
                if counter:
                    counter(done)
                connection.copy(f, start + done, end, stop, counter)
                if end - start >= LARGE_TABLE:
                    logging.info(f"  adding the indexes of `{name}` after its data ({(end - start) / 2**30:.1f} GB)")
                connection.send(alter)
                return
    connection.copy(f, start, end, stop, counter)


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

    def copy_renamed(self, f, start, end, renamer, stop=None, counter=None):
        """Send bytes start..end of f, line by line through renamer."""
        f.seek(start)
        remaining, batch, size = end - start, [], 0
        while remaining and not (stop and stop.is_set()):
            line = f.readline(min(CHUNK, remaining))
            if not line:
                raise OSError("the dump ended early")
            remaining -= len(line)
            batch.append(line)
            size += len(line)
            if size >= CHUNK or not remaining:
                data = renamer(b"".join(batch))
                batch, size = [], 0
                self.send(data)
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


def load_dump_single(path, command, env, defer=False, rename=None):
    """Send the whole dump at path over one connection started as command (with defer,
    each table's secondary indexes after its data; with rename=(source, target), into
    target), logging progress every
    PROGRESS_SECONDS. Returns None on success, else the client's error output (not
    sanitized). Raises OSError if the dump cannot be read or the client cannot be
    started."""
    with open(path, "rb") as f:
        total = f.seek(0, 2)
        connection = _Connection(command, env)
        try:
            progress = {"sent": 0, "started": time.monotonic(), "last": time.monotonic()}

            def counter(size):
                progress["sent"] += size
                if time.monotonic() - progress["last"] >= PROGRESS_SECONDS:
                    progress["last"] = time.monotonic()
                    _progress(progress["sent"], total, progress["started"])

            renamer = _Renamer(rename)
            try:
                if defer or rename:
                    for kind, start, end, name in scan_dump(path):
                        if kind == "unit":
                            _send_unit(connection, f, start, end, defer, None, counter, name)
                        elif rename:
                            connection.copy_renamed(f, start, end, renamer, None, counter)
                        else:
                            connection.copy(f, start, end, None, counter)
                else:
                    connection.copy(f, 0, total, None, counter)
            except BrokenPipeError:
                pass  # it exited: error() says why
            connection.close_input()
            error = connection.error()
            if error is None:
                renamer.warn()
            return error
        finally:
            connection.kill()  # only if still running, e.g. after Ctrl+C


def load_dump(path, command, env, jobs, defer=False, rename=None):
    """Load the dump at path with jobs connections, each started as command (the
    client with its login and database, reading SQL on stdin); with defer, each
    table's secondary indexes after its data; with rename=(source, target), into
    target. Returns None on success, else the
    client's error output (not sanitized: the caller knows the password). Raises
    OSError if the dump cannot be read."""
    jobs = max(1, int(jobs))
    ranges = scan_dump(path)
    _, _, header_end, _ = next(ranges)
    renamer = _Renamer(rename)
    with open(path, "rb") as f:
        header = renamer(f.read(header_end))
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
                    start, end, name = item
                    _send_unit(connection, f, start, end, defer, stop, sent, name)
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
                        if rename:
                            connections[-1].copy_renamed(f, *trailer[0], renamer)
                        else:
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
            renamer.warn()
            return None

        # A failure: report the client that failed by itself, not the ones killed below.
        failed = [c for c in connections if c.broken or c.process.poll() not in (None, 0)]
        errors = [e for e in (c.error() for c in failed) if e]
        return (errors + problems + ["the import was stopped"])[0]
    finally:
        stop.set()
        for connection in connections:
            connection.kill()
